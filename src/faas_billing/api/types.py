"""Типы полей для Pydantic-схем: как значения превращаются в JSON.

- Money: Decimal → строка через format(d, "f"), без float и без экспоненты
  (str(Decimal("0.0000002")) дал бы "2E-7"). Число знаков задаёт сам Decimal.
- Number: Decimal → JSON-число. Только для того, что не деньги: vcpu, проценты, средние.
- Timestamp: datetime → "2026-10-28T13:30:01.114Z".
"""

from datetime import datetime
from decimal import Decimal
from typing import Annotated

from pydantic import PlainSerializer

from faas_billing.domain.timeutil import isoformat_ms


def _money(value: Decimal) -> str:
    return format(value, "f")


def _number(value: Decimal) -> float:
    # Правило «никакого float» относится к деньгам. Здесь значения с 1–3 знаками.
    return float(value)


Money = Annotated[Decimal, PlainSerializer(_money, return_type=str)]
Number = Annotated[Decimal, PlainSerializer(_number, return_type=float, when_used="json")]
Timestamp = Annotated[datetime, PlainSerializer(isoformat_ms, return_type=str)]
