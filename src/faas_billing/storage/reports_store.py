"""Запросы отчётов: чтение агрегатов, событий, журнала и аудита; сверка."""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import ColumnElement, Select, func, select, text, tuple_
from sqlalchemy.ext.asyncio import AsyncEngine

from faas_billing.domain.models import RatedEventView, UsageTotals
from faas_billing.pricing import CostBreakdown
from faas_billing.reports.reconcile import Mismatch
from faas_billing.reports.usage import FunctionUsage, Granularity, Period
from faas_billing.storage.rows import event_from_row
from faas_billing.storage.tables import (
    functions,
    rated_usage,
    tariff_versions,
    usage_events,
    usage_hourly,
)

_COST_PARTS = ("calls", "duration", "memory", "cpu", "cold_start")


def _sum(column: ColumnElement[Any], label: str) -> ColumnElement[Any]:
    return func.coalesce(func.sum(column), 0).label(label)


def _totals_columns() -> list[ColumnElement[Any]]:
    return [
        _sum(usage_hourly.c.calls, "calls"),
        _sum(usage_hourly.c.cold_calls, "cold_calls"),
        _sum(usage_hourly.c.duration_ms_sum, "duration_ms_sum"),
        _sum(usage_hourly.c.gb_seconds, "gb_seconds"),
        _sum(usage_hourly.c.vcpu_seconds, "vcpu_seconds"),
        *(_sum(usage_hourly.c[f"cost_{part}"], f"cost_{part}") for part in _COST_PARTS),
        func.max(usage_hourly.c.updated_at).label("updated_at"),
    ]


def _cost(row: Any) -> CostBreakdown:
    return CostBreakdown(**{part: getattr(row, f"cost_{part}") for part in _COST_PARTS})


def _totals(row: Any) -> UsageTotals:
    return UsageTotals(
        calls=row.calls,
        cold_calls=row.cold_calls,
        duration_ms_sum=row.duration_ms_sum,
        gb_seconds=row.gb_seconds,
        vcpu_seconds=row.vcpu_seconds,
        cost=_cost(row),
        updated_at=row.updated_at,
    )


def _in_period(query: Select[Any], period: Period, function_id: uuid.UUID | None) -> Select[Any]:
    query = query.where(usage_hourly.c.bucket >= period.start, usage_hourly.c.bucket < period.end)
    if function_id is not None:
        query = query.where(usage_hourly.c.function_id == function_id)
    return query


_RECONCILE_SQL = """
WITH events AS (
    SELECT e.function_id,
           r.tariff_version_id,
           date_trunc('hour', e.start_ts, 'UTC') AS bucket,
           count(*) AS calls,
           count(*) FILTER (WHERE e.init_ms > 0) AS cold_calls,
           sum(r.cost_calls) AS cost_calls,
           sum(r.cost_duration) AS cost_duration,
           sum(r.cost_memory) AS cost_memory,
           sum(r.cost_cpu) AS cost_cpu,
           sum(r.cost_cold_start) AS cost_cold_start
    FROM usage_events e
    JOIN rated_usage r USING (function_id, invocation_id)
    GROUP BY 1, 2, 3
),
hourly AS (
    SELECT function_id, tariff_version_id, bucket, calls, cold_calls,
           cost_calls, cost_duration, cost_memory, cost_cpu, cost_cold_start
    FROM usage_hourly
)
SELECT function_id, tariff_version_id, bucket,
       events.calls AS events_calls,
       hourly.calls AS hourly_calls,
       events.cost_calls + events.cost_duration + events.cost_memory
           + events.cost_cpu + events.cost_cold_start AS events_cost,
       hourly.cost_calls + hourly.cost_duration + hourly.cost_memory
           + hourly.cost_cpu + hourly.cost_cold_start AS hourly_cost
FROM events FULL OUTER JOIN hourly USING (function_id, tariff_version_id, bucket)
WHERE (CAST(:from_ts AS timestamptz) IS NULL OR bucket >= :from_ts)
  AND (CAST(:to_ts AS timestamptz) IS NULL OR bucket < :to_ts)
  AND (events.calls IS DISTINCT FROM hourly.calls
       OR events.cold_calls IS DISTINCT FROM hourly.cold_calls
       OR events.cost_calls IS DISTINCT FROM hourly.cost_calls
       OR events.cost_duration IS DISTINCT FROM hourly.cost_duration
       OR events.cost_memory IS DISTINCT FROM hourly.cost_memory
       OR events.cost_cpu IS DISTINCT FROM hourly.cost_cpu
       OR events.cost_cold_start IS DISTINCT FROM hourly.cost_cold_start)
ORDER BY bucket, function_id, tariff_version_id
"""


class PgReportsStore:
    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    # --- Часовой агрегат (эндпоинты 1–3) ---------------------------------------------

    async def usage_totals(self, period: Period, function_id: uuid.UUID | None) -> UsageTotals:
        query = _in_period(select(*_totals_columns()), period, function_id)
        async with self._engine.connect() as conn:
            row = (await conn.execute(query)).one()
        return _totals(row)

    async def usage_series(
        self, period: Period, function_id: uuid.UUID | None, granularity: Granularity
    ) -> dict[datetime, UsageTotals]:
        """Суммы по часам или по суткам UTC. Пустых интервалов в ответе нет."""
        if granularity == "hour":
            bucket: ColumnElement[Any] = usage_hourly.c.bucket
        else:
            bucket = func.date_trunc("day", usage_hourly.c.bucket, "UTC")
        query = _in_period(select(bucket.label("bucket"), *_totals_columns()), period, function_id)
        async with self._engine.connect() as conn:
            rows = (await conn.execute(query.group_by(bucket))).all()
        return {row.bucket: _totals(row) for row in rows}

    async def top_functions(self, period: Period, limit: int) -> list[FunctionUsage]:
        """Функции с вызовами за период, по убыванию точной стоимости, затем по имени."""
        calls, duration, memory, cpu, cold_start = (
            func.sum(usage_hourly.c[f"cost_{part}"]) for part in _COST_PARTS
        )
        total = calls + duration + memory + cpu + cold_start
        query = _in_period(
            select(
                functions.c.id,
                functions.c.name,
                _sum(usage_hourly.c.calls, "calls"),
                _sum(usage_hourly.c.cold_calls, "cold_calls"),
                *(_sum(usage_hourly.c[f"cost_{part}"], f"cost_{part}") for part in _COST_PARTS),
            ).join(functions, functions.c.id == usage_hourly.c.function_id),
            period,
            None,
        )
        query = query.group_by(functions.c.id, functions.c.name)
        query = query.order_by(total.desc(), functions.c.name).limit(limit)
        async with self._engine.connect() as conn:
            rows = (await conn.execute(query)).all()
        return [
            FunctionUsage(
                function_id=row.id,
                name=row.name,
                calls=row.calls,
                cold_calls=row.cold_calls,
                cost=_cost(row),
            )
            for row in rows
        ]

    # --- Сырые события (эндпоинт 6) ---------------------------------------------------

    async def function_events(
        self,
        function_id: uuid.UUID,
        start: datetime | None,
        end: datetime | None,
        limit: int,
        after: tuple[datetime, str] | None,
    ) -> list[RatedEventView]:
        """Принятые события функции от новых к старым по start_ts. До limit + 1 строк."""
        query = (
            select(usage_events, tariff_versions.c.version, rated_usage.c.cost_total)
            .join(
                rated_usage,
                (rated_usage.c.function_id == usage_events.c.function_id)
                & (rated_usage.c.invocation_id == usage_events.c.invocation_id),
            )
            .join(tariff_versions, tariff_versions.c.id == rated_usage.c.tariff_version_id)
            .where(usage_events.c.function_id == function_id)
            .order_by(usage_events.c.start_ts.desc(), usage_events.c.invocation_id.desc())
            .limit(limit + 1)
        )
        if start is not None:
            query = query.where(usage_events.c.start_ts >= start)
        if end is not None:
            query = query.where(usage_events.c.start_ts < end)
        if after is not None:
            position = tuple_(usage_events.c.start_ts, usage_events.c.invocation_id)
            query = query.where(position < tuple_(*after))
        async with self._engine.connect() as conn:
            rows = (await conn.execute(query)).all()
        return [
            RatedEventView(event=event_from_row(row), plan_version=row.version, cost=row.cost_total)
            for row in rows
        ]

    # --- Сверка -----------------------------------------------------------------------

    async def reconcile(
        self, from_ts: datetime | None = None, to_ts: datetime | None = None
    ) -> list[Mismatch]:
        async with self._engine.connect() as conn:
            rows = (
                await conn.execute(text(_RECONCILE_SQL), {"from_ts": from_ts, "to_ts": to_ts})
            ).all()
        return [
            Mismatch(
                function_id=row.function_id,
                tariff_version_id=row.tariff_version_id,
                bucket=row.bucket,
                events_calls=row.events_calls,
                hourly_calls=row.hourly_calls,
                events_cost=row.events_cost,
                hourly_cost=row.hourly_cost,
            )
            for row in rows
        ]
