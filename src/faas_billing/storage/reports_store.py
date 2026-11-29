"""Запросы отчётов: чтение агрегатов, событий, журнала и аудита; сверка."""

from datetime import datetime

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from faas_billing.reports.reconcile import Mismatch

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
