"""Сущности предметной области. Обычные dataclass, без фреймворков."""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from uuid import UUID

from faas_billing.pricing import CostBreakdown, Tariff, Usage

# Ключ дедупликации: (function_id, invocation_id).
EventKey = tuple[UUID, str]


class JournalStatus(StrEnum):
    ACCEPTED = "accepted"
    DUPLICATE = "duplicate"
    REJECTED = "rejected"


class ReasonCode(StrEnum):
    DUPLICATE = "duplicate"
    CONFLICT = "conflict"
    INVALID_FIELD = "invalid_field"
    TOO_OLD = "too_old"
    IN_FUTURE = "in_future"
    NO_PLAN_VERSION = "no_plan_version"


# Тексты причин для журнала. У invalid_field текст — первая ошибка поля.
REASON_TEXTS: dict[ReasonCode, str] = {
    ReasonCode.DUPLICATE: "повтор invocation_id",
    ReasonCode.CONFLICT: "повтор invocation_id с другими данными, учтено первое событие",
    ReasonCode.TOO_OLD: "start_ts старше 30 дней",
    ReasonCode.IN_FUTURE: "start_ts позже чем через 5 минут",
    ReasonCode.NO_PLAN_VERSION: "на start_ts у плана не было действующей версии тарифа",
}

MAX_REASON_LENGTH = 200


@dataclass(frozen=True, slots=True, kw_only=True)
class EventData:
    """Событие после проверки: время в UTC с миллисекундами, vcpu ровно с 3 знаками.

    Два события с одним ключом считаются одинаковыми, если равны все эти поля.
    """

    invocation_id: str
    start_ts: datetime
    duration_ms: int
    init_ms: int
    memory_mb: int
    vcpu: Decimal
    status: str  # "ok" или "error"

    @property
    def usage(self) -> Usage:
        return Usage(
            duration_ms=self.duration_ms,
            init_ms=self.init_ms,
            memory_mb=self.memory_mb,
            vcpu=self.vcpu,
        )

    @property
    def is_cold(self) -> bool:
        return self.init_ms > 0


@dataclass(frozen=True, slots=True, kw_only=True)
class Rejection:
    """Почему событие не принято. invocation_id и start_ts — если удалось их прочитать."""

    reason_code: ReasonCode
    reason: str
    invocation_id: str | None = None
    start_ts: datetime | None = None


@dataclass(frozen=True, slots=True)
class AcceptedItem:
    index: int
    event: EventData


@dataclass(frozen=True, slots=True)
class RejectedItem:
    index: int
    rejection: Rejection


IngestItem = AcceptedItem | RejectedItem


@dataclass(frozen=True, slots=True, kw_only=True)
class IngestMessage:
    """Одно сообщение в очереди = один запрос POST /v1/events со всеми его событиями."""

    request_id: UUID
    received_at: datetime
    function_id: UUID
    plan_id: UUID
    items: tuple[IngestItem, ...]


@dataclass(frozen=True, slots=True, kw_only=True)
class JournalEntry:
    """Строка журнала приёма."""

    request_id: UUID
    item_index: int
    received_at: datetime
    function_id: UUID
    invocation_id: str | None
    start_ts: datetime | None
    status: JournalStatus
    reason_code: ReasonCode | None
    reason: str | None


@dataclass(frozen=True, slots=True, kw_only=True)
class FunctionAuth:
    """Функция, найденная по API-ключу."""

    id: UUID
    plan_id: UUID


@dataclass(frozen=True, slots=True, kw_only=True)
class TariffVersion:
    id: UUID
    plan_id: UUID
    version: int
    valid_from: datetime
    tariff: Tariff
    created_at: datetime
    created_by: str


class VersionStatus(StrEnum):
    SCHEDULED = "scheduled"  # ещё не действует
    ACTIVE = "active"  # действует сейчас
    ARCHIVED = "archived"  # заменена следующей


@dataclass(frozen=True, slots=True, kw_only=True)
class Plan:
    id: UUID
    name: str
    created_at: datetime


@dataclass(frozen=True, slots=True, kw_only=True)
class PlanWithVersions:
    plan: Plan
    versions: tuple[TariffVersion, ...]  # по возрастанию номера


@dataclass(frozen=True, slots=True, kw_only=True)
class PlanRef:
    """План в ответах о функциях: version — номер действующей сейчас версии."""

    id: UUID
    name: str
    version: int | None


@dataclass(frozen=True, slots=True, kw_only=True)
class FunctionView:
    id: UUID
    name: str
    plan: PlanRef
    created_at: datetime


@dataclass(frozen=True, slots=True, kw_only=True)
class RatedEventView:
    """Принятое событие с версией тарифа и стоимостью (эндпоинт 6)."""

    event: EventData
    plan_version: int
    cost: Decimal


@dataclass(frozen=True, slots=True, kw_only=True)
class UsageTotals:
    """Суммы часового агрегата за период. Стоимость — точная, округляется при показе."""

    calls: int
    cold_calls: int
    duration_ms_sum: int
    gb_seconds: Decimal
    vcpu_seconds: Decimal
    cost: CostBreakdown
    updated_at: datetime | None
