"""Функции (эндпоинты 4, 5, 6)."""

from typing import Annotated

from fastapi import APIRouter, Depends

from faas_billing.api.deps import get_actor, get_catalog, get_reports
from faas_billing.api.pagination import (
    DEFAULT_LIMIT,
    CursorParam,
    LimitParam,
    decode_time_text,
    decode_time_uuid,
    paginate,
)
from faas_billing.api.params import (
    FromParam,
    OptionalFromParam,
    OptionalToParam,
    ToParam,
    parse_id,
    require_order,
)
from faas_billing.api.presenters import function_out, plan_ref_out
from faas_billing.api.routing import DecimalJSONRoute
from faas_billing.api.schemas import (
    ColdStartStatsOut,
    ErrorOut,
    FunctionCreatedOut,
    FunctionDetailsOut,
    FunctionEventOut,
    FunctionEventsPageOut,
    FunctionIn,
    FunctionsPageOut,
    FunctionStatsOut,
    PercentilesOut,
)
from faas_billing.catalog.keys import hash_api_key, new_api_key
from faas_billing.domain.errors import NotFoundError, ValidationFailedError
from faas_billing.reports.functions import MAX_PERIOD, build_function_stats
from faas_billing.storage.catalog_store import PgCatalogStore
from faas_billing.storage.reports_store import PgReportsStore

router = APIRouter(route_class=DecimalJSONRoute, prefix="/v1/functions", tags=["functions"])

NOT_FOUND = "Функция не найдена"


@router.get("", summary="Список функций, от новых к старым", responses={422: {"model": ErrorOut}})
async def list_functions(
    catalog: Annotated[PgCatalogStore, Depends(get_catalog)],
    limit: LimitParam = DEFAULT_LIMIT,
    cursor: CursorParam = None,
) -> FunctionsPageOut:
    after = decode_time_uuid(cursor) if cursor else None
    rows = await catalog.list_functions(limit, after)
    page, next_cursor = paginate(rows, limit, lambda f: (f.created_at, f.id))
    return FunctionsPageOut(items=[function_out(f) for f in page], next_cursor=next_cursor)


@router.post(
    "",
    status_code=201,
    summary="Зарегистрировать функцию",
    description="api_key приходит целиком только в этом ответе: бэкенд хранит только его хэш.",
    responses={409: {"model": ErrorOut}, 422: {"model": ErrorOut}},
)
async def create_function(
    body: FunctionIn,
    catalog: Annotated[PgCatalogStore, Depends(get_catalog)],
    # X-Actor принимается и проверяется, но в MVP создание функции не аудируется.
    _actor: Annotated[str, Depends(get_actor)],
) -> FunctionCreatedOut:
    try:
        plan_id = parse_id(body.plan_id, "План не найден")
    except NotFoundError as exc:
        raise ValidationFailedError("План не найден", field="plan_id") from exc
    api_key = new_api_key()
    function = await catalog.create_function(body.name, plan_id, hash_api_key(api_key))
    return FunctionCreatedOut(
        id=function.id,
        name=function.name,
        plan=plan_ref_out(function.plan),
        api_key=api_key,
        created_at=function.created_at,
    )


@router.get(
    "/{function_id}/events",
    summary="Принятые и тарифицированные события функции",
    description="От новых к старым по start_ts. Дубли и отклонённые события — в журнале.",
    responses={404: {"model": ErrorOut}, 422: {"model": ErrorOut}},
)
async def function_events(
    function_id: str,
    catalog: Annotated[PgCatalogStore, Depends(get_catalog)],
    reports: Annotated[PgReportsStore, Depends(get_reports)],
    from_: OptionalFromParam = None,
    to: OptionalToParam = None,
    limit: LimitParam = DEFAULT_LIMIT,
    cursor: CursorParam = None,
) -> FunctionEventsPageOut:
    require_order(from_, to)
    parsed = parse_id(function_id, NOT_FOUND)
    if await catalog.get_function(parsed) is None:
        raise NotFoundError(NOT_FOUND)
    after = decode_time_text(cursor) if cursor else None
    rows = await reports.function_events(parsed, from_, to, limit, after)
    page, next_cursor = paginate(rows, limit, lambda r: (r.event.start_ts, r.event.invocation_id))
    return FunctionEventsPageOut(
        items=[
            FunctionEventOut(
                invocation_id=row.event.invocation_id,
                start_ts=row.event.start_ts,
                duration_ms=row.event.duration_ms,
                init_ms=row.event.init_ms,
                memory_mb=row.event.memory_mb,
                vcpu=row.event.vcpu,
                cold_start=row.event.is_cold,
                status="error" if row.event.status == "error" else "ok",
                plan_version=row.plan_version,
                cost=row.cost,
            )
            for row in page
        ],
        next_cursor=next_cursor,
    )


@router.get(
    "/{function_id}",
    summary="Функция и её статистика за период",
    description=(
        "Считается по сырым событиям: не опрашивайте чаще раза в 30 секунд. "
        "Период не длиннее 31 дня."
    ),
    responses={404: {"model": ErrorOut}, 422: {"model": ErrorOut}},
)
async def function_details(
    function_id: str,
    from_: FromParam,
    to: ToParam,
    catalog: Annotated[PgCatalogStore, Depends(get_catalog)],
    reports: Annotated[PgReportsStore, Depends(get_reports)],
) -> FunctionDetailsOut:
    require_order(from_, to)
    if to - from_ > MAX_PERIOD:
        raise ValidationFailedError("Период должен быть не длиннее 31 дня", field="to")
    function = await catalog.get_function(parse_id(function_id, NOT_FOUND))
    if function is None:
        raise NotFoundError(NOT_FOUND)
    stats = build_function_stats(await reports.function_stats(function.id, from_, to))
    return FunctionDetailsOut(
        id=function.id,
        name=function.name,
        plan=plan_ref_out(function.plan),
        created_at=function.created_at,
        stats=FunctionStatsOut(
            calls=stats.calls,
            duration_ms_sum=stats.duration_ms_sum,
            duration_ms=PercentilesOut(p50=stats.p50, p95=stats.p95, p99=stats.p99),
            cold_start=ColdStartStatsOut(
                calls=stats.cold_calls,
                calls_pct=stats.cold_calls_pct,
                init_ms_avg=stats.init_ms_avg,
                cost=stats.cold_start_cost,
                cost_pct=stats.cold_start_cost_pct,
            ),
            cost_total=stats.cost_total,
        ),
    )
