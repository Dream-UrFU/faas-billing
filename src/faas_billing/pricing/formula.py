"""Формула тарификации (контракт, раздел 4). Единственное место, где считается стоимость.

    exec_ms  = max(min_duration_ms, round_up(duration_ms, rounding_ms))
    init_bms = round_up(init_ms, rounding_ms)
    gb       = memory_mb / 1024

    calls    = price_per_call
    duration = exec_ms · price_per_ms
    memory   = exec_ms / 1000 · gb   · price_per_gb_second
    cpu      = exec_ms / 1000 · vcpu · price_per_vcpu_second

    cold_start при cold_start_policy:
      free           0
      as_duration    init_bms · price_per_ms
                     + init_bms / 1000 · (gb · price_per_gb_second + vcpu · price_per_vcpu_second)
      separate_rate  init_bms / 1000 · cold_start_rate_per_second

    cost = calls + duration + memory + cpu + cold_start

Каждая часть события округляется до 10 знаков half-up, стоимость события равна сумме
округлённых частей. До этого округления все вычисления точные (контекст EXACT).
"""

from decimal import Decimal, localcontext
from typing import assert_never

from faas_billing.pricing.model import (
    ColdStartPolicy,
    CostBreakdown,
    Estimate,
    EventCost,
    Tariff,
    Usage,
)
from faas_billing.pricing.rounding import AMOUNT_PLACES, EVENT_PLACES, EXACT

MS_PER_SECOND = 1000
MB_PER_GB = 1024


def round_up(value: int, step: int) -> int:
    """Округление вверх до кратного step, в целых числах: round_up(455, 100) == 500."""
    return (value + step - 1) // step * step


def billable_exec_ms(tariff: Tariff, duration_ms: int) -> int:
    """Тарифицируемое время исполнения: округление вверх, затем не меньше минимума."""
    return max(tariff.min_duration_ms, round_up(duration_ms, tariff.rounding_ms))


def billable_init_ms(tariff: Tariff, init_ms: int) -> int:
    """Тарифицируемое время инициализации: только округление вверх, без минимума."""
    return round_up(init_ms, tariff.rounding_ms)


def _cold_start(tariff: Tariff, init_bms: int, gb: Decimal, vcpu: Decimal) -> Decimal:
    init_seconds = Decimal(init_bms) / MS_PER_SECOND
    policy = tariff.cold_start_policy
    match policy:
        case ColdStartPolicy.FREE:
            return Decimal(0)
        case ColdStartPolicy.AS_DURATION:
            resources = gb * tariff.price_per_gb_second + vcpu * tariff.price_per_vcpu_second
            return init_bms * tariff.price_per_ms + init_seconds * resources
        case ColdStartPolicy.SEPARATE_RATE:
            rate_per_second = tariff.cold_start_rate_per_second
            # Tariff не создаётся с separate_rate без ставки, assert только сужает тип.
            assert rate_per_second is not None
            return init_seconds * rate_per_second
        case _:
            assert_never(policy)


def rate(tariff: Tariff, usage: Usage) -> EventCost:
    """Стоимость одного вызова по версии тарифа."""
    exec_ms = billable_exec_ms(tariff, usage.duration_ms)
    init_bms = billable_init_ms(tariff, usage.init_ms)
    with localcontext(EXACT):
        gb = Decimal(usage.memory_mb) / MB_PER_GB
        exec_seconds = Decimal(exec_ms) / MS_PER_SECOND
        gb_seconds = exec_seconds * gb
        vcpu_seconds = exec_seconds * usage.vcpu
        exact = CostBreakdown(
            calls=tariff.price_per_call,
            duration=exec_ms * tariff.price_per_ms,
            memory=gb_seconds * tariff.price_per_gb_second,
            cpu=vcpu_seconds * tariff.price_per_vcpu_second,
            cold_start=_cold_start(tariff, init_bms, gb, usage.vcpu),
        )
    return EventCost(
        billable_exec_ms=exec_ms,
        billable_init_ms=init_bms,
        gb_seconds=gb_seconds,
        vcpu_seconds=vcpu_seconds,
        parts=exact.rounded(EVENT_PLACES),
    )


def estimate(
    tariff: Tariff,
    *,
    calls: int,
    duration_ms: int,
    memory_mb: int,
    vcpu: Decimal,
    cold_calls: int = 0,
    init_ms: int = 0,
) -> Estimate:
    """Калькулятор (эндпоинт 12): стоимость calls одинаковых вызовов, из них cold_calls холодных.

    Считает той же функцией rate, что и биллинг: тёплый и холодный вызов тарифицируются
    как события, затем их стоимость умножается на число вызовов. Получается ровно то,
    что биллинг насчитал бы за такие события. Части округляются до 4 знаков, итог равен
    сумме округлённых частей.
    """
    if not 0 <= cold_calls <= calls:
        raise ValueError("Нужно 0 ≤ cold_calls ≤ calls")
    warm = rate(tariff, Usage(duration_ms=duration_ms, memory_mb=memory_mb, vcpu=vcpu))
    cold = rate(
        tariff,
        Usage(duration_ms=duration_ms, init_ms=init_ms, memory_mb=memory_mb, vcpu=vcpu),
    )
    exact = warm.parts.times(calls - cold_calls) + cold.parts.times(cold_calls)
    return Estimate(breakdown=exact.rounded(AMOUNT_PLACES), cost_per_call=warm.total)


# Тексты формул для аудита строки счёта (эндпоинт 14). Лежат рядом с формулой, чтобы
# меняться вместе с ней. Считается по каждому событию, затем суммируется.
_EXEC = "max(min_duration_ms, round_up(duration_ms, rounding_ms))"
_INIT = "round_up(init_ms, rounding_ms)"
FORMULA_TEXT: dict[str, str] = {
    "calls": "count(events) * price_per_call",
    "duration": f"sum({_EXEC}) * price_per_ms",
    "memory": f"sum({_EXEC} / 1000 * memory_mb / 1024) * price_per_gb_second",
    "cpu": f"sum({_EXEC} / 1000 * vcpu) * price_per_vcpu_second",
}
COLD_START_FORMULA_TEXT: dict[ColdStartPolicy, str] = {
    ColdStartPolicy.FREE: "0",
    ColdStartPolicy.AS_DURATION: (
        f"sum({_INIT} * price_per_ms + {_INIT} / 1000 * "
        "(memory_mb / 1024 * price_per_gb_second + vcpu * price_per_vcpu_second))"
    ),
    ColdStartPolicy.SEPARATE_RATE: f"sum({_INIT}) / 1000 * cold_start_rate_per_second",
}


def formula_text(line_type: str, policy: ColdStartPolicy) -> str:
    return COLD_START_FORMULA_TEXT[policy] if line_type == "cold_start" else FORMULA_TEXT[line_type]
