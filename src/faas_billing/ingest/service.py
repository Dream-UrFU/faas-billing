"""Приём пачки событий (эндпоинт 0).

Слой api уже проверил поля каждого события и передаёт сюда либо EventData, либо Rejection.
Здесь проверяется окно времени и собирается одно сообщение на весь запрос: все события,
и принятые, и отклонённые. Публикация атомарна: либо сообщение в очереди целиком и ответ
202, либо UnavailableError и ответ 503, после которого клиент повторяет запрос.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Protocol
from uuid import UUID

from faas_billing.domain.models import (
    REASON_TEXTS,
    AcceptedItem,
    EventData,
    FunctionAuth,
    IngestItem,
    IngestMessage,
    ReasonCode,
    RejectedItem,
    Rejection,
)

MAX_AGE = timedelta(days=30)
MAX_AHEAD = timedelta(minutes=5)


class Publisher(Protocol):
    async def publish(self, message: IngestMessage) -> None:
        """Кладёт сообщение в очередь и ждёт подтверждения. Сбой: UnavailableError."""
        ...


@dataclass(frozen=True, slots=True)
class ItemResult:
    invocation_id: str | None
    accepted: bool
    reason_code: ReasonCode | None
    reason: str | None


def check_time_window(event: EventData, received_at: datetime) -> Rejection | None:
    """start_ts не старше 30 дней и не позже «сейчас + 5 минут» на момент приёма."""
    code: ReasonCode | None = None
    if event.start_ts < received_at - MAX_AGE:
        code = ReasonCode.TOO_OLD
    elif event.start_ts > received_at + MAX_AHEAD:
        code = ReasonCode.IN_FUTURE
    if code is None:
        return None
    return Rejection(
        reason_code=code,
        reason=REASON_TEXTS[code],
        invocation_id=event.invocation_id,
        start_ts=event.start_ts,
    )


async def accept_events(
    *,
    function: FunctionAuth,
    events: Sequence[EventData | Rejection],
    received_at: datetime,
    request_id: UUID,
    publisher: Publisher,
) -> list[ItemResult]:
    """Проверяет окно времени, публикует одно сообщение и возвращает результат по событиям."""
    items: list[IngestItem] = []
    for index, event in enumerate(events):
        rejection = event if isinstance(event, Rejection) else check_time_window(event, received_at)
        if rejection is not None:
            items.append(RejectedItem(index, rejection))
        else:
            assert isinstance(event, EventData)
            items.append(AcceptedItem(index, event))

    await publisher.publish(
        IngestMessage(
            request_id=request_id,
            received_at=received_at,
            function_id=function.id,
            plan_id=function.plan_id,
            items=tuple(items),
        )
    )
    return [_result(item) for item in items]


def _result(item: IngestItem) -> ItemResult:
    if isinstance(item, AcceptedItem):
        return ItemResult(item.event.invocation_id, True, None, None)
    rejection = item.rejection
    return ItemResult(rejection.invocation_id, False, rejection.reason_code, rejection.reason)
