"""Обработка пачки сообщений воркером. Вызывается внутри одной транзакции БД.

1. События, отклонённые ещё в Ingest, сразу становятся строками журнала rejected.
2. Для остальных ищется версия тарифа на start_ts. Нет версии: rejected, no_plan_version.
3. Первое вхождение каждого ключа (function_id, invocation_id) идёт во вставку, повторные
   вхождения внутри пачки откладываются до сравнения (шаг 6).
4. INSERT ... ON CONFLICT DO NOTHING RETURNING: база сама говорит, какие события новые.
5. Новые события тарифицируются функцией pricing.rate, стоимость записывается, часовой
   агрегат увеличивается, в журнал пишется accepted.
6. Невставленные и повторные события сравниваются с сохранённой строкой: те же данные —
   duplicate, другие — duplicate с причиной conflict. В силе остаётся первое событие.
7. Строки журнала записываются с ON CONFLICT DO NOTHING по (request_id, item_index).

Ack в NATS делает вызывающий код и только после COMMIT. Если COMMIT не случился, всё
откатывается и сообщения придут снова. Если COMMIT был, а ack нет, повторная доставка
ничего не изменит: события упрутся в первичный ключ, строки журнала — в уникальный индекс.
"""

from collections.abc import Collection, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal, localcontext
from typing import Protocol
from uuid import UUID

from faas_billing.domain.models import (
    REASON_TEXTS,
    AcceptedItem,
    EventData,
    EventKey,
    IngestMessage,
    JournalEntry,
    JournalStatus,
    ReasonCode,
    RejectedItem,
    TariffVersion,
)
from faas_billing.domain.timeutil import floor_hour
from faas_billing.pricing import CostBreakdown, EventCost, rate
from faas_billing.pricing.rounding import EXACT


@dataclass(frozen=True, slots=True, kw_only=True)
class NewEvent:
    function_id: UUID
    event: EventData
    received_at: datetime

    @property
    def key(self) -> EventKey:
        return (self.function_id, self.event.invocation_id)


@dataclass(frozen=True, slots=True, kw_only=True)
class RatedEvent:
    function_id: UUID
    event: EventData
    tariff_version_id: UUID
    cost: EventCost


@dataclass(slots=True, kw_only=True)
class HourlyDelta:
    """Прибавка к одной строке часового агрегата."""

    function_id: UUID
    tariff_version_id: UUID
    bucket: datetime
    calls: int = 0
    cold_calls: int = 0
    error_calls: int = 0
    duration_ms_sum: int = 0
    billable_exec_ms_sum: int = 0
    billable_init_ms_sum: int = 0
    gb_seconds: Decimal = field(default_factory=Decimal)
    vcpu_seconds: Decimal = field(default_factory=Decimal)
    cost: CostBreakdown = field(default_factory=CostBreakdown.zero)

    def add(self, rated: RatedEvent) -> None:
        event, cost = rated.event, rated.cost
        self.calls += 1
        self.cold_calls += int(event.is_cold)
        self.error_calls += int(event.status == "error")
        self.duration_ms_sum += event.duration_ms
        self.billable_exec_ms_sum += cost.billable_exec_ms
        self.billable_init_ms_sum += cost.billable_init_ms
        with localcontext(EXACT):
            self.gb_seconds += cost.gb_seconds
            self.vcpu_seconds += cost.vcpu_seconds
        self.cost = self.cost + cost.parts


class TariffLookup(Protocol):
    async def version_at(self, plan_id: UUID, start_ts: datetime) -> TariffVersion | None: ...


class RatingStore(Protocol):
    """Запросы воркера. Все вызовы идут внутри одной транзакции."""

    async def insert_events(self, events: Sequence[NewEvent]) -> set[EventKey]:
        """INSERT ... ON CONFLICT DO NOTHING RETURNING: ключи реально вставленных событий."""
        ...

    async def load_events(self, keys: Collection[EventKey]) -> dict[EventKey, EventData]: ...

    async def insert_costs(self, rated: Sequence[RatedEvent]) -> None: ...

    async def add_hourly(self, deltas: Sequence[HourlyDelta]) -> None: ...

    async def insert_journal(self, entries: Sequence[JournalEntry]) -> None: ...


@dataclass(slots=True)
class BatchOutcome:
    accepted: int = 0
    duplicates: int = 0
    conflicts: int = 0
    rejected: int = 0


@dataclass(frozen=True, slots=True)
class _Candidate:
    order: int  # место события в пачке: порядок сообщений, внутри сообщения — item_index
    message: IngestMessage
    item: AcceptedItem
    version: TariffVersion

    @property
    def key(self) -> EventKey:
        return (self.message.function_id, self.item.event.invocation_id)


def _entry(
    message: IngestMessage,
    index: int,
    status: JournalStatus,
    code: ReasonCode | None,
    reason: str | None,
    invocation_id: str | None,
    start_ts: datetime | None,
) -> JournalEntry:
    return JournalEntry(
        request_id=message.request_id,
        item_index=index,
        received_at=message.received_at,
        function_id=message.function_id,
        invocation_id=invocation_id,
        start_ts=start_ts,
        status=status,
        reason_code=code,
        reason=reason,
    )


def hourly_deltas(rated: Sequence[RatedEvent]) -> list[HourlyDelta]:
    """Складывает события по ключу агрегата. Ключи отсортированы: так два воркера
    обновляют строки в одном порядке и не ловят взаимную блокировку."""
    deltas: dict[tuple[UUID, UUID, datetime], HourlyDelta] = {}
    for item in rated:
        bucket = floor_hour(item.event.start_ts)
        key = (item.function_id, item.tariff_version_id, bucket)
        if key not in deltas:
            deltas[key] = HourlyDelta(
                function_id=item.function_id,
                tariff_version_id=item.tariff_version_id,
                bucket=bucket,
            )
        deltas[key].add(item)
    return [deltas[key] for key in sorted(deltas, key=lambda k: (str(k[0]), str(k[1]), k[2]))]


async def process_batch(
    messages: Sequence[IngestMessage], tariffs: TariffLookup, store: RatingStore
) -> BatchOutcome:
    outcome = BatchOutcome()
    journal: list[tuple[int, JournalEntry]] = []
    candidates: list[_Candidate] = []
    order = 0

    # Шаги 1–2: отклонённые в Ingest и события без версии тарифа.
    for message in messages:
        for item in message.items:
            order += 1
            if isinstance(item, RejectedItem):
                r = item.rejection
                entry = _entry(
                    message,
                    item.index,
                    JournalStatus.REJECTED,
                    r.reason_code,
                    r.reason,
                    r.invocation_id,
                    r.start_ts,
                )
                journal.append((order, entry))
                outcome.rejected += 1
                continue
            event = item.event
            version = await tariffs.version_at(message.plan_id, event.start_ts)
            if version is None:
                code = ReasonCode.NO_PLAN_VERSION
                entry = _entry(
                    message,
                    item.index,
                    JournalStatus.REJECTED,
                    code,
                    REASON_TEXTS[code],
                    event.invocation_id,
                    event.start_ts,
                )
                journal.append((order, entry))
                outcome.rejected += 1
                continue
            candidates.append(_Candidate(order, message, item, version))

    # Шаг 3: первое вхождение ключа идёт во вставку, повторные — на сравнение.
    first: dict[EventKey, _Candidate] = {}
    repeats: list[_Candidate] = []
    for candidate in candidates:
        if candidate.key in first:
            repeats.append(candidate)
        else:
            first[candidate.key] = candidate

    # Шаг 4: вставка. База возвращает ключи событий, которых раньше не было.
    inserted = await store.insert_events(
        [
            NewEvent(
                function_id=c.message.function_id,
                event=c.item.event,
                received_at=c.message.received_at,
            )
            for c in first.values()
        ]
    )

    # Шаг 5: расчёт новых событий, запись стоимости и агрегата.
    rated: list[RatedEvent] = []
    for candidate in first.values():
        if candidate.key not in inserted:
            continue
        event = candidate.item.event
        rated.append(
            RatedEvent(
                function_id=candidate.message.function_id,
                event=event,
                tariff_version_id=candidate.version.id,
                cost=rate(candidate.version.tariff, event.usage),
            )
        )
        entry = _entry(
            candidate.message,
            candidate.item.index,
            JournalStatus.ACCEPTED,
            None,
            None,
            event.invocation_id,
            event.start_ts,
        )
        journal.append((candidate.order, entry))
        outcome.accepted += 1
    await store.insert_costs(rated)
    await store.add_hourly(hourly_deltas(rated))

    # Шаг 6: дубли и конфликты сравниваются с тем, что лежит в базе.
    others = [c for c in first.values() if c.key not in inserted] + repeats
    stored = await store.load_events({c.key for c in others})
    for candidate in others:
        event = candidate.item.event
        same = stored[candidate.key] == event
        code = ReasonCode.DUPLICATE if same else ReasonCode.CONFLICT
        entry = _entry(
            candidate.message,
            candidate.item.index,
            JournalStatus.DUPLICATE,
            code,
            REASON_TEXTS[code],
            event.invocation_id,
            event.start_ts,
        )
        journal.append((candidate.order, entry))
        if same:
            outcome.duplicates += 1
        else:
            outcome.conflicts += 1

    # Шаг 7: журнал в порядке прихода событий.
    await store.insert_journal([entry for _, entry in sorted(journal, key=lambda pair: pair[0])])
    return outcome
