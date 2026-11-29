"""Потребление за период (эндпоинты 1–3): чистые функции поверх сумм часового агрегата.

Округление (контракт, раздел 1):
- где есть разбивка (сводка), каждая часть округляется до 4 знаков, итог — сумма частей;
- где разбивки нет (точка ряда, топ), до 4 знаков округляется точная сумма;
- ГБ·с и vCPU·с — 3 знака, проценты и средние — 1 знак. Везде half-up.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Literal
from uuid import UUID

from faas_billing.domain.models import UsageTotals
from faas_billing.domain.timeutil import DAY, HOUR, ceil_hour, floor_day, floor_hour
from faas_billing.pricing import AMOUNT_PLACES, QUANTITY_PLACES, CostBreakdown, quantize

Granularity = Literal["hour", "day"]
MAX_POINTS = 1000
RATIO_PLACES = 1


@dataclass(frozen=True, slots=True)
class Period:
    """Полуинтервал [start, end) в UTC."""

    start: datetime
    end: datetime

    @property
    def length(self) -> timedelta:
        return self.end - self.start

    def previous(self) -> "Period":
        """Предыдущий период той же длины."""
        return Period(self.start - self.length, self.start)


def hour_period(start: datetime, end: datetime) -> Period:
    """Агрегаты часовые: from округляется вниз до часа, to — вверх."""
    return Period(floor_hour(start), ceil_hour(end))


def zero_totals() -> UsageTotals:
    return UsageTotals(
        calls=0,
        cold_calls=0,
        duration_ms_sum=0,
        gb_seconds=Decimal(0),
        vcpu_seconds=Decimal(0),
        cost=CostBreakdown.zero(),
        updated_at=None,
    )


def ratio_pct(part: Decimal | int, whole: Decimal | int) -> Decimal | None:
    """Доля в процентах с одним знаком. None, если делить не на что."""
    if whole == 0:
        return None
    return quantize(Decimal(part) * 100 / Decimal(whole), RATIO_PLACES)


def average(total: int | Decimal, count: int) -> Decimal | None:
    if count == 0:
        return None
    return quantize(Decimal(total) / count, RATIO_PLACES)


def change_pct(current: int, previous: int) -> Decimal | None:
    """Изменение к предыдущему периоду в процентах. None, если раньше вызовов не было."""
    if previous == 0:
        return None
    return quantize(Decimal(current - previous) * 100 / previous, RATIO_PLACES)


@dataclass(frozen=True, slots=True, kw_only=True)
class Summary:
    period: Period
    calls: int
    calls_change_pct: Decimal | None
    cold_calls: int
    duration_ms_sum: int
    duration_ms_avg: Decimal | None
    gb_seconds: Decimal
    vcpu_seconds: Decimal
    cost: CostBreakdown  # части по 4 знака; итог — cost.total
    updated_at: datetime | None


def build_summary(period: Period, totals: UsageTotals, previous_calls: int) -> Summary:
    return Summary(
        period=period,
        calls=totals.calls,
        calls_change_pct=change_pct(totals.calls, previous_calls),
        cold_calls=totals.cold_calls,
        duration_ms_sum=totals.duration_ms_sum,
        duration_ms_avg=average(totals.duration_ms_sum, totals.calls),
        gb_seconds=quantize(totals.gb_seconds, QUANTITY_PLACES),
        vcpu_seconds=quantize(totals.vcpu_seconds, QUANTITY_PLACES),
        cost=totals.cost.rounded(AMOUNT_PLACES),
        updated_at=totals.updated_at,
    )


def bucket_starts(period: Period, granularity: Granularity) -> list[datetime]:
    """Начала точек ряда. Сутки по UTC; крайние сутки могут быть неполными."""
    step = HOUR if granularity == "hour" else DAY
    current = period.start if granularity == "hour" else floor_day(period.start)
    starts = []
    while current < period.end:
        starts.append(current)
        current += step
    return starts


def points_count(period: Period, granularity: Granularity) -> int:
    step = HOUR if granularity == "hour" else DAY
    first = period.start if granularity == "hour" else floor_day(period.start)
    return -(-(period.end - first) // step)  # деление с округлением вверх


@dataclass(frozen=True, slots=True, kw_only=True)
class SeriesPoint:
    bucket_ts: datetime
    calls: int
    cold_calls: int
    duration_ms_sum: int
    gb_seconds: Decimal
    vcpu_seconds: Decimal
    cost: Decimal


def build_series(
    starts: Sequence[datetime], totals: Mapping[datetime, UsageTotals]
) -> list[SeriesPoint]:
    """Точки от старых к новым. Пустой интервал — точка с нулями."""
    points = []
    for start in starts:
        item = totals.get(start, zero_totals())
        points.append(
            SeriesPoint(
                bucket_ts=start,
                calls=item.calls,
                cold_calls=item.cold_calls,
                duration_ms_sum=item.duration_ms_sum,
                gb_seconds=quantize(item.gb_seconds, QUANTITY_PLACES),
                vcpu_seconds=quantize(item.vcpu_seconds, QUANTITY_PLACES),
                cost=quantize(item.cost.total, AMOUNT_PLACES),
            )
        )
    return points


@dataclass(frozen=True, slots=True, kw_only=True)
class FunctionUsage:
    function_id: UUID
    name: str
    calls: int
    cold_calls: int
    cost: CostBreakdown  # точная


@dataclass(frozen=True, slots=True, kw_only=True)
class TopFunction:
    function_id: UUID
    name: str
    calls: int
    cold_start_pct: Decimal | None
    cost: Decimal


def build_top(rows: Sequence[FunctionUsage]) -> list[TopFunction]:
    """rows уже отсортированы по убыванию точной стоимости."""
    return [
        TopFunction(
            function_id=row.function_id,
            name=row.name,
            calls=row.calls,
            cold_start_pct=ratio_pct(row.cold_calls, row.calls),
            cost=quantize(row.cost.total, AMOUNT_PLACES),
        )
        for row in rows
    ]
