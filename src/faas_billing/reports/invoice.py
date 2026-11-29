"""Счёт за месяц (эндпоинт 13) и аудит его строки (эндпоинт 14).

Счёт не хранится, а считается при запросе из часовых агрегатов. На каждую версию тарифа,
по которой в месяце были события, — пять строк: calls, duration, memory, cpu, cold_start.
Сумма строки — сумма этой части стоимости, округлённая до 4 знаков half-up; итог счёта —
сумма строк.

Аудит строки пересчитывает каждое сырое событие функцией pricing.rate и складывает ту же
часть. Совпадение с суммой строки в счёте показывает, что агрегат не разошёлся с событиями.
"""

import hashlib
import re
from collections.abc import AsyncIterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal, localcontext
from typing import Literal
from uuid import UUID

from faas_billing.domain.errors import ValidationFailedError
from faas_billing.domain.models import EventData, TariffVersion
from faas_billing.domain.timeutil import isoformat_ms, month_start, next_month_start
from faas_billing.pricing import (
    AMOUNT_PLACES,
    QUANTITY_PLACES,
    ColdStartPolicy,
    CostBreakdown,
    formula_text,
    quantize,
    rate,
)
from faas_billing.pricing.rounding import EXACT

LineType = Literal["calls", "duration", "memory", "cpu", "cold_start"]
LINE_TYPES: tuple[LineType, ...] = ("calls", "duration", "memory", "cpu", "cold_start")
_LINE_TYPE_BY_NAME: dict[str, LineType] = {name: name for name in LINE_TYPES}

_PERIOD = re.compile(r"(\d{4})-(0[1-9]|1[0-2])")
_LINE_ID = re.compile(
    r"(?P<plan>[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})"
    r"-v(?P<version>[1-9]\d{0,8})-(?P<type>calls|duration|memory|cpu|cold_start)"
)


@dataclass(frozen=True, slots=True)
class Month:
    year: int
    month: int

    @property
    def label(self) -> str:
        return f"{self.year:04d}-{self.month:02d}"

    @property
    def start(self) -> datetime:
        return month_start(self.year, self.month)

    @property
    def end(self) -> datetime:
        return next_month_start(self.year, self.month)


def parse_period(period: str, now: datetime) -> Month:
    """YYYY-MM или current (текущий месяц по UTC). Месяц в будущем — 422."""
    current = Month(now.year, now.month)
    if period == "current":
        return current
    match = _PERIOD.fullmatch(period)
    if match is None:
        raise ValidationFailedError(
            "period должен быть месяцем в формате YYYY-MM или словом current", field="period"
        )
    month = Month(int(match.group(1)), int(match.group(2)))
    if (month.year, month.month) > (current.year, current.month):
        raise ValidationFailedError("period не может быть месяцем в будущем", field="period")
    return month


def line_id(plan_id: UUID, version: int, line_type: LineType) -> str:
    """Стабильный непрозрачный id строки: полный UUID плана, номер версии, тип."""
    return f"{plan_id}-v{version}-{line_type}"


def parse_line_id(value: str) -> tuple[UUID, int, LineType] | None:
    match = _LINE_ID.fullmatch(value)
    if match is None:
        return None
    line_type = _LINE_TYPE_BY_NAME[match.group("type")]
    return UUID(match.group("plan")), int(match.group("version")), line_type


# --- Счёт ----------------------------------------------------------------------------


@dataclass(frozen=True, slots=True, kw_only=True)
class VersionTotals:
    """Суммы часового агрегата за месяц по одной версии тарифа."""

    plan_id: UUID
    plan_name: str
    version: TariffVersion
    calls: int
    cold_calls: int
    billable_exec_ms_sum: int
    billable_init_ms_sum: int
    gb_seconds: Decimal
    vcpu_seconds: Decimal
    cost: CostBreakdown  # точная
    updated_at: datetime


@dataclass(frozen=True, slots=True, kw_only=True)
class InvoiceLine:
    id: str
    type: LineType
    plan_id: UUID
    plan_name: str
    plan_version: int
    quantity: Decimal
    unit: str
    rate: Decimal | None
    amount: Decimal


@dataclass(frozen=True, slots=True, kw_only=True)
class Invoice:
    month: Month
    status: Literal["open", "closed"]
    lines: list[InvoiceLine]
    total: Decimal
    updated_at: datetime | None


def _quantity_unit_rate(
    line_type: LineType, version: TariffVersion, totals: VersionTotals
) -> tuple[Decimal, str, Decimal | None]:
    tariff = version.tariff
    match line_type:
        case "calls":
            return Decimal(totals.calls), "call", tariff.price_per_call
        case "duration":
            return Decimal(totals.billable_exec_ms_sum), "ms", tariff.price_per_ms
        case "memory":
            return (
                quantize(totals.gb_seconds, QUANTITY_PLACES),
                "gb_second",
                tariff.price_per_gb_second,
            )
        case "cpu":
            return (
                quantize(totals.vcpu_seconds, QUANTITY_PLACES),
                "vcpu_second",
                tariff.price_per_vcpu_second,
            )
        case "cold_start":
            if tariff.cold_start_policy is ColdStartPolicy.SEPARATE_RATE:
                seconds = Decimal(totals.billable_init_ms_sum) / 1000
                return (
                    quantize(seconds, QUANTITY_PLACES),
                    "init_second",
                    tariff.cold_start_rate_per_second,
                )
            return Decimal(totals.cold_calls), "cold_call", None


def build_invoice(month: Month, rows: Sequence[VersionTotals], now: datetime) -> Invoice:
    """rows отсортированы по имени плана и номеру версии."""
    lines = []
    for totals in rows:
        for line_type in LINE_TYPES:
            quantity, unit, line_rate = _quantity_unit_rate(line_type, totals.version, totals)
            lines.append(
                InvoiceLine(
                    id=line_id(totals.plan_id, totals.version.version, line_type),
                    type=line_type,
                    plan_id=totals.plan_id,
                    plan_name=totals.plan_name,
                    plan_version=totals.version.version,
                    quantity=quantity,
                    unit=unit,
                    rate=line_rate,
                    amount=quantize(getattr(totals.cost, line_type), AMOUNT_PLACES),
                )
            )
    total = sum((line.amount for line in lines), quantize(Decimal(0), AMOUNT_PLACES))
    closed = now >= month.end
    return Invoice(
        month=month,
        status="closed" if closed else "open",
        lines=lines,
        total=total,
        updated_at=max((row.updated_at for row in rows), default=None),
    )


# --- Аудит строки --------------------------------------------------------------------


def event_hash_line(function_id: UUID, event: EventData) -> bytes:
    """Одно событие в events_hash: поля через |, в конце перевод строки.

    function_id|invocation_id|start_ts|duration_ms|init_ms|memory_mb|vcpu|status
    start_ts — ISO 8601 с миллисекундами и Z, vcpu — ровно 3 знака после точки.
    """
    fields = (
        str(function_id),
        event.invocation_id,
        isoformat_ms(event.start_ts),
        str(event.duration_ms),
        str(event.init_ms),
        str(event.memory_mb),
        format(quantize(event.vcpu, 3), "f"),
        event.status,
    )
    return ("|".join(fields) + "\n").encode("utf-8")


@dataclass(slots=True)
class _Sums:
    events: int = 0
    part: Decimal = field(default_factory=Decimal)
    billable_exec_ms: int = 0
    billable_init_ms: int = 0
    cold_calls: int = 0
    gb_seconds: Decimal = field(default_factory=Decimal)
    vcpu_seconds: Decimal = field(default_factory=Decimal)


@dataclass(frozen=True, slots=True, kw_only=True)
class LineAudit:
    line_id: str
    type: LineType
    formula: str
    plan_id: UUID
    plan_name: str
    version: TariffVersion
    rate: Decimal | None
    events_count: int
    duplicates_dropped: int
    events_hash: str
    intermediate: dict[str, int | Decimal]
    amount: Decimal


async def audit_line(
    *,
    line_type: LineType,
    plan_id: UUID,
    plan_name: str,
    version: TariffVersion,
    events: AsyncIterable[tuple[UUID, EventData]],
    duplicates_dropped: int,
) -> LineAudit:
    """Пересчитывает строку по сырым событиям.

    events — события строки, отсортированные по (function_id, invocation_id): у строки
    cold_start только холодные, у остальных все события версии за месяц. Каждое событие
    тарифицируется заново функцией pricing.rate, складывается часть стоимости этой строки,
    а поля события добавляются в SHA-256 (events_hash).
    """
    sums = _Sums()
    digest = hashlib.sha256()
    async for function_id, event in events:
        cost = rate(version.tariff, event.usage)
        digest.update(event_hash_line(function_id, event))
        with localcontext(EXACT):
            sums.events += 1
            sums.part += getattr(cost.parts, line_type)
            sums.billable_exec_ms += cost.billable_exec_ms
            sums.billable_init_ms += cost.billable_init_ms
            sums.cold_calls += int(event.is_cold)
            sums.gb_seconds += cost.gb_seconds
            sums.vcpu_seconds += cost.vcpu_seconds

    intermediate: dict[str, int | Decimal]
    match line_type:
        case "calls":
            intermediate = {"calls": sums.events}
        case "duration":
            intermediate = {"billable_ms_sum": sums.billable_exec_ms}
        case "memory":
            intermediate = {
                "billable_ms_sum": sums.billable_exec_ms,
                "gb_seconds": quantize(sums.gb_seconds, QUANTITY_PLACES),
            }
        case "cpu":
            intermediate = {
                "billable_ms_sum": sums.billable_exec_ms,
                "vcpu_seconds": quantize(sums.vcpu_seconds, QUANTITY_PLACES),
            }
        case "cold_start":
            intermediate = {
                "cold_calls": sums.cold_calls,
                "init_billable_ms_sum": sums.billable_init_ms,
            }

    tariff = version.tariff
    line_rate = {
        "calls": tariff.price_per_call,
        "duration": tariff.price_per_ms,
        "memory": tariff.price_per_gb_second,
        "cpu": tariff.price_per_vcpu_second,
        "cold_start": tariff.cold_start_rate_per_second,
    }[line_type]
    return LineAudit(
        line_id=line_id(plan_id, version.version, line_type),
        type=line_type,
        formula=formula_text(line_type, tariff.cold_start_policy),
        plan_id=plan_id,
        plan_name=plan_name,
        version=version,
        rate=line_rate,
        events_count=sums.events,
        duplicates_dropped=duplicates_dropped,
        events_hash=digest.hexdigest(),
        intermediate=intermediate,
        amount=quantize(sums.part, AMOUNT_PLACES),
    )
