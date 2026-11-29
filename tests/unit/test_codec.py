import uuid
from datetime import UTC, datetime
from decimal import Decimal

from faas_billing.domain.models import (
    AcceptedItem,
    EventData,
    IngestMessage,
    ReasonCode,
    RejectedItem,
    Rejection,
)
from faas_billing.queue.codec import MAX_ITEM_BYTES, decode, encode, max_message_bytes

T = datetime(2026, 10, 28, 13, 30, 1, 540000, tzinfo=UTC)


def message(*items: AcceptedItem | RejectedItem) -> IngestMessage:
    return IngestMessage(
        request_id=uuid.uuid4(),
        received_at=T,
        function_id=uuid.uuid4(),
        plan_id=uuid.uuid4(),
        items=items,
    )


def test_roundtrip_keeps_every_field() -> None:
    original = message(
        AcceptedItem(
            0,
            EventData(
                invocation_id="b02c7e10",
                start_ts=T,
                duration_ms=455,
                init_ms=320,
                memory_mb=512,
                vcpu=Decimal("0.500"),
                status="error",
            ),
        ),
        RejectedItem(1, Rejection(reason_code=ReasonCode.INVALID_FIELD, reason="vcpu обязателен")),
        RejectedItem(
            2,
            Rejection(
                reason_code=ReasonCode.TOO_OLD,
                reason="start_ts старше 30 дней",
                invocation_id="x",
                start_ts=T,
            ),
        ),
    )

    assert decode(encode(original)) == original


def test_vcpu_travels_as_string_not_float() -> None:
    item = AcceptedItem(
        0,
        EventData(
            invocation_id="a",
            start_ts=T,
            duration_ms=1,
            init_ms=0,
            memory_mb=1,
            vcpu=Decimal("0.333"),
            status="ok",
        ),
    )

    assert b'"vcpu":"0.333"' in encode(message(item))


def test_largest_items_fit_the_size_bound() -> None:
    """Самые длинные элементы, какие может построить Ingest, не больше MAX_ITEM_BYTES."""
    longest_event = AcceptedItem(
        499_999,
        EventData(
            invocation_id="x" * 64,
            start_ts=T,
            duration_ms=900_000,
            init_ms=60_000,
            memory_mb=2_147_483_647,
            vcpu=Decimal("999999.999"),
            status="error",
        ),
    )
    longest_rejection = RejectedItem(
        499_999,
        Rejection(
            reason_code=ReasonCode.INVALID_FIELD,
            reason="ж" * 200,  # причина обрезается до 200 символов, кириллица — 2 байта
            invocation_id="x" * 64,
            start_ts=T,
        ),
    )
    empty = len(encode(message()))

    for item in (longest_event, longest_rejection):
        assert len(encode(message(item))) - empty <= MAX_ITEM_BYTES


def test_full_batch_fits_default_nats_payload() -> None:
    assert max_message_bytes(500) <= 1024 * 1024
