import uuid
from datetime import UTC, datetime
from typing import cast

import pytest
from nats.aio.msg import Msg

from faas_billing.domain.models import IngestMessage, ReasonCode, RejectedItem, Rejection
from faas_billing.worker.runner import Fetched, retry_delay, split_by_events


def fetched(events: int) -> Fetched:
    rejection = Rejection(reason_code=ReasonCode.INVALID_FIELD, reason="x")
    message = IngestMessage(
        request_id=uuid.uuid4(),
        received_at=datetime(2026, 10, 28, tzinfo=UTC),
        function_id=uuid.uuid4(),
        plan_id=uuid.uuid4(),
        items=tuple(RejectedItem(i, rejection) for i in range(events)),
    )
    # Сообщение NATS здесь не используется, нужен только счёт событий.
    return Fetched(cast(Msg, None), message)


def sizes(groups: list[list[Fetched]]) -> list[list[int]]:
    return [[len(item.message.items) for item in group] for group in groups]


def test_messages_are_grouped_up_to_the_event_limit() -> None:
    items = [fetched(n) for n in (500, 500, 500, 500, 500, 10)]

    assert sizes(split_by_events(items, 2000)) == [[500, 500, 500, 500], [500, 10]]


def test_message_is_never_split() -> None:
    assert sizes(split_by_events([fetched(500), fetched(3)], 100)) == [[500], [3]]


def test_empty() -> None:
    assert split_by_events([], 2000) == []


@pytest.mark.parametrize(("delivered", "delay"), [(1, 1.0), (2, 5.0), (3, 30.0), (10, 30.0)])
def test_retry_delay_grows(delivered: int, delay: float) -> None:
    assert retry_delay(delivered) == delay
