import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from faas_billing.domain.models import (
    AcceptedItem,
    EventData,
    FunctionAuth,
    IngestMessage,
    ReasonCode,
    RejectedItem,
    Rejection,
)
from faas_billing.ingest.service import accept_events, check_time_window

NOW = datetime(2026, 10, 28, 13, 30, 2, 310000, tzinfo=UTC)
FUNCTION = FunctionAuth(id=uuid.uuid4(), plan_id=uuid.uuid4())


def event(start_ts: datetime, invocation_id: str = "b02c7e10") -> EventData:
    return EventData(
        invocation_id=invocation_id,
        start_ts=start_ts,
        duration_ms=455,
        init_ms=320,
        memory_mb=512,
        vcpu=Decimal("0.500"),
        status="ok",
    )


class FakePublisher:
    def __init__(self) -> None:
        self.messages: list[IngestMessage] = []

    async def publish(self, message: IngestMessage) -> None:
        self.messages.append(message)


@pytest.mark.parametrize(
    ("start_ts", "expected"),
    [
        (NOW, None),
        (NOW - timedelta(days=30), None),  # ровно 30 дней — ещё можно
        (NOW - timedelta(days=30, milliseconds=1), ReasonCode.TOO_OLD),
        (NOW + timedelta(minutes=5), None),  # ровно «сейчас + 5 минут» — ещё можно
        (NOW + timedelta(minutes=5, milliseconds=1), ReasonCode.IN_FUTURE),
    ],
)
def test_time_window(start_ts: datetime, expected: ReasonCode | None) -> None:
    rejection = check_time_window(event(start_ts), NOW)

    assert (rejection.reason_code if rejection else None) == expected


def test_rejection_keeps_readable_fields() -> None:
    old = NOW - timedelta(days=31)

    rejection = check_time_window(event(old), NOW)

    assert rejection is not None
    assert rejection.invocation_id == "b02c7e10"
    assert rejection.start_ts == old
    assert rejection.reason == "start_ts старше 30 дней"


async def test_accept_events_publishes_one_message_with_all_items() -> None:
    publisher = FakePublisher()
    invalid = Rejection(
        reason_code=ReasonCode.INVALID_FIELD, reason="duration_ms должен быть не меньше 0"
    )
    request_id = uuid.uuid4()

    results = await accept_events(
        function=FUNCTION,
        events=[event(NOW, "a"), invalid, event(NOW + timedelta(hours=1), "c")],
        received_at=NOW,
        request_id=request_id,
        publisher=publisher,
    )

    assert [(r.invocation_id, r.accepted, r.reason_code) for r in results] == [
        ("a", True, None),
        (None, False, ReasonCode.INVALID_FIELD),
        ("c", False, ReasonCode.IN_FUTURE),
    ]
    [message] = publisher.messages
    assert message.request_id == request_id
    assert message.function_id == FUNCTION.id
    assert message.plan_id == FUNCTION.plan_id
    assert message.received_at == NOW
    assert [type(item) for item in message.items] == [AcceptedItem, RejectedItem, RejectedItem]
    assert [item.index for item in message.items] == [0, 1, 2]
