"""Поток событий для генератора нагрузки. Чистая функция: с тем же seed и тем же now
получается тот же поток.

Каждое событие потока — одно из четырёх:
- new: новое событие, будет учтено;
- duplicate: повтор уже отправленного события с теми же данными;
- conflict: тот же invocation_id, но другая длительность (учтено останется первое);
- invalid: отрицательная длительность, Ingest отклонит его сразу.

Эталонная стоимость считается тем же модулем pricing, что и биллинг: по новым событиям,
по месяцам их start_ts, с округлением частей до 4 знаков, как в счёте.
"""

import random
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Literal

from faas_billing.domain.timeutil import isoformat_ms, to_utc_ms
from faas_billing.pricing import AMOUNT_PLACES, CostBreakdown, Tariff, Usage, rate

Kind = Literal["new", "duplicate", "conflict", "invalid"]

MEMORY_MB = (128, 256, 512, 1024, 2048)
VCPU = ("0.25", "0.5", "1", "2")
ERROR_SHARE = 0.05
LATE_WINDOW = timedelta(days=29)  # опоздание в пределах окна приёма (30 дней)
RECENT_WINDOW = timedelta(seconds=60)


@dataclass(frozen=True, slots=True, kw_only=True)
class LoadConfig:
    events: int
    functions: int = 3
    cold_ratio: float = 0.1
    dup_ratio: float = 0.1
    conflict_ratio: float = 0.02
    late_ratio: float = 0.05
    invalid_ratio: float = 0.02
    seed: int = 42

    def __post_init__(self) -> None:
        shares = (self.cold_ratio, self.dup_ratio, self.conflict_ratio, self.late_ratio,
                  self.invalid_ratio)  # fmt: skip
        if self.events < 1 or self.functions < 1:
            raise ValueError("events и functions должны быть не меньше 1")
        if any(not 0 <= share <= 1 for share in shares):
            raise ValueError("доли должны быть от 0 до 1")
        if self.dup_ratio + self.conflict_ratio + self.invalid_ratio > 1:
            raise ValueError("dup + conflict + invalid не могут быть больше 1")


@dataclass(frozen=True, slots=True, kw_only=True)
class PlannedEvent:
    function_index: int
    kind: Kind
    body: dict[str, Any]  # событие в том виде, в каком уходит в POST /v1/events


@dataclass(slots=True)
class Expected:
    """Что должно получиться после обработки всего потока."""

    accepted: int = 0
    duplicates: int = 0
    rejected: int = 0
    # Месяц YYYY-MM → точная стоимость новых событий по частям.
    cost_by_month: dict[str, CostBreakdown] = field(default_factory=dict)

    def invoice_totals(self) -> dict[str, Decimal]:
        """Итог по месяцу, как в счёте: каждая часть округлена до 4 знаков."""
        return {
            month: cost.rounded(AMOUNT_PLACES).total
            for month, cost in sorted(self.cost_by_month.items())
        }


def _new_event(rng: random.Random, number: int, seed: int, now: datetime, late: bool,
               cold: bool) -> dict[str, Any]:  # fmt: skip
    window = LATE_WINDOW if late else RECENT_WINDOW
    start_ts = to_utc_ms(
        now - timedelta(milliseconds=rng.randrange(int(window.total_seconds() * 1000)))
    )
    body: dict[str, Any] = {
        "invocation_id": f"lg{seed}-{number:06d}",
        "start_ts": isoformat_ms(start_ts),
        "duration_ms": rng.randint(0, 3000),
        "init_ms": rng.randint(50, 1500) if cold else 0,
        "memory_mb": rng.choice(MEMORY_MB),
        "vcpu": Decimal(rng.choice(VCPU)),
        "status": "error" if rng.random() < ERROR_SHARE else "ok",
    }
    return body


def generate(config: LoadConfig, now: datetime) -> list[PlannedEvent]:
    """Поток из config.events событий. Повторы и конфликты ссылаются на уже отправленные."""
    rng = random.Random(config.seed)
    planned: list[PlannedEvent] = []
    sent: list[PlannedEvent] = []  # новые события, на которые могут ссылаться повторы
    for number in range(config.events):
        roll = rng.random()
        if sent and roll < config.dup_ratio:
            original = rng.choice(sent)
            planned.append(PlannedEvent(function_index=original.function_index, kind="duplicate",
                                        body=dict(original.body)))  # fmt: skip
        elif sent and roll < config.dup_ratio + config.conflict_ratio:
            original = rng.choice(sent)
            body = dict(original.body) | {"duration_ms": original.body["duration_ms"] + 1}
            planned.append(PlannedEvent(function_index=original.function_index, kind="conflict",
                                        body=body))  # fmt: skip
        elif roll < config.dup_ratio + config.conflict_ratio + config.invalid_ratio:
            body = _new_event(rng, number, config.seed, now, False, False) | {"duration_ms": -1}
            planned.append(PlannedEvent(function_index=rng.randrange(config.functions),
                                        kind="invalid", body=body))  # fmt: skip
        else:
            late = rng.random() < config.late_ratio
            cold = rng.random() < config.cold_ratio
            event = PlannedEvent(
                function_index=rng.randrange(config.functions),
                kind="new",
                body=_new_event(rng, number, config.seed, now, late, cold),
            )
            planned.append(event)
            sent.append(event)
    return planned


def expected_outcome(planned: list[PlannedEvent], tariff: Tariff) -> Expected:
    """Эталон: сколько событий будет учтено и сколько они стоят по месяцам."""
    expected = Expected()
    costs: dict[str, CostBreakdown] = defaultdict(CostBreakdown.zero)
    for item in planned:
        if item.kind == "new":
            expected.accepted += 1
            body = item.body
            usage = Usage(
                duration_ms=body["duration_ms"],
                init_ms=body["init_ms"],
                memory_mb=body["memory_mb"],
                vcpu=Decimal(body["vcpu"]),
            )
            month = body["start_ts"][:7]
            costs[month] = costs[month] + rate(tariff, usage).parts
        elif item.kind in ("duplicate", "conflict"):
            expected.duplicates += 1
        else:
            expected.rejected += 1
    expected.cost_by_month = dict(costs)
    return expected
