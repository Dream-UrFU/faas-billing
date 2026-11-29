"""Pydantic-модели запросов и ответов. Не выходят за пределы слоя api."""

import re
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    Field,
    ValidationInfo,
    field_validator,
)

from faas_billing.api.event_validation import MAX_MEMORY_MB, Vcpu
from faas_billing.api.types import Money, Number, Timestamp
from faas_billing.pricing import ColdStartPolicy, CostBreakdown, Tariff


class ErrorDetailOut(BaseModel):
    field: str | None
    message: str


class ErrorBodyOut(BaseModel):
    code: str
    message: str
    field: str | None
    # Есть только у validation_error: все ошибки сразу, чтобы подсветить несколько полей.
    details: list[ErrorDetailOut] | None = None


class ErrorOut(BaseModel):
    error: ErrorBodyOut


class HealthOut(BaseModel):
    status: Literal["ok"]


class ReadyOut(BaseModel):
    status: Literal["ok"]
    checks: dict[str, Literal["ok"]]


# --- 0. POST /v1/events ---------------------------------------------------------------


class IngestResultOut(BaseModel):
    invocation_id: str | None
    status: Literal["accepted", "rejected"]
    reason_code: str | None
    reason: str | None


class IngestOut(BaseModel):
    accepted: int
    rejected: int
    results: list[IngestResultOut]
    # Нового поля нет в контракте, контракт разрешает добавлять поля в ответы.
    request_id: UUID


# --- Общие части ----------------------------------------------------------------------


class CostBreakdownOut(BaseModel):
    calls: Money
    duration: Money
    memory: Money
    cpu: Money
    cold_start: Money

    @classmethod
    def of(cls, cost: CostBreakdown) -> "CostBreakdownOut":
        return cls(
            calls=cost.calls,
            duration=cost.duration,
            memory=cost.memory,
            cpu=cost.cpu,
            cold_start=cost.cold_start,
        )


class PeriodOut(BaseModel):
    from_: Timestamp = Field(serialization_alias="from")
    to: Timestamp


class PlanRefOut(BaseModel):
    id: UUID
    name: str
    version: int | None = Field(description="Номер версии, действующей сейчас")


# --- 1–3. Потребление -----------------------------------------------------------------


class SummaryOut(BaseModel):
    period: PeriodOut
    calls: int
    calls_change_pct: Number | None
    cold_calls: int
    duration_ms_sum: int
    duration_ms_avg: Number | None
    gb_seconds: Money
    vcpu_seconds: Money
    cost_total: Money
    cost_breakdown: CostBreakdownOut
    updated_at: Timestamp | None


class SeriesPointOut(BaseModel):
    bucket_ts: Timestamp
    calls: int
    cold_calls: int
    duration_ms_sum: int
    gb_seconds: Money
    vcpu_seconds: Money
    cost: Money


class TimeseriesOut(BaseModel):
    granularity: Literal["hour", "day"]
    points: list[SeriesPointOut]


class TopFunctionOut(BaseModel):
    function_id: UUID
    name: str
    calls: int
    cold_start_pct: Number | None
    cost: Money


class TopFunctionsOut(BaseModel):
    items: list[TopFunctionOut]


# --- 4–6. Функции ---------------------------------------------------------------------

_FUNCTION_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")


def _check_function_name(value: str) -> str:
    if not _FUNCTION_NAME.fullmatch(value):
        raise ValueError(
            "должен содержать 1–63 символа: строчные латинские буквы, цифры и дефис, "
            "начинаться с буквы или цифры"
        )
    return value


class FunctionIn(BaseModel):
    name: Annotated[str, Field(strict=True), AfterValidator(_check_function_name)]
    plan_id: str = Field(strict=True, description="id существующего плана")
    mode: Literal["production"] | None = Field(
        default=None, description="В MVP принимается только production"
    )


class FunctionOut(BaseModel):
    id: UUID
    name: str
    mode: Literal["production"] = "production"
    plan: PlanRefOut
    created_at: Timestamp


class FunctionCreatedOut(BaseModel):
    id: UUID
    name: str
    mode: Literal["production"] = "production"
    plan: PlanRefOut
    api_key: str = Field(description="Приходит целиком только в этом ответе")
    created_at: Timestamp


class FunctionsPageOut(BaseModel):
    items: list[FunctionOut]
    next_cursor: str | None


class FunctionEventOut(BaseModel):
    invocation_id: str
    start_ts: Timestamp
    duration_ms: int
    init_ms: int
    memory_mb: int
    vcpu: Number
    cold_start: bool
    status: Literal["ok", "error"]
    plan_version: int
    cost: Money


class FunctionEventsPageOut(BaseModel):
    items: list[FunctionEventOut]
    next_cursor: str | None


# --- 7–10. Тарифы ---------------------------------------------------------------------

_PRICE = re.compile(r"(0|[1-9]\d{0,9})(\.\d{1,10})?")


def _check_price(value: str) -> str:
    if not _PRICE.fullmatch(value):
        raise ValueError(
            "должен быть строкой с числом не меньше 0: до 10 цифр до точки и до 10 после"
        )
    return value


Price = Annotated[str, Field(strict=True, examples=["0.0000002"]), AfterValidator(_check_price)]


class RatesIn(BaseModel):
    """Поля версии тарифа, которые участвуют в формуле."""

    price_per_call: Price
    price_per_ms: Price
    price_per_gb_second: Price
    price_per_vcpu_second: Price
    rounding_ms: int = Field(strict=True, ge=1, le=1000)
    min_duration_ms: int = Field(strict=True, ge=0, le=60_000)
    cold_start_policy: Literal["free", "as_duration", "separate_rate"]
    cold_start_rate_per_second: Price | None = Field(default=None, validate_default=True)

    @field_validator("cold_start_rate_per_second")
    @classmethod
    def _rate_matches_policy(cls, value: str | None, info: ValidationInfo) -> str | None:
        policy = info.data.get("cold_start_policy")
        if policy == "separate_rate" and value is None:
            raise ValueError("обязателен при separate_rate")
        if policy is not None and policy != "separate_rate" and value is not None:
            raise ValueError("задаётся только при separate_rate, иначе null")
        return value

    def to_tariff(self) -> Tariff:
        rate = self.cold_start_rate_per_second
        return Tariff(
            price_per_call=Decimal(self.price_per_call),
            price_per_ms=Decimal(self.price_per_ms),
            price_per_gb_second=Decimal(self.price_per_gb_second),
            price_per_vcpu_second=Decimal(self.price_per_vcpu_second),
            rounding_ms=self.rounding_ms,
            min_duration_ms=self.min_duration_ms,
            cold_start_policy=ColdStartPolicy(self.cold_start_policy),
            cold_start_rate_per_second=Decimal(rate) if rate is not None else None,
        )


class VersionIn(RatesIn):
    valid_from: AwareDatetime | None = Field(
        default=None, description="Не раньше чем через 60 с; по умолчанию «сейчас + 60 с»"
    )


class PlanIn(VersionIn):
    name: str = Field(strict=True, min_length=1, max_length=64)
    valid_from: AwareDatetime | None = Field(
        default=None, description="Первая версия: любая дата, по умолчанию «сейчас»"
    )


class VersionOut(BaseModel):
    version: int
    status: Literal["scheduled", "active", "archived"]
    valid_from: Timestamp
    price_per_call: Money
    price_per_ms: Money
    price_per_gb_second: Money
    price_per_vcpu_second: Money
    rounding_ms: int
    min_duration_ms: int
    cold_start_policy: Literal["free", "as_duration", "separate_rate"]
    cold_start_rate_per_second: Money | None
    created_at: Timestamp
    created_by: str


class VersionRefOut(BaseModel):
    version: int
    valid_from: Timestamp


class PlanItemOut(BaseModel):
    id: UUID
    name: str
    current_version: VersionRefOut | None
    scheduled_version: VersionRefOut | None
    created_at: Timestamp


class PlansOut(BaseModel):
    items: list[PlanItemOut]


class PlanCreatedOut(BaseModel):
    id: UUID
    name: str
    version: VersionOut


class VersionsOut(BaseModel):
    items: list[VersionOut]


# --- 11. GET /v1/functions/{id} -------------------------------------------------------


class PercentilesOut(BaseModel):
    p50: int | None
    p95: int | None
    p99: int | None


class ColdStartStatsOut(BaseModel):
    calls: int
    calls_pct: Number | None
    init_ms_avg: Number | None
    cost: Money
    cost_pct: Number | None


class FunctionStatsOut(BaseModel):
    calls: int
    duration_ms_sum: int
    duration_ms: PercentilesOut
    cold_start: ColdStartStatsOut
    cost_total: Money


class FunctionDetailsOut(BaseModel):
    id: UUID
    name: str
    mode: Literal["production"] = "production"
    plan: PlanRefOut
    created_at: Timestamp
    stats: FunctionStatsOut


# --- 12. POST /v1/plans/calculate -----------------------------------------------------


class CalculateIn(BaseModel):
    rates: RatesIn
    calls: int = Field(strict=True, ge=1, le=10**12)
    duration_ms: int = Field(strict=True, ge=0, le=900_000)
    memory_mb: int = Field(strict=True, gt=0, le=MAX_MEMORY_MB)
    vcpu: Vcpu
    cold_calls: int = Field(default=0, strict=True, ge=0)
    init_ms: int = Field(default=0, strict=True, ge=0, le=60_000)

    @field_validator("cold_calls")
    @classmethod
    def _not_more_than_calls(cls, value: int, info: ValidationInfo) -> int:
        calls = info.data.get("calls")
        if calls is not None and value > calls:
            raise ValueError("должен быть не больше calls")
        return value


class CalculateOut(BaseModel):
    cost_total: Money
    cost_per_call: Money = Field(description="Стоимость одного тёплого вызова, 10 знаков")
    cost_breakdown: CostBreakdownOut


# --- 13–14. Счёт ----------------------------------------------------------------------


class PlanShortOut(BaseModel):
    id: UUID
    name: str


class InvoiceLineOut(BaseModel):
    id: str
    type: Literal["calls", "duration", "memory", "cpu", "cold_start"]
    plan: PlanShortOut
    plan_version: int
    quantity: Money
    unit: str
    rate: Money | None
    amount: Money


class InvoiceOut(BaseModel):
    id: str
    period: str
    status: Literal["open", "closed"]
    currency: Literal["RUB"] = "RUB"
    lines: list[InvoiceLineOut]
    total: Money
    updated_at: Timestamp | None


class AuditPlanOut(BaseModel):
    id: UUID
    name: str
    version: int


class AuditParamsOut(BaseModel):
    rounding_ms: int
    min_duration_ms: int
    cold_start_policy: Literal["free", "as_duration", "separate_rate"]


class LineAuditOut(BaseModel):
    line_id: str
    type: Literal["calls", "duration", "memory", "cpu", "cold_start"]
    formula: str
    plan: AuditPlanOut
    rate: Money | None
    params: AuditParamsOut
    events_count: int
    duplicates_dropped: int
    events_hash: str
    intermediate: dict[str, int | str]
    amount: Money


# --- 15. GET /v1/events ---------------------------------------------------------------


class JournalItemOut(BaseModel):
    received_at: Timestamp
    invocation_id: str | None
    function_id: UUID
    function_name: str
    start_ts: Timestamp | None
    status: Literal["accepted", "duplicate", "rejected"]
    reason_code: str | None
    reason: str | None


class JournalPageOut(BaseModel):
    items: list[JournalItemOut]
    next_cursor: str | None


# --- 16. GET /v1/audit-log ------------------------------------------------------------


class AuditItemOut(BaseModel):
    ts: Timestamp
    actor: str
    action: str
    plan: PlanShortOut
    from_version: int | None
    to_version: int


class AuditPageOut(BaseModel):
    items: list[AuditItemOut]
    next_cursor: str | None
