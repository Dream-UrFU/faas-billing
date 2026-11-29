"""Сверка: сумма по сырым событиям должна совпадать с часовым агрегатом.

Для каждого ключа агрегата (функция, версия тарифа, час) сравниваются число вызовов,
холодных вызовов и все пять частей стоимости, посчитанные двумя путями:
по таблицам usage_events + rated_usage и по usage_hourly. Расхождение означает ошибку
в воркере: агрегат обновляется в той же транзакции, что и вставка событий.
"""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from uuid import UUID


@dataclass(frozen=True, slots=True, kw_only=True)
class Mismatch:
    function_id: UUID
    tariff_version_id: UUID
    bucket: datetime
    events_calls: int | None
    hourly_calls: int | None
    events_cost: Decimal | None
    hourly_cost: Decimal | None
