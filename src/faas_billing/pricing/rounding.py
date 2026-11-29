"""Точность и округление денег (контракт, раздел 1 «Точность денег»).

- ставки и стоимость одного события: 10 знаков после точки;
- суммы в агрегатах (сводка, ряд, топ, калькулятор, счёт): 4 знака;
- ГБ·с, vCPU·с, секунды инициализации: 3 знака.

Везде округление half-up: 0.00005 → 0.0001.
"""

from decimal import (
    ROUND_HALF_UP,
    Context,
    Decimal,
    DivisionByZero,
    Inexact,
    InvalidOperation,
    Overflow,
)

EVENT_PLACES = 10
AMOUNT_PLACES = 4
QUANTITY_PLACES = 3

# Контекст для самого расчёта. Точности в 60 значащих цифр с запасом хватает на любые
# значения в пределах контракта, поэтому до финального округления ничего не теряется.
# Ловушка Inexact превращает любую потерю точности в исключение: если когда-нибудь
# цифр не хватит, расчёт упадёт, а не округлит молча.
EXACT = Context(
    prec=60,
    rounding=ROUND_HALF_UP,
    traps=[Inexact, InvalidOperation, DivisionByZero, Overflow],
)

# Контекст для округления: потеря цифр здесь и есть цель, поэтому Inexact не ловится.
_ROUNDING = Context(
    prec=60,
    rounding=ROUND_HALF_UP,
    traps=[InvalidOperation, DivisionByZero, Overflow],
)


def quantize(value: Decimal, places: int) -> Decimal:
    """Округляет half-up до places знаков: quantize(Decimal("0.00005"), 4) == Decimal("0.0001").

    У результата ровно places знаков после точки, format(result, "f") их сохраняет:
    quantize(Decimal(0), 4) печатается как "0.0000".
    """
    step = Decimal(f"1E-{places}")
    return value.quantize(step, rounding=ROUND_HALF_UP, context=_ROUNDING)
