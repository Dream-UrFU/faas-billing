"""Приём событий (эндпоинт 0)."""

import uuid
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query, Request
from prometheus_client import Counter

from faas_billing.api.deps import (
    authenticate_function,
    get_publisher,
    get_reports,
    get_settings_dep,
)
from faas_billing.api.event_validation import INGEST_BODY_SCHEMA, validate_event
from faas_billing.api.pagination import (
    DEFAULT_LIMIT,
    CursorParam,
    LimitParam,
    decode_time_int,
    paginate,
)
from faas_billing.api.params import OptionalFromParam, OptionalToParam, require_order
from faas_billing.api.routing import DecimalJSONRoute, parse_json
from faas_billing.api.schemas import (
    ErrorOut,
    IngestOut,
    IngestResultOut,
    JournalItemOut,
    JournalPageOut,
)
from faas_billing.config import Settings
from faas_billing.domain.errors import BadRequestError, PayloadTooLargeError
from faas_billing.domain.models import FunctionAuth
from faas_billing.domain.timeutil import to_utc_ms, utc_now
from faas_billing.ingest.service import Publisher, accept_events
from faas_billing.reports.logs import JournalFilter
from faas_billing.storage.reports_store import PgReportsStore

INGEST_EVENTS = Counter("ingest_events_total", "События, пришедшие в POST /v1/events", ["result"])

router = APIRouter(route_class=DecimalJSONRoute, prefix="/v1", tags=["events"])


@router.post(
    "/events",
    status_code=202,
    summary="Принять события вызовов функции",
    description=(
        "Вызывает платформа. Функция определяется по ключу. До 500 событий в запросе. "
        "Невалидное событие не отклоняет пачку: оно получает status rejected. "
        "Дубликаты здесь не определяются, их статус виден в журнале (GET /v1/events)."
    ),
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": INGEST_BODY_SCHEMA}},
        }
    },
    responses={
        400: {"model": ErrorOut},
        401: {"model": ErrorOut},
        413: {"model": ErrorOut},
        503: {"model": ErrorOut},
    },
)
async def post_events(
    request: Request,
    function: Annotated[FunctionAuth, Depends(authenticate_function)],
    publisher: Annotated[Publisher, Depends(get_publisher)],
    settings: Annotated[Settings, Depends(get_settings_dep)],
) -> IngestOut:
    received_at = to_utc_ms(utc_now())
    body = await request.body()
    if len(body) > settings.ingest_max_body_bytes:
        raise PayloadTooLargeError(
            f"Тело запроса больше {settings.ingest_max_body_bytes} байт", field="events"
        )
    try:
        payload = parse_json(body)
    except ValueError as exc:
        raise BadRequestError("Тело запроса не разбирается как JSON") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("events"), list):
        raise BadRequestError("Тело должно быть объектом с массивом events", field="events")
    raw_events = payload["events"]
    if len(raw_events) > settings.ingest_max_batch:
        raise PayloadTooLargeError(
            f"Больше {settings.ingest_max_batch} событий в запросе", field="events"
        )

    request_id = uuid.uuid4()
    results = await accept_events(
        function=function,
        events=[validate_event(raw) for raw in raw_events],
        received_at=received_at,
        request_id=request_id,
        publisher=publisher,
    )
    accepted = sum(result.accepted for result in results)
    INGEST_EVENTS.labels("accepted").inc(accepted)
    INGEST_EVENTS.labels("rejected").inc(len(results) - accepted)
    return IngestOut(
        accepted=accepted,
        rejected=len(results) - accepted,
        results=[
            IngestResultOut(
                invocation_id=result.invocation_id,
                status="accepted" if result.accepted else "rejected",
                reason_code=result.reason_code.value if result.reason_code else None,
                reason=result.reason,
            )
            for result in results
        ],
        request_id=request_id,
    )


@router.get(
    "/events",
    summary="Журнал приёма: каждое пришедшее событие и его судьба",
    description="От новых к старым по received_at. from и to фильтруют по received_at.",
    responses={422: {"model": ErrorOut}},
)
async def get_journal(
    reports: Annotated[PgReportsStore, Depends(get_reports)],
    function_id: Annotated[str | None, Query(description="Только одна функция")] = None,
    status: Annotated[
        Literal["accepted", "duplicate", "rejected"] | None, Query(description="Статус события")
    ] = None,
    from_: OptionalFromParam = None,
    to: OptionalToParam = None,
    invocation_id: Annotated[str | None, Query(description="Точное совпадение")] = None,
    limit: LimitParam = DEFAULT_LIMIT,
    cursor: CursorParam = None,
) -> JournalPageOut:
    require_order(from_, to)
    after = decode_time_int(cursor) if cursor else None
    if function_id is not None:
        try:
            function_uuid = uuid.UUID(function_id)
        except ValueError:
            # Фильтр по несуществующей функции: пустой список, а не 404.
            return JournalPageOut(items=[], next_cursor=None)
    else:
        function_uuid = None
    flt = JournalFilter(
        function_id=function_uuid, status=status, start=from_, end=to, invocation_id=invocation_id
    )
    rows = await reports.journal(flt, limit, after)
    page, next_cursor = paginate(rows, limit, lambda row: (row.received_at, row.id))
    return JournalPageOut(
        items=[
            JournalItemOut(
                received_at=row.received_at,
                invocation_id=row.invocation_id,
                function_id=row.function_id,
                function_name=row.function_name,
                start_ts=row.start_ts,
                status=row.status,
                reason_code=row.reason_code,
                reason=row.reason,
            )
            for row in page
        ],
        next_cursor=next_cursor,
    )
