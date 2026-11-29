"""Статистика функции за период (эндпоинт 11). Считается по сырым событиям.

Перцентили считает PostgreSQL функцией percentile_disc: она возвращает значение, которое
действительно встречалось в данных (целое число миллисекунд), без интерполяции и float.
"""

from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal

from faas_billing.pricing import AMOUNT_PLACES, CostBreakdown, quantize
from faas_billing.reports.usage import RATIO_PLACES, ratio_pct

MAX_PERIOD = timedelta(days=31)


@dataclass(frozen=True, slots=True, kw_only=True)
class FunctionStatsRaw:
    """Что возвращает запрос: точные суммы без округления."""

    calls: int
    duration_ms_sum: int
    p50: int | None
    p95: int | None
    p99: int | None
    cold_calls: int
    init_ms_avg: Decimal | None
    cost: CostBreakdown


@dataclass(frozen=True, slots=True, kw_only=True)
class FunctionStats:
    calls: int
    duration_ms_sum: int
    p50: int | None
    p95: int | None
    p99: int | None
    cold_calls: int
    cold_calls_pct: Decimal | None
    init_ms_avg: Decimal | None
    cold_start_cost: Decimal
    cold_start_cost_pct: Decimal | None
    cost_total: Decimal


def build_function_stats(raw: FunctionStatsRaw) -> FunctionStats:
    """Без событий: счётчики 0, суммы 0.0000, перцентили и доли — None (контракт)."""
    total = raw.cost.total
    return FunctionStats(
        calls=raw.calls,
        duration_ms_sum=raw.duration_ms_sum,
        p50=raw.p50,
        p95=raw.p95,
        p99=raw.p99,
        cold_calls=raw.cold_calls,
        cold_calls_pct=ratio_pct(raw.cold_calls, raw.calls),
        init_ms_avg=quantize(raw.init_ms_avg, RATIO_PLACES)
        if raw.init_ms_avg is not None
        else None,
        cold_start_cost=quantize(raw.cost.cold_start, AMOUNT_PLACES),
        cold_start_cost_pct=ratio_pct(raw.cost.cold_start, total) if raw.calls else None,
        cost_total=quantize(total, AMOUNT_PLACES),
    )
