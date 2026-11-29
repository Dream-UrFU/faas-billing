"""Обработка пачки воркером на настоящем PostgreSQL: дедупликация, конфликты, повторная
доставка, смена тарифа, сверка событий с агрегатом."""

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from functools import partial
from typing import Any

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncEngine

from faas_billing.domain.models import IngestMessage, ReasonCode, Rejection
from faas_billing.rating.processor import BatchOutcome, process_batch
from faas_billing.rating.tariff_cache import TariffCache
from faas_billing.storage.rating_store import PgRatingStore, load_tariff_snapshot
from faas_billing.storage.reports_store import PgReportsStore
from faas_billing.storage.tables import event_journal, rated_usage, usage_events, usage_hourly
from tests.integration.support import (
    DOUBLE_CALL_PRICE,
    STANDARD_V3,
    create_function,
    create_plan,
    make_event,
    make_message,
)

pytestmark = pytest.mark.integration

T1 = datetime(2026, 10, 1, tzinfo=UTC)
T2 = datetime(2026, 10, 15, tzinfo=UTC)
START = datetime(2026, 10, 28, 13, 30, 1, 540000, tzinfo=UTC)


@dataclass
class World:
    engine: AsyncEngine
    cache: TariffCache
    plan_id: uuid.UUID
    version_ids: list[uuid.UUID]
    function_id: uuid.UUID

    def message(self, *items: Any) -> IngestMessage:
        return make_message(self.function_id, self.plan_id, *items)

    async def run(self, *messages: IngestMessage) -> BatchOutcome:
        """Одна пачка в одной транзакции, как в воркере."""
        await self.cache.start_batch()
        async with self.engine.begin() as conn:
            return await process_batch(messages, self.cache, PgRatingStore(conn))


@pytest.fixture
async def world(engine: AsyncEngine) -> World:
    # Версия 1 с 1 октября, версия 2 (вдвое дороже вызов) с 15 октября.
    plan_id, version_ids = await create_plan(engine, [(T1, STANDARD_V3), (T2, DOUBLE_CALL_PRICE)])
    function_id = await create_function(engine, plan_id)
    cache = TariffCache(partial(load_tariff_snapshot, engine), refresh_interval_seconds=10)
    return World(engine, cache, plan_id, version_ids, function_id)


async def journal(engine: AsyncEngine) -> list[tuple[Any, ...]]:
    async with engine.connect() as conn:
        rows = await conn.execute(
            select(
                event_journal.c.invocation_id,
                event_journal.c.status,
                event_journal.c.reason_code,
            ).order_by(event_journal.c.id)
        )
        return [tuple(row) for row in rows]


async def totals(engine: AsyncEngine) -> dict[str, Any]:
    """Все суммы, которые не должны меняться от повторов."""
    async with engine.connect() as conn:
        hourly = (
            await conn.execute(
                select(
                    func.coalesce(func.sum(usage_hourly.c.calls), 0),
                    func.coalesce(func.sum(usage_hourly.c.cost_calls), 0),
                    func.coalesce(func.sum(usage_hourly.c.cost_cold_start), 0),
                    func.coalesce(func.sum(usage_hourly.c.gb_seconds), 0),
                )
            )
        ).one()
        return {
            "events": await conn.scalar(select(func.count()).select_from(usage_events)),
            "rated": await conn.scalar(
                select(func.coalesce(func.sum(rated_usage.c.cost_total), 0))
            ),
            "journal": await conn.scalar(select(func.count()).select_from(event_journal)),
            "hourly": tuple(hourly),
        }


# --- Один учёт события ---------------------------------------------------------------


async def test_new_event_is_rated_aggregated_and_journaled(world: World) -> None:
    outcome = await world.run(world.message(make_event("b02c7e10", START)))

    assert outcome == BatchOutcome(accepted=1)
    async with world.engine.connect() as conn:
        cost = (await conn.execute(select(rated_usage))).one()
        hourly = (await conn.execute(select(usage_hourly))).one()
    assert cost.tariff_version_id == world.version_ids[1]  # 28 октября действует версия 2
    assert format(cost.cost_total, "f") == "0.0000145825"  # 0.0000143825 + ещё 0.0000002 за вызов
    assert hourly.bucket == datetime(2026, 10, 28, 13, tzinfo=UTC)
    assert (hourly.calls, hourly.cold_calls, hourly.error_calls) == (1, 1, 0)
    assert (hourly.duration_ms_sum, hourly.billable_exec_ms_sum, hourly.billable_init_ms_sum) == (
        455,
        455,
        320,
    )
    assert hourly.gb_seconds == Decimal("0.2275")
    assert await journal(world.engine) == [("b02c7e10", "accepted", None)]


async def test_repeat_is_duplicate_and_changes_no_sum(world: World) -> None:
    event = make_event("b02c7e10", START)
    await world.run(world.message(event))
    before = await totals(world.engine)

    outcome = await world.run(world.message(event))

    assert outcome == BatchOutcome(duplicates=1)
    after = await totals(world.engine)
    assert after | {"journal": None} == before | {"journal": None}
    assert after["journal"] == before["journal"] + 1
    assert (await journal(world.engine))[-1] == ("b02c7e10", "duplicate", "duplicate")


async def test_same_id_with_other_data_is_conflict_and_first_wins(world: World) -> None:
    await world.run(world.message(make_event("b02c7e10", START, duration_ms=455)))
    before = await totals(world.engine)

    outcome = await world.run(world.message(make_event("b02c7e10", START, duration_ms=999)))

    assert outcome == BatchOutcome(conflicts=1)
    assert (await journal(world.engine))[-1] == ("b02c7e10", "duplicate", "conflict")
    async with world.engine.connect() as conn:
        assert await conn.scalar(select(usage_events.c.duration_ms)) == 455
    assert (await totals(world.engine))["rated"] == before["rated"]


async def test_duplicates_inside_one_request_first_by_index_wins(world: World) -> None:
    event = make_event("b02c7e10", START)
    other = make_event("b02c7e10", START, status="error")

    outcome = await world.run(world.message(event, event, other))

    assert outcome == BatchOutcome(accepted=1, duplicates=1, conflicts=1)
    assert await journal(world.engine) == [
        ("b02c7e10", "accepted", None),
        ("b02c7e10", "duplicate", "duplicate"),
        ("b02c7e10", "duplicate", "conflict"),
    ]


async def test_duplicates_across_messages_in_one_batch(world: World) -> None:
    event = make_event("b02c7e10", START)

    outcome = await world.run(world.message(event), world.message(event))

    assert outcome == BatchOutcome(accepted=1, duplicates=1)


async def test_same_invocation_id_in_another_function_is_another_event(world: World) -> None:
    other_function = await create_function(world.engine, world.plan_id, name="send-email")
    event = make_event("b02c7e10", START)

    outcome = await world.run(
        world.message(event), make_message(other_function, world.plan_id, event)
    )

    assert outcome == BatchOutcome(accepted=2)


# --- Повторная доставка и сбои -------------------------------------------------------


async def test_redelivery_after_crash_before_ack_changes_nothing(world: World) -> None:
    """Воркер закоммитил пачку и упал до ack: NATS доставит те же сообщения снова."""
    batch = (
        world.message(make_event("a", START), make_event("b", START + timedelta(hours=1))),
        world.message(
            make_event("a", START), Rejection(reason_code=ReasonCode.INVALID_FIELD, reason="x")
        ),
    )
    await world.run(*batch)
    before = await totals(world.engine)
    journal_before = await journal(world.engine)

    await world.run(*batch)

    assert await totals(world.engine) == before
    assert await journal(world.engine) == journal_before


async def test_crash_before_commit_leaves_nothing(world: World) -> None:
    message = world.message(make_event("a", START))

    async def crash_before_commit() -> None:
        await world.cache.start_batch()
        async with world.engine.begin() as conn:
            await process_batch([message], world.cache, PgRatingStore(conn))
            raise RuntimeError("воркер упал до COMMIT")

    with pytest.raises(RuntimeError):
        await crash_before_commit()
    assert (await totals(world.engine))["events"] == 0

    outcome = await world.run(message)

    assert outcome == BatchOutcome(accepted=1)


# --- Версия тарифа -------------------------------------------------------------------


async def test_event_is_rated_by_version_at_start_ts(world: World) -> None:
    before_change = make_event("before", T2 - timedelta(milliseconds=1))
    at_change = make_event("at", T2)
    await world.run(world.message(before_change, at_change))

    # Опоздавшее событие приходит, когда версия 2 давно действует, но start_ts раньше неё.
    late = make_event("late", T2 - timedelta(days=1))
    await world.run(world.message(late))

    async with world.engine.connect() as conn:
        rows = dict(
            (
                await conn.execute(
                    select(rated_usage.c.invocation_id, rated_usage.c.tariff_version_id)
                )
            ).all()
        )
    v1, v2 = world.version_ids
    assert rows == {"before": v1, "at": v2, "late": v1}


async def test_event_before_first_version_is_rejected(world: World) -> None:
    outcome = await world.run(world.message(make_event("early", T1 - timedelta(milliseconds=1))))

    assert outcome == BatchOutcome(rejected=1)
    assert await journal(world.engine) == [("early", "rejected", "no_plan_version")]
    assert (await totals(world.engine))["events"] == 0


async def test_new_plan_created_after_cache_load_is_found(world: World) -> None:
    await world.cache.start_batch()  # кэш загружен до появления плана
    plan_id, _ = await create_plan(world.engine, [(T1, STANDARD_V3)], name="Fresh")
    function_id = await create_function(world.engine, plan_id, name="fresh-fn")

    async with world.engine.begin() as conn:
        outcome = await process_batch(
            [make_message(function_id, plan_id, make_event("x", START))],
            world.cache,
            PgRatingStore(conn),
        )

    assert outcome == BatchOutcome(accepted=1)


async def test_ingest_rejections_are_journaled(world: World) -> None:
    rejection = Rejection(
        reason_code=ReasonCode.INVALID_FIELD, reason="duration_ms должен быть не меньше 0"
    )

    await world.run(world.message(rejection))

    async with world.engine.connect() as conn:
        row = (await conn.execute(select(event_journal))).one()
    assert (row.status, row.reason_code, row.reason) == (
        "rejected",
        "invalid_field",
        "duration_ms должен быть не меньше 0",
    )
    assert (row.invocation_id, row.start_ts) == (None, None)


# --- Сверка --------------------------------------------------------------------------


async def test_sum_of_event_costs_equals_aggregate(world: World) -> None:
    other_function = await create_function(world.engine, world.plan_id, name="send-email")
    for batch in range(5):
        events = [
            make_event(
                f"e{batch}-{i}",
                T2 + timedelta(days=batch, minutes=37 * i),
                duration_ms=17 * i + batch,
                init_ms=(i % 3) * 101,
                memory_mb=128 * (1 + i % 4),
                vcpu=("0.250", "0.500", "1.000")[i % 3],
                status=("ok", "error")[i % 2],
            )
            for i in range(40)
        ]
        late = make_event(f"late-{batch}", T2 - timedelta(hours=batch + 1))
        await world.run(
            world.message(*events, late),
            make_message(other_function, world.plan_id, *events[:10]),
        )

    assert await PgReportsStore(world.engine).reconcile() == []
    async with world.engine.connect() as conn:
        events_total = await conn.scalar(select(func.sum(rated_usage.c.cost_total)))
        hourly_total = await conn.scalar(
            text(
                "SELECT sum(cost_calls + cost_duration + cost_memory + cost_cpu + cost_cold_start)"
                " FROM usage_hourly"
            )
        )
    assert events_total == hourly_total


async def test_reconcile_detects_a_broken_aggregate(world: World) -> None:
    await world.run(world.message(make_event("a", START)))
    async with world.engine.begin() as conn:
        await conn.execute(text("UPDATE usage_hourly SET cost_calls = cost_calls + 1"))

    mismatches = await PgReportsStore(world.engine).reconcile()

    [mismatch] = mismatches
    assert mismatch.events_calls == mismatch.hourly_calls == 1
    assert mismatch.events_cost is not None
    assert mismatch.hourly_cost == mismatch.events_cost + 1
