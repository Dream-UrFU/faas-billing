"""Тарифы (эндпоинты 7–10). Версии неизменяемы: PUT, PATCH и DELETE нет."""

from typing import Annotated

from fastapi import APIRouter, Depends

from faas_billing.api.deps import get_actor, get_catalog
from faas_billing.api.params import parse_id
from faas_billing.api.presenters import version_out, version_ref_out
from faas_billing.api.routing import DecimalJSONRoute
from faas_billing.api.schemas import (
    CalculateIn,
    CalculateOut,
    CostBreakdownOut,
    ErrorOut,
    PlanCreatedOut,
    PlanIn,
    PlanItemOut,
    PlansOut,
    VersionIn,
    VersionOut,
    VersionsOut,
)
from faas_billing.domain.tariffs import active_version, scheduled_version
from faas_billing.pricing import estimate
from faas_billing.storage.catalog_store import PgCatalogStore

router = APIRouter(route_class=DecimalJSONRoute, prefix="/v1/plans", tags=["plans"])

NOT_FOUND = "План не найден"


@router.get("", summary="Тарифные планы")
async def list_plans(catalog: Annotated[PgCatalogStore, Depends(get_catalog)]) -> PlansOut:
    plans, now = await catalog.list_plans()
    return PlansOut(
        items=[
            PlanItemOut(
                id=item.plan.id,
                name=item.plan.name,
                current_version=version_ref_out(active_version(item.versions, now)),
                scheduled_version=version_ref_out(scheduled_version(item.versions, now)),
                created_at=item.plan.created_at,
            )
            for item in plans
        ]
    )


@router.post(
    "",
    status_code=201,
    summary="Создать план с первой версией",
    responses={409: {"model": ErrorOut}, 422: {"model": ErrorOut}},
)
async def create_plan(
    body: PlanIn,
    catalog: Annotated[PgCatalogStore, Depends(get_catalog)],
    actor: Annotated[str, Depends(get_actor)],
) -> PlanCreatedOut:
    created, now = await catalog.create_plan(body.name, body.to_tariff(), body.valid_from, actor)
    [version] = created.versions
    return PlanCreatedOut(
        id=created.plan.id,
        name=created.plan.name,
        version=version_out(version, created.versions, now),
    )


@router.get(
    "/{plan_id}/versions",
    summary="Все версии плана, от новой к старой",
    responses={404: {"model": ErrorOut}},
)
async def list_versions(
    plan_id: str, catalog: Annotated[PgCatalogStore, Depends(get_catalog)]
) -> VersionsOut:
    plan, now = await catalog.get_plan(parse_id(plan_id, NOT_FOUND))
    return VersionsOut(items=[version_out(v, plan.versions, now) for v in reversed(plan.versions)])


@router.post(
    "/{plan_id}/versions",
    status_code=201,
    summary="Добавить версию тарифа",
    description=(
        "Номер назначает бэкенд. valid_from не раньше чем через 60 секунд и позже всех "
        "прежних версий плана; по умолчанию «сейчас + 60 с»."
    ),
    responses={404: {"model": ErrorOut}, 422: {"model": ErrorOut}},
)
async def create_version(
    plan_id: str,
    body: VersionIn,
    catalog: Annotated[PgCatalogStore, Depends(get_catalog)],
    actor: Annotated[str, Depends(get_actor)],
) -> VersionOut:
    parsed = parse_id(plan_id, NOT_FOUND)
    version, now = await catalog.create_version(parsed, body.to_tariff(), body.valid_from, actor)
    return version_out(version, [version], now)


@router.post(
    "/calculate",
    summary="Калькулятор стоимости",
    description="Считает той же функцией, что и биллинг. Ничего не сохраняет.",
    responses={422: {"model": ErrorOut}},
)
async def calculate(body: CalculateIn) -> CalculateOut:
    result = estimate(
        body.rates.to_tariff(),
        calls=body.calls,
        duration_ms=body.duration_ms,
        memory_mb=body.memory_mb,
        vcpu=body.vcpu,
        cold_calls=body.cold_calls,
        init_ms=body.init_ms,
    )
    return CalculateOut(
        cost_total=result.total,
        cost_per_call=result.cost_per_call,
        cost_breakdown=CostBreakdownOut.of(result.breakdown),
    )
