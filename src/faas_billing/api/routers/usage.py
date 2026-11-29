"""Дашборд (эндпоинты 1–3). Читают только часовые агрегаты."""

from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query

from faas_billing.api.deps import get_catalog, get_reports
from faas_billing.api.params import FromParam, ToParam, parse_id, require_order
from faas_billing.api.routing import DecimalJSONRoute
from faas_billing.api.schemas import (
    CostBreakdownOut,
    ErrorOut,
    PeriodOut,
    SeriesPointOut,
    SummaryOut,
    TimeseriesOut,
    TopFunctionOut,
    TopFunctionsOut,
)
from faas_billing.domain.errors import NotFoundError, ValidationFailedError
from faas_billing.reports.usage import (
    MAX_POINTS,
    bucket_starts,
    build_series,
    build_summary,
    build_top,
    hour_period,
    points_count,
)
from faas_billing.storage.catalog_store import PgCatalogStore
from faas_billing.storage.reports_store import PgReportsStore

router = APIRouter(route_class=DecimalJSONRoute, prefix="/v1/usage", tags=["usage"])

FunctionIdParam = Annotated[str | None, Query(description="Только одна функция")]
ERRORS: dict[int | str, dict[str, Any]] = {404: {"model": ErrorOut}, 422: {"model": ErrorOut}}


async def _function_filter(function_id: str | None, catalog: PgCatalogStore) -> UUID | None:
    if function_id is None:
        return None
    parsed = parse_id(function_id, "Функция не найдена")
    if await catalog.get_function(parsed) is None:
        raise NotFoundError("Функция не найдена")
    return parsed


@router.get("/summary", summary="Сводка за период", responses=ERRORS)
async def usage_summary(
    from_: FromParam,
    to: ToParam,
    reports: Annotated[PgReportsStore, Depends(get_reports)],
    catalog: Annotated[PgCatalogStore, Depends(get_catalog)],
    function_id: FunctionIdParam = None,
) -> SummaryOut:
    require_order(from_, to)
    function = await _function_filter(function_id, catalog)
    period = hour_period(from_, to)
    totals = await reports.usage_totals(period, function)
    previous = await reports.usage_totals(period.previous(), function)
    summary = build_summary(period, totals, previous.calls)
    return SummaryOut(
        period=PeriodOut(from_=period.start, to=period.end),
        calls=summary.calls,
        calls_change_pct=summary.calls_change_pct,
        cold_calls=summary.cold_calls,
        duration_ms_sum=summary.duration_ms_sum,
        duration_ms_avg=summary.duration_ms_avg,
        gb_seconds=summary.gb_seconds,
        vcpu_seconds=summary.vcpu_seconds,
        cost_total=summary.cost.total,
        cost_breakdown=CostBreakdownOut.of(summary.cost),
        updated_at=summary.updated_at,
    )


@router.get("/timeseries", summary="Ряд потребления по часам или суткам", responses=ERRORS)
async def usage_timeseries(
    from_: FromParam,
    to: ToParam,
    granularity: Annotated[Literal["hour", "day"], Query(description="hour или day")],
    reports: Annotated[PgReportsStore, Depends(get_reports)],
    catalog: Annotated[PgCatalogStore, Depends(get_catalog)],
    function_id: FunctionIdParam = None,
) -> TimeseriesOut:
    require_order(from_, to)
    period = hour_period(from_, to)
    if points_count(period, granularity) > MAX_POINTS:
        raise ValidationFailedError(
            f"Больше {MAX_POINTS} точек: уменьшите период или возьмите granularity=day",
            field="granularity",
        )
    function = await _function_filter(function_id, catalog)
    totals = await reports.usage_series(period, function, granularity)
    points = build_series(bucket_starts(period, granularity), totals)
    return TimeseriesOut(
        granularity=granularity,
        points=[
            SeriesPointOut(
                bucket_ts=point.bucket_ts,
                calls=point.calls,
                cold_calls=point.cold_calls,
                duration_ms_sum=point.duration_ms_sum,
                gb_seconds=point.gb_seconds,
                vcpu_seconds=point.vcpu_seconds,
                cost=point.cost,
            )
            for point in points
        ],
    )


@router.get("/top-functions", summary="Самые дорогие функции за период", responses=ERRORS)
async def usage_top_functions(
    from_: FromParam,
    to: ToParam,
    reports: Annotated[PgReportsStore, Depends(get_reports)],
    limit: Annotated[int, Query(ge=1, le=50, description="По умолчанию 10, максимум 50")] = 10,
) -> TopFunctionsOut:
    require_order(from_, to)
    rows = await reports.top_functions(hour_period(from_, to), limit)
    return TopFunctionsOut(
        items=[
            TopFunctionOut(
                function_id=item.function_id,
                name=item.name,
                calls=item.calls,
                cold_start_pct=item.cold_start_pct,
                cost=item.cost,
            )
            for item in build_top(rows)
        ]
    )
