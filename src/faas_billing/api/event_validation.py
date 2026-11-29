"""Проверка одного события из POST /v1/events.

Каждое событие проверяется отдельно, поэтому одно плохое событие не отклоняет всю пачку:
оно получает status rejected и причину invalid_field с текстом первой ошибки.
"""

import re
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    BeforeValidator,
    Field,
    TypeAdapter,
    ValidationError,
)

from faas_billing.api.errors import issues_from_pydantic
from faas_billing.domain.models import (
    MAX_REASON_LENGTH,
    EventData,
    ReasonCode,
    Rejection,
)
from faas_billing.domain.timeutil import to_utc_ms

_INVOCATION_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
_VCPU_STEP = Decimal("0.001")
MAX_MEMORY_MB = 2_147_483_647  # предел INTEGER в PostgreSQL


def _check_invocation_id(value: str) -> str:
    if not _INVOCATION_ID.fullmatch(value):
        raise ValueError("должен содержать от 1 до 64 символов A-Z a-z 0-9 _ -")
    return value


def _require_string(value: object) -> object:
    if not isinstance(value, str):
        raise ValueError("должен быть строкой с датой и временем ISO 8601")
    return value


def _require_number(value: object) -> object:
    # Строки и true/false не принимаются: в контракте vcpu — число.
    if isinstance(value, bool) or not isinstance(value, int | Decimal):
        raise ValueError("должен быть числом")
    return value


def _three_places(value: Decimal) -> Decimal:
    if value != value.quantize(_VCPU_STEP):
        raise ValueError("должен иметь не больше 3 знаков после точки")
    return value.quantize(_VCPU_STEP)


InvocationId = Annotated[str, Field(strict=True), AfterValidator(_check_invocation_id)]
StartTs = Annotated[AwareDatetime, BeforeValidator(_require_string), AfterValidator(to_utc_ms)]
Vcpu = Annotated[
    Decimal,
    BeforeValidator(_require_number),
    Field(gt=0, lt=1_000_000),
    AfterValidator(_three_places),
]


class EventIn(BaseModel):
    """Событие вызова функции (эндпоинт 0)."""

    invocation_id: InvocationId = Field(description="1–64 символа A-Z a-z 0-9 _ -")
    start_ts: StartTs = Field(description="Не позже «сейчас + 5 минут», не старше 30 дней")
    duration_ms: int = Field(strict=True, ge=0, le=900_000)
    init_ms: int = Field(default=0, strict=True, ge=0, le=60_000)
    memory_mb: int = Field(strict=True, gt=0, le=MAX_MEMORY_MB)
    vcpu: Vcpu = Field(description="Больше 0, до 3 знаков после точки")
    status: Literal["ok", "error"] = "ok"

    def to_domain(self) -> EventData:
        return EventData(
            invocation_id=self.invocation_id,
            start_ts=self.start_ts,
            duration_ms=self.duration_ms,
            init_ms=self.init_ms,
            memory_mb=self.memory_mb,
            vcpu=self.vcpu,
            status=self.status,
        )


_READ_INVOCATION_ID: TypeAdapter[str] = TypeAdapter(InvocationId)
_READ_START_TS: TypeAdapter[datetime] = TypeAdapter(StartTs)


def _readable[T](adapter: TypeAdapter[T], raw: dict[str, object], key: str) -> T | None:
    """Значение поля, если оно само по себе проходит своё правило, иначе None."""
    if key not in raw:
        return None
    try:
        return adapter.validate_python(raw[key])
    except ValidationError:
        return None


def validate_event(raw: object) -> EventData | Rejection:
    if not isinstance(raw, dict):
        return Rejection(
            reason_code=ReasonCode.INVALID_FIELD, reason="событие должно быть объектом"
        )
    try:
        return EventIn.model_validate(raw).to_domain()
    except ValidationError as exc:
        first = issues_from_pydantic(exc.errors())[0]
        return Rejection(
            reason_code=ReasonCode.INVALID_FIELD,
            reason=first.message[:MAX_REASON_LENGTH],
            invocation_id=_readable(_READ_INVOCATION_ID, raw, "invocation_id"),
            start_ts=_readable(_READ_START_TS, raw, "start_ts"),
        )


INGEST_BODY_SCHEMA = {
    "type": "object",
    "required": ["events"],
    "properties": {
        "events": {
            "type": "array",
            "maxItems": 500,
            "items": EventIn.model_json_schema(),
        }
    },
}
