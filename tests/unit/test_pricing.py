"""Тесты формулы тарификации (контракт, раздел 4).

Ожидаемые значения посчитаны вручную. Строки сравниваются через format(x, "f"), как
суммы попадут в JSON: так проверяется и значение, и число знаков после точки.
"""

import math
from dataclasses import replace
from decimal import Decimal, Inexact
from fractions import Fraction
from typing import cast

import pytest

from faas_billing.pricing import (
    ColdStartPolicy,
    CostBreakdown,
    Tariff,
    Usage,
    billable_exec_ms,
    billable_init_ms,
    estimate,
    quantize,
    rate,
    round_up,
)

# Версия 3 плана Standard из контракта (раздел 4).
STANDARD_V3 = Tariff(
    price_per_call=Decimal("0.0000002"),
    price_per_ms=Decimal("0.000000001"),
    price_per_gb_second=Decimal("0.0000166"),
    price_per_vcpu_second=Decimal("0.000018"),
    rounding_ms=1,
    min_duration_ms=1,
    cold_start_policy=ColdStartPolicy.AS_DURATION,
)

# Событие из примера эндпоинта 6: 455 мс, init 320 мс, 512 МБ, 0,5 vCPU.
CONTRACT_EVENT = Usage(duration_ms=455, init_ms=320, memory_mb=512, vcpu=Decimal("0.5"))


def money(value: Decimal) -> str:
    return format(value, "f")


def parts(breakdown: CostBreakdown) -> dict[str, str]:
    return {
        "calls": money(breakdown.calls),
        "duration": money(breakdown.duration),
        "memory": money(breakdown.memory),
        "cpu": money(breakdown.cpu),
        "cold_start": money(breakdown.cold_start),
    }


# --- Контрольные значения из контракта ----------------------------------------------


def test_contract_event_costs_0_0000143825() -> None:
    cost = rate(STANDARD_V3, CONTRACT_EVENT)

    assert money(cost.total) == "0.0000143825"
    assert parts(cost.parts) == {
        "calls": "0.0000002000",  # price_per_call
        "duration": "0.0000004550",  # 455 · 0.000000001
        "memory": "0.0000037765",  # 0.455 · 0.5 · 0.0000166
        "cpu": "0.0000040950",  # 0.455 · 0.5 · 0.000018
        "cold_start": "0.0000058560",  # 320 · 0.000000001 + 0.32 · (0.5·0.0000166 + 0.5·0.000018)
    }
    assert cost.billable_exec_ms == 455
    assert cost.billable_init_ms == 320
    assert cost.gb_seconds == Decimal("0.2275")
    assert cost.vcpu_seconds == Decimal("0.2275")


def test_contract_calculator_example() -> None:
    result = estimate(
        STANDARD_V3, calls=1_000_000, duration_ms=100, memory_mb=256, vcpu=Decimal("0.25")
    )

    assert money(result.total) == "1.1650"
    assert parts(result.breakdown) == {
        "calls": "0.2000",
        "duration": "0.1000",
        "memory": "0.4150",
        "cpu": "0.4500",
        "cold_start": "0.0000",
    }
    assert money(result.cost_per_call) == "0.0000011650"


# --- Политики cold start ------------------------------------------------------------


@pytest.mark.parametrize(
    ("policy", "rate_per_second", "cold_start", "total"),
    [
        (ColdStartPolicy.FREE, None, "0.0000000000", "0.0000085265"),
        (ColdStartPolicy.AS_DURATION, None, "0.0000058560", "0.0000143825"),
        # 0.32 с · 0.00005
        (ColdStartPolicy.SEPARATE_RATE, Decimal("0.00005"), "0.0000160000", "0.0000245265"),
    ],
)
def test_cold_start_policies(
    policy: ColdStartPolicy, rate_per_second: Decimal | None, cold_start: str, total: str
) -> None:
    tariff = replace(
        STANDARD_V3, cold_start_policy=policy, cold_start_rate_per_second=rate_per_second
    )

    cost = rate(tariff, CONTRACT_EVENT)

    assert money(cost.parts.cold_start) == cold_start
    assert money(cost.total) == total
    # Остальные части от политики не зависят.
    assert money(cost.parts.memory) == "0.0000037765"


@pytest.mark.parametrize(
    "tariff",
    [
        replace(STANDARD_V3, cold_start_policy=ColdStartPolicy.FREE),
        STANDARD_V3,
        replace(
            STANDARD_V3,
            cold_start_policy=ColdStartPolicy.SEPARATE_RATE,
            cold_start_rate_per_second=Decimal("0.00005"),
        ),
    ],
)
def test_warm_call_has_no_cold_start_cost(tariff: Tariff) -> None:
    warm = replace(CONTRACT_EVENT, init_ms=0)

    cost = rate(tariff, warm)

    assert not warm.is_cold
    assert cost.parts.cold_start == 0
    assert money(cost.total) == "0.0000085265"


def test_is_cold_means_init_ms_above_zero() -> None:
    assert CONTRACT_EVENT.is_cold
    assert not replace(CONTRACT_EVENT, init_ms=0).is_cold


# --- Округление вверх по rounding_ms и min_duration_ms ------------------------------


@pytest.mark.parametrize(
    ("value", "step", "expected"),
    [
        (0, 1, 0),
        (455, 1, 455),
        (455, 100, 500),
        (500, 100, 500),
        (501, 100, 600),
        (1, 100, 100),
        (999, 1000, 1000),
        (1001, 1000, 2000),
    ],
)
def test_round_up(value: int, step: int, expected: int) -> None:
    assert round_up(value, step) == expected


def test_rounding_ms_applies_to_execution_and_init() -> None:
    tariff = replace(STANDARD_V3, rounding_ms=100)

    cost = rate(tariff, CONTRACT_EVENT)

    assert cost.billable_exec_ms == 500
    assert cost.billable_init_ms == 400
    assert parts(cost.parts) == {
        "calls": "0.0000002000",
        "duration": "0.0000005000",  # 500 · 0.000000001
        "memory": "0.0000041500",  # 0.5 · 0.5 · 0.0000166
        "cpu": "0.0000045000",  # 0.5 · 0.5 · 0.000018
        "cold_start": "0.0000073200",  # 400 · 0.000000001 + 0.4 · 0.0000173
    }
    assert money(cost.total) == "0.0000166700"


@pytest.mark.parametrize(
    ("rounding_ms", "min_duration_ms", "duration_ms", "expected"),
    [
        (1, 100, 3, 100),  # короче минимума: тарифицируется минимум
        (1, 100, 150, 150),  # длиннее минимума: минимум не влияет
        (100, 50, 10, 100),  # сначала округление вверх, потом минимум
        (100, 250, 120, 250),  # минимум может быть не кратен шагу
        (1, 0, 0, 0),
    ],
)
def test_min_duration_ms(
    rounding_ms: int, min_duration_ms: int, duration_ms: int, expected: int
) -> None:
    tariff = replace(STANDARD_V3, rounding_ms=rounding_ms, min_duration_ms=min_duration_ms)

    assert billable_exec_ms(tariff, duration_ms) == expected


def test_min_duration_ms_is_charged() -> None:
    tariff = replace(STANDARD_V3, min_duration_ms=100)
    short = Usage(duration_ms=3, memory_mb=512, vcpu=Decimal("0.5"))

    cost = rate(tariff, short)

    assert cost.billable_exec_ms == 100
    assert money(cost.parts.duration) == "0.0000001000"  # 100 · 0.000000001
    assert money(cost.parts.memory) == "0.0000008300"  # 0.1 · 0.5 · 0.0000166


def test_min_duration_ms_does_not_apply_to_init() -> None:
    tariff = replace(STANDARD_V3, min_duration_ms=100)

    assert billable_init_ms(tariff, 3) == 3
    assert billable_init_ms(tariff, 0) == 0


# --- Нулевая длительность -----------------------------------------------------------


def test_zero_duration_with_default_minimum_is_billed_as_one_ms() -> None:
    cost = rate(STANDARD_V3, Usage(duration_ms=0, memory_mb=512, vcpu=Decimal("0.5")))

    assert cost.billable_exec_ms == 1
    assert parts(cost.parts) == {
        "calls": "0.0000002000",
        "duration": "0.0000000010",
        "memory": "0.0000000083",  # 0.001 · 0.5 · 0.0000166
        "cpu": "0.0000000090",  # 0.001 · 0.5 · 0.000018
        "cold_start": "0.0000000000",
    }
    assert money(cost.total) == "0.0000002183"


def test_zero_duration_without_minimum_costs_only_the_call() -> None:
    tariff = replace(STANDARD_V3, min_duration_ms=0)

    cost = rate(tariff, Usage(duration_ms=0, memory_mb=512, vcpu=Decimal("0.5")))

    assert cost.billable_exec_ms == 0
    assert cost.gb_seconds == 0
    assert cost.vcpu_seconds == 0
    assert money(cost.total) == "0.0000002000"


# --- price_per_ms = 0 ---------------------------------------------------------------


def test_zero_price_per_ms() -> None:
    """При price_per_ms = 0 получается исходная модель фронта: вызов и ресурсы."""
    tariff = replace(STANDARD_V3, price_per_ms=Decimal("0"))

    cost = rate(tariff, CONTRACT_EVENT)

    assert parts(cost.parts) == {
        "calls": "0.0000002000",
        "duration": "0.0000000000",
        "memory": "0.0000037765",
        "cpu": "0.0000040950",
        # as_duration без ставки за мс: остаются только ресурсы, 0.32 · 0.0000173
        "cold_start": "0.0000055360",
    }
    assert money(cost.total) == "0.0000136075"


# --- Округление до 10 знаков ---------------------------------------------------------

ONLY_MEMORY = Tariff(
    price_per_call=Decimal("0"),
    price_per_ms=Decimal("0"),
    price_per_gb_second=Decimal("0.0000000001"),
    price_per_vcpu_second=Decimal("0"),
    rounding_ms=1,
    min_duration_ms=0,
    cold_start_policy=ColdStartPolicy.FREE,
)


@pytest.mark.parametrize(
    ("duration_ms", "memory"),
    [
        (400, "0.0000000000"),  # точно 4E-11
        (500, "0.0000000001"),  # точно 5E-11: half-up вверх (банковское округление дало бы 0)
        (1500, "0.0000000002"),  # точно 1.5E-10
    ],
)
def test_event_parts_round_half_up_to_10_places(duration_ms: int, memory: str) -> None:
    cost = rate(ONLY_MEMORY, Usage(duration_ms=duration_ms, memory_mb=1024, vcpu=Decimal("1")))

    assert money(cost.parts.memory) == memory


@pytest.mark.parametrize(
    ("value", "places", "expected"),
    [
        ("0.00005", 4, "0.0001"),
        ("0.0000499999", 4, "0.0000"),
        ("0", 4, "0.0000"),
        ("2.5", 0, "3"),
        ("48060.2", 3, "48060.200"),
    ],
)
def test_quantize_half_up(value: str, places: int, expected: str) -> None:
    assert money(quantize(Decimal(value), places)) == expected


# --- Калькулятор ---------------------------------------------------------------------


def test_calculator_with_cold_calls_sums_rounded_parts() -> None:
    result = estimate(
        STANDARD_V3,
        calls=1000,
        cold_calls=100,
        duration_ms=455,
        init_ms=320,
        memory_mb=512,
        vcpu=Decimal("0.5"),
    )

    assert parts(result.breakdown) == {
        "calls": "0.0002",  # 1000 · 0.0000002
        "duration": "0.0005",  # 1000 · 0.000000455 = 0.000455
        "memory": "0.0038",  # 1000 · 0.0000037765 = 0.0037765
        "cpu": "0.0041",  # 1000 · 0.000004095 = 0.004095
        "cold_start": "0.0006",  # 100 · 0.000005856 = 0.0005856
    }
    # Итог — сумма округлённых частей. Точная сумма 0.0091121 округлилась бы до 0.0091.
    assert money(result.total) == "0.0092"
    assert money(result.cost_per_call) == "0.0000085265"


def test_calculator_is_billing_of_identical_events() -> None:
    """Калькулятор совпадает с суммой стоимостей стольких же событий."""
    warm = Usage(duration_ms=455, memory_mb=512, vcpu=Decimal("0.5"))
    events = [CONTRACT_EVENT] * 3 + [warm] * 7
    billed = sum((rate(STANDARD_V3, event).parts for event in events), CostBreakdown.zero())

    result = estimate(
        STANDARD_V3,
        calls=10,
        cold_calls=3,
        duration_ms=455,
        init_ms=320,
        memory_mb=512,
        vcpu=Decimal("0.5"),
    )

    assert result.breakdown == billed.rounded(4)


def test_calculator_with_a_trillion_calls_loses_no_precision() -> None:
    result = estimate(
        STANDARD_V3, calls=10**12, duration_ms=100, memory_mb=256, vcpu=Decimal("0.25")
    )

    assert parts(result.breakdown) == {
        "calls": "200000.0000",
        "duration": "100000.0000",
        "memory": "415000.0000",
        "cpu": "450000.0000",
        "cold_start": "0.0000",
    }
    assert money(result.total) == "1165000.0000"


@pytest.mark.parametrize(("calls", "cold_calls"), [(10, 11), (10, -1), (-1, 0)])
def test_calculator_rejects_impossible_cold_calls(calls: int, cold_calls: int) -> None:
    with pytest.raises(ValueError, match="cold_calls"):
        estimate(
            STANDARD_V3,
            calls=calls,
            cold_calls=cold_calls,
            duration_ms=100,
            memory_mb=256,
            vcpu=Decimal("0.25"),
        )


# --- Разбивка ------------------------------------------------------------------------


def test_breakdown_total_is_sum_of_rounded_parts() -> None:
    half = Decimal("0.00006")
    breakdown = CostBreakdown(
        calls=half, duration=half, memory=Decimal(0), cpu=Decimal(0), cold_start=Decimal(0)
    )

    assert money(breakdown.rounded(4).total) == "0.0002"  # 0.0001 + 0.0001
    assert money(quantize(breakdown.total, 4)) == "0.0001"  # для сравнения: округлённая сумма


def test_breakdown_add_and_times() -> None:
    one = rate(STANDARD_V3, CONTRACT_EVENT).parts

    assert one + one == one.times(2)
    assert money((one + one).total) == "0.0000287650"
    assert CostBreakdown.zero() + one == one
    assert one.times(0) == CostBreakdown.zero()


# --- Точность на краях диапазонов ----------------------------------------------------


def reference_parts(tariff: Tariff, usage: Usage) -> dict[str, Fraction]:
    """Формула раздела 4, посчитанная независимо: в рациональных числах, без Decimal."""
    step = tariff.rounding_ms
    exec_ms = max(tariff.min_duration_ms, math.ceil(Fraction(usage.duration_ms, step)) * step)
    init_bms = math.ceil(Fraction(usage.init_ms, step)) * step
    gb = Fraction(usage.memory_mb, 1024)
    vcpu = Fraction(usage.vcpu)
    per_ms = Fraction(tariff.price_per_ms)
    per_gb = Fraction(tariff.price_per_gb_second)
    per_vcpu = Fraction(tariff.price_per_vcpu_second)
    match tariff.cold_start_policy:
        case ColdStartPolicy.FREE:
            cold = Fraction(0)
        case ColdStartPolicy.AS_DURATION:
            cold = init_bms * per_ms + Fraction(init_bms, 1000) * (gb * per_gb + vcpu * per_vcpu)
        case ColdStartPolicy.SEPARATE_RATE:
            cold = Fraction(init_bms, 1000) * Fraction(
                cast(Decimal, tariff.cold_start_rate_per_second)
            )
    return {
        "calls": Fraction(tariff.price_per_call),
        "duration": exec_ms * per_ms,
        "memory": Fraction(exec_ms, 1000) * gb * per_gb,
        "cpu": Fraction(exec_ms, 1000) * vcpu * per_vcpu,
        "cold_start": cold,
    }


def half_up(value: Fraction, places: int) -> str:
    scaled = math.floor(value * 10**places + Fraction(1, 2))
    return money(Decimal(f"{scaled}E-{places}"))


MAX_PRICE = Decimal("9999999999.9999999999")
EXTREME = Tariff(
    price_per_call=MAX_PRICE,
    price_per_ms=MAX_PRICE,
    price_per_gb_second=MAX_PRICE,
    price_per_vcpu_second=MAX_PRICE,
    rounding_ms=7,
    min_duration_ms=60_000,
    cold_start_policy=ColdStartPolicy.AS_DURATION,
)


@pytest.mark.parametrize(
    ("tariff", "usage"),
    [
        (STANDARD_V3, CONTRACT_EVENT),
        (
            replace(STANDARD_V3, rounding_ms=7),
            Usage(duration_ms=1, memory_mb=1, vcpu=Decimal("0.001"), init_ms=1),
        ),
        (
            EXTREME,
            Usage(
                duration_ms=900_000,
                init_ms=60_000,
                memory_mb=2_147_483_647,
                vcpu=Decimal("999999.999"),
            ),
        ),
        (
            replace(
                EXTREME,
                cold_start_policy=ColdStartPolicy.SEPARATE_RATE,
                cold_start_rate_per_second=MAX_PRICE,
            ),
            Usage(
                duration_ms=899_999, init_ms=59_999, memory_mb=2_147_483_647, vcpu=Decimal("0.333")
            ),
        ),
    ],
)
def test_matches_independent_rational_calculation(tariff: Tariff, usage: Usage) -> None:
    cost = rate(tariff, usage)

    expected = {name: half_up(value, 10) for name, value in reference_parts(tariff, usage).items()}
    assert parts(cost.parts) == expected


def test_precision_loss_raises_instead_of_rounding_silently() -> None:
    # 70 значащих цифр в ставке: точно перемножить в 60 цифрах нельзя.
    tariff = replace(STANDARD_V3, price_per_gb_second=Decimal("0." + "7" * 70))

    with pytest.raises(Inexact):
        rate(tariff, CONTRACT_EVENT)


# --- Проверка входных данных ---------------------------------------------------------


def test_float_price_is_rejected() -> None:
    # cast только обманывает проверку типов: в рантайме сюда приходит настоящий float.
    with pytest.raises(TypeError, match="price_per_call должен быть Decimal"):
        replace(STANDARD_V3, price_per_call=cast(Decimal, 0.0000002))


def test_float_vcpu_is_rejected() -> None:
    with pytest.raises(TypeError, match="vcpu должен быть Decimal"):
        Usage(duration_ms=1, memory_mb=128, vcpu=cast(Decimal, 0.5))


def test_bool_is_not_accepted_as_milliseconds() -> None:
    with pytest.raises(TypeError, match="duration_ms должен быть int"):
        Usage(duration_ms=True, memory_mb=128, vcpu=Decimal("1"))


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"price_per_ms": Decimal("-0.1")}, "price_per_ms должен быть не меньше 0"),
        ({"price_per_call": Decimal("NaN")}, "price_per_call должен быть конечным"),
        ({"rounding_ms": 0}, "rounding_ms должен быть не меньше 1"),
        ({"min_duration_ms": -1}, "min_duration_ms должен быть не меньше 0"),
        (
            {"cold_start_policy": ColdStartPolicy.SEPARATE_RATE},
            "cold_start_rate_per_second обязателен",
        ),
        ({"cold_start_rate_per_second": Decimal("0.1")}, "только при separate_rate"),
    ],
)
def test_invalid_tariff(changes: dict[str, object], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        replace(STANDARD_V3, **changes)  # type: ignore[arg-type]  # заведомо неверные значения


def test_policy_must_be_enum() -> None:
    with pytest.raises(TypeError, match="cold_start_policy"):
        replace(STANDARD_V3, cold_start_policy=cast(ColdStartPolicy, "free"))


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"duration_ms": -1}, "duration_ms должен быть не меньше 0"),
        ({"init_ms": -1}, "init_ms должен быть не меньше 0"),
        ({"memory_mb": 0}, "memory_mb должен быть не меньше 1"),
        ({"vcpu": Decimal("0")}, "vcpu должен быть больше 0"),
    ],
)
def test_invalid_usage(changes: dict[str, object], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        replace(CONTRACT_EVENT, **changes)  # type: ignore[arg-type]  # заведомо неверные значения
