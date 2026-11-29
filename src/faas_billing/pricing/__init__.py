"""Формула тарификации: чистые функции без ввода-вывода.

Единственное место, где считается стоимость. Его используют воркер, калькулятор
(POST /v1/plans/calculate) и аудит строки счёта. Не импортирует FastAPI, SQLAlchemy, NATS.

    tariff = Tariff(price_per_call=Decimal("0.0000002"), ..., cold_start_policy=...)
    usage = Usage(duration_ms=455, init_ms=320, memory_mb=512, vcpu=Decimal("0.5"))
    rate(tariff, usage).total  # Decimal с 10 знаками после точки
"""

from faas_billing.pricing.formula import (
    billable_exec_ms,
    billable_init_ms,
    estimate,
    formula_text,
    rate,
    round_up,
)
from faas_billing.pricing.model import (
    ColdStartPolicy,
    CostBreakdown,
    Estimate,
    EventCost,
    Tariff,
    Usage,
)
from faas_billing.pricing.rounding import AMOUNT_PLACES, EVENT_PLACES, QUANTITY_PLACES, quantize

__all__ = [
    "AMOUNT_PLACES",
    "EVENT_PLACES",
    "QUANTITY_PLACES",
    "ColdStartPolicy",
    "CostBreakdown",
    "Estimate",
    "EventCost",
    "Tariff",
    "Usage",
    "billable_exec_ms",
    "billable_init_ms",
    "estimate",
    "formula_text",
    "quantize",
    "rate",
    "round_up",
]
