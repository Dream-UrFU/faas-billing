"""Запросы воркера (реализация rating.processor.RatingStore) и загрузка тарифов в кэш."""

from collections import defaultdict
from collections.abc import Collection, Sequence
from uuid import UUID

from sqlalchemy import func, select, tuple_
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from faas_billing.domain.models import EventData, EventKey, JournalEntry, TariffVersion
from faas_billing.rating.processor import HourlyDelta, NewEvent, RatedEvent
from faas_billing.rating.tariff_cache import TariffSnapshot
from faas_billing.storage.rows import event_from_row, tariff_version_from_row
from faas_billing.storage.tables import (
    event_journal,
    rated_usage,
    tariff_versions,
    usage_events,
    usage_hourly,
)

_COSTS = ("calls", "duration", "memory", "cpu", "cold_start")


class PgRatingStore:
    def __init__(self, conn: AsyncConnection) -> None:
        self._conn = conn

    async def insert_events(self, events: Sequence[NewEvent]) -> set[EventKey]:
        if not events:
            return set()
        statement = (
            pg_insert(usage_events)
            .on_conflict_do_nothing(index_elements=["function_id", "invocation_id"])
            .returning(usage_events.c.function_id, usage_events.c.invocation_id)
        )
        rows = [
            {
                "function_id": item.function_id,
                "invocation_id": item.event.invocation_id,
                "start_ts": item.event.start_ts,
                "duration_ms": item.event.duration_ms,
                "init_ms": item.event.init_ms,
                "memory_mb": item.event.memory_mb,
                "vcpu": item.event.vcpu,
                "status": item.event.status,
                "received_at": item.received_at,
            }
            for item in events
        ]
        result = await self._conn.execute(statement, rows)
        return {(row.function_id, row.invocation_id) for row in result}

    async def load_events(self, keys: Collection[EventKey]) -> dict[EventKey, EventData]:
        if not keys:
            return {}
        statement = select(usage_events).where(
            tuple_(usage_events.c.function_id, usage_events.c.invocation_id).in_(list(keys))
        )
        rows = (await self._conn.execute(statement)).all()
        return {(row.function_id, row.invocation_id): event_from_row(row) for row in rows}

    async def insert_costs(self, rated: Sequence[RatedEvent]) -> None:
        if not rated:
            return
        rows = []
        for item in rated:
            cost = item.cost
            row = {
                "function_id": item.function_id,
                "invocation_id": item.event.invocation_id,
                "tariff_version_id": item.tariff_version_id,
                "billable_exec_ms": cost.billable_exec_ms,
                "billable_init_ms": cost.billable_init_ms,
                "gb_seconds": cost.gb_seconds,
                "vcpu_seconds": cost.vcpu_seconds,
                "cost_total": cost.total,
            }
            row |= {f"cost_{name}": getattr(cost.parts, name) for name in _COSTS}
            rows.append(row)
        await self._conn.execute(pg_insert(rated_usage), rows)

    async def add_hourly(self, deltas: Sequence[HourlyDelta]) -> None:
        """Upsert: новая строка агрегата или прибавка к существующей."""
        if not deltas:
            return
        statement = pg_insert(usage_hourly)
        added = (
            "calls",
            "cold_calls",
            "error_calls",
            "duration_ms_sum",
            "billable_exec_ms_sum",
            "billable_init_ms_sum",
            "gb_seconds",
            "vcpu_seconds",
            *(f"cost_{name}" for name in _COSTS),
        )
        statement = statement.on_conflict_do_update(
            index_elements=["function_id", "tariff_version_id", "bucket"],
            set_={
                **{name: usage_hourly.c[name] + statement.excluded[name] for name in added},
                "updated_at": func.now(),
            },
        )
        rows = []
        for delta in deltas:
            row: dict[str, object] = {
                "function_id": delta.function_id,
                "tariff_version_id": delta.tariff_version_id,
                "bucket": delta.bucket,
                "calls": delta.calls,
                "cold_calls": delta.cold_calls,
                "error_calls": delta.error_calls,
                "duration_ms_sum": delta.duration_ms_sum,
                "billable_exec_ms_sum": delta.billable_exec_ms_sum,
                "billable_init_ms_sum": delta.billable_init_ms_sum,
                "gb_seconds": delta.gb_seconds,
                "vcpu_seconds": delta.vcpu_seconds,
            }
            row |= {f"cost_{name}": getattr(delta.cost, name) for name in _COSTS}
            rows.append(row)
        # Ключи уникальны (процессор уже сложил события по ключу) и отсортированы.
        await self._conn.execute(statement, rows)

    async def insert_journal(self, entries: Sequence[JournalEntry]) -> None:
        if not entries:
            return
        statement = pg_insert(event_journal).on_conflict_do_nothing(
            index_elements=["request_id", "item_index"]
        )
        rows = [
            {
                "request_id": entry.request_id,
                "item_index": entry.item_index,
                "received_at": entry.received_at,
                "function_id": entry.function_id,
                "invocation_id": entry.invocation_id,
                "start_ts": entry.start_ts,
                "status": entry.status.value,
                "reason_code": entry.reason_code.value if entry.reason_code else None,
                "reason": entry.reason,
            }
            for entry in entries
        ]
        await self._conn.execute(statement, rows)


async def load_tariff_snapshot(engine: AsyncEngine) -> TariffSnapshot:
    """Все версии всех планов и now() PostgreSQL на момент загрузки.

    now() — время начала транзакции, а снимок данных для запроса версий берётся позже,
    поэтому в результате есть каждая версия, закоммиченная до loaded_at.
    """
    async with engine.connect() as conn:
        loaded_at = await conn.scalar(select(func.now()))
        rows = (
            await conn.execute(
                select(tariff_versions).order_by(
                    tariff_versions.c.plan_id, tariff_versions.c.valid_from
                )
            )
        ).all()
    versions: dict[UUID, list[TariffVersion]] = defaultdict(list)
    for row in rows:
        version = tariff_version_from_row(row)
        versions[version.plan_id].append(version)
    assert loaded_at is not None
    return TariffSnapshot(loaded_at=loaded_at, versions=dict(versions))
