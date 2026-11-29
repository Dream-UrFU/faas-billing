"""Формат сообщения в очереди: JSON в UTF-8.

    {"request_id": "...", "received_at": "...Z", "function_id": "...", "plan_id": "...",
     "items": [{"index": 0, "event": {...}}, {"index": 1, "rejection": {...}}]}

vcpu передаётся строкой, чтобы число не прошло через float.

Размер сообщения ограничен построением: в него попадают только нормализованные поля,
длина каждого ограничена правилами контракта, текст причины обрезан до 200 символов.
Поэтому сообщение никогда не больше max_message_bytes(число событий), и это проверяется
при старте api против max_payload сервера NATS.
"""

import json
from datetime import datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from faas_billing.domain.models import (
    AcceptedItem,
    EventData,
    IngestItem,
    IngestMessage,
    ReasonCode,
    RejectedItem,
    Rejection,
)
from faas_billing.domain.timeutil import isoformat_ms, parse_iso

# Верхняя граница одного элемента items в байтах. Самый длинный элемент — отклонённое
# событие с причиной в 200 кириллических символов (2 байта каждый), это около 650 байт.
MAX_ITEM_BYTES = 1024
ENVELOPE_BYTES = 512


def max_message_bytes(max_items: int) -> int:
    return ENVELOPE_BYTES + max_items * MAX_ITEM_BYTES


def _event_to_json(event: EventData) -> dict[str, Any]:
    return {
        "invocation_id": event.invocation_id,
        "start_ts": isoformat_ms(event.start_ts),
        "duration_ms": event.duration_ms,
        "init_ms": event.init_ms,
        "memory_mb": event.memory_mb,
        "vcpu": format(event.vcpu, "f"),
        "status": event.status,
    }


def _item_to_json(item: IngestItem) -> dict[str, Any]:
    if isinstance(item, AcceptedItem):
        return {"index": item.index, "event": _event_to_json(item.event)}
    rejection = item.rejection
    return {
        "index": item.index,
        "rejection": {
            "reason_code": rejection.reason_code.value,
            "reason": rejection.reason,
            "invocation_id": rejection.invocation_id,
            "start_ts": isoformat_ms(rejection.start_ts) if rejection.start_ts else None,
        },
    }


def encode(message: IngestMessage) -> bytes:
    body = {
        "request_id": str(message.request_id),
        "received_at": isoformat_ms(message.received_at),
        "function_id": str(message.function_id),
        "plan_id": str(message.plan_id),
        "items": [_item_to_json(item) for item in message.items],
    }
    return json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _optional_ts(value: str | None) -> datetime | None:
    return parse_iso(value) if value is not None else None


def _item_from_json(raw: dict[str, Any]) -> IngestItem:
    index = int(raw["index"])
    if "event" in raw:
        event = raw["event"]
        return AcceptedItem(
            index,
            EventData(
                invocation_id=str(event["invocation_id"]),
                start_ts=parse_iso(event["start_ts"]),
                duration_ms=int(event["duration_ms"]),
                init_ms=int(event["init_ms"]),
                memory_mb=int(event["memory_mb"]),
                vcpu=Decimal(str(event["vcpu"])),
                status=str(event["status"]),
            ),
        )
    rejection = raw["rejection"]
    return RejectedItem(
        index,
        Rejection(
            reason_code=ReasonCode(rejection["reason_code"]),
            reason=str(rejection["reason"]),
            invocation_id=rejection["invocation_id"],
            start_ts=_optional_ts(rejection["start_ts"]),
        ),
    )


def decode(data: bytes) -> IngestMessage:
    """Обратное к encode. Испорченное сообщение: ValueError, KeyError или TypeError."""
    body = json.loads(data)
    return IngestMessage(
        request_id=UUID(body["request_id"]),
        received_at=parse_iso(body["received_at"]),
        function_id=UUID(body["function_id"]),
        plan_id=UUID(body["plan_id"]),
        items=tuple(_item_from_json(item) for item in body["items"]),
    )
