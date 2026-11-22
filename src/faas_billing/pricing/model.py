"""Данные для расчёта стоимости: тариф, потребление одного вызова и результат расчёта.

Конструкторы проверяют типы: деньги и vCPU принимаются только как Decimal, время и память
только как int. Передать сюда float не получится, будет TypeError.
"""

from dataclasses import dataclass
from decimal import Decimal, localcontext
from enum import StrEnum

from faas_billing.pricing.rounding import EXACT, quantize


class ColdStartPolicy(StrEnum):
    """Как оплачивается время инициализации при холодном старте."""

    FREE = "free"  # бесплатно
    AS_DURATION = "as_duration"  # как время исполнения: ставка за мс плюс ресурсы
    SEPARATE_RATE = "separate_rate"  # своя ставка за секунду инициализации


def _check_int(name: str, value: object, minimum: int) -> None:
    # bool — подкласс int в Python, но True вместо числа миллисекунд — явная ошибка.
    if not isinstance(value, int) or isinstance(value, bool):
        raise TypeError(f"{name} должен быть int, получено {type(value).__name__}")
    if value < minimum:
        raise ValueError(f"{name} должен быть не меньше {minimum}, получено {value}")


def _check_decimal(name: str, value: object, *, positive: bool = False) -> None:
    if not isinstance(value, Decimal):
        raise TypeError(f"{name} должен быть Decimal, получено {type(value).__name__}")
    if not value.is_finite():
        raise ValueError(f"{name} должен быть конечным числом, получено {value}")
    if positive and value <= 0:
        raise ValueError(f"{name} должен быть больше 0, получено {value}")
    if not positive and value < 0:
        raise ValueError(f"{name} должен быть не меньше 0, получено {value}")


@dataclass(frozen=True, slots=True, kw_only=True)
class Tariff:
    """Параметры версии тарифа, которые участвуют в формуле."""

    price_per_call: Decimal
    price_per_ms: Decimal
    price_per_gb_second: Decimal
    price_per_vcpu_second: Decimal
    rounding_ms: int
    min_duration_ms: int
    cold_start_policy: ColdStartPolicy
    cold_start_rate_per_second: Decimal | None = None

    def __post_init__(self) -> None:
        _check_decimal("price_per_call", self.price_per_call)
        _check_decimal("price_per_ms", self.price_per_ms)
        _check_decimal("price_per_gb_second", self.price_per_gb_second)
        _check_decimal("price_per_vcpu_second", self.price_per_vcpu_second)
        _check_int("rounding_ms", self.rounding_ms, minimum=1)
        _check_int("min_duration_ms", self.min_duration_ms, minimum=0)
        if not isinstance(self.cold_start_policy, ColdStartPolicy):
            raise TypeError("cold_start_policy должен быть ColdStartPolicy")
        if self.cold_start_policy is ColdStartPolicy.SEPARATE_RATE:
            if self.cold_start_rate_per_second is None:
                raise ValueError("cold_start_rate_per_second обязателен при separate_rate")
            _check_decimal("cold_start_rate_per_second", self.cold_start_rate_per_second)
        elif self.cold_start_rate_per_second is not None:
            raise ValueError("cold_start_rate_per_second задаётся только при separate_rate")


@dataclass(frozen=True, slots=True, kw_only=True)
class Usage:
    """Что потребил один вызов. duration_ms и init_ms не пересекаются."""

    duration_ms: int
    memory_mb: int
    vcpu: Decimal
    init_ms: int = 0

    def __post_init__(self) -> None:
        _check_int("duration_ms", self.duration_ms, minimum=0)
        _check_int("init_ms", self.init_ms, minimum=0)
        _check_int("memory_mb", self.memory_mb, minimum=1)
        _check_decimal("vcpu", self.vcpu, positive=True)

    @property
    def is_cold(self) -> bool:
        """Холодный старт: init_ms больше нуля (контракт, эндпоинт 6)."""
        return self.init_ms > 0


@dataclass(frozen=True, slots=True, kw_only=True)
class CostBreakdown:
    """Пять частей стоимости. Итог всегда равен сумме частей."""

    calls: Decimal
    duration: Decimal
    memory: Decimal
    cpu: Decimal
    cold_start: Decimal

    @classmethod
    def zero(cls) -> "CostBreakdown":
        return cls(
            calls=Decimal(0),
            duration=Decimal(0),
            memory=Decimal(0),
            cpu=Decimal(0),
            cold_start=Decimal(0),
        )

    @property
    def total(self) -> Decimal:
        with localcontext(EXACT):
            return self.calls + self.duration + self.memory + self.cpu + self.cold_start

    def __add__(self, other: "CostBreakdown") -> "CostBreakdown":
        """Сумма по частям: так складываются события в агрегат."""
        with localcontext(EXACT):
            return CostBreakdown(
                calls=self.calls + other.calls,
                duration=self.duration + other.duration,
                memory=self.memory + other.memory,
                cpu=self.cpu + other.cpu,
                cold_start=self.cold_start + other.cold_start,
            )

    def times(self, count: int) -> "CostBreakdown":
        """Стоимость count одинаковых вызовов."""
        with localcontext(EXACT):
            return CostBreakdown(
                calls=self.calls * count,
                duration=self.duration * count,
                memory=self.memory * count,
                cpu=self.cpu * count,
                cold_start=self.cold_start * count,
            )

    def rounded(self, places: int) -> "CostBreakdown":
        """Каждая часть округляется отдельно. Итог — сумма уже округлённых частей."""
        return CostBreakdown(
            calls=quantize(self.calls, places),
            duration=quantize(self.duration, places),
            memory=quantize(self.memory, places),
            cpu=quantize(self.cpu, places),
            cold_start=quantize(self.cold_start, places),
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class EventCost:
    """Результат тарификации одного вызова.

    billable_exec_ms и billable_init_ms — время после округления по тарифу.
    gb_seconds и vcpu_seconds — точные, по тарифицируемому времени исполнения.
    parts — пять частей стоимости, каждая округлена до 10 знаков.
    """

    billable_exec_ms: int
    billable_init_ms: int
    gb_seconds: Decimal
    vcpu_seconds: Decimal
    parts: CostBreakdown

    @property
    def total(self) -> Decimal:
        return self.parts.total


@dataclass(frozen=True, slots=True, kw_only=True)
class Estimate:
    """Ответ калькулятора: разбивка с 4 знаками и цена одного тёплого вызова с 10 знаками."""

    breakdown: CostBreakdown
    cost_per_call: Decimal

    @property
    def total(self) -> Decimal:
        return self.breakdown.total
