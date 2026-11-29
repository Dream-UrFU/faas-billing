"""Счёт (эндпоинты 13 и 14). Счёт не хранится, а считается при запросе."""

from typing import Annotated

from fastapi import APIRouter, Depends

from faas_billing.api.deps import get_reports
from faas_billing.api.routing import DecimalJSONRoute
from faas_billing.api.schemas import (
    AuditParamsOut,
    AuditPlanOut,
    ErrorOut,
    InvoiceLineOut,
    InvoiceOut,
    LineAuditOut,
    PlanShortOut,
)
from faas_billing.domain.errors import NotFoundError
from faas_billing.domain.timeutil import utc_now
from faas_billing.reports.invoice import audit_line, build_invoice, parse_line_id, parse_period
from faas_billing.storage.reports_store import PgReportsStore

router = APIRouter(route_class=DecimalJSONRoute, prefix="/v1/invoices", tags=["invoices"])

LINE_NOT_FOUND = "Строки счёта нет"


@router.get(
    "/{period}",
    summary="Счёт за месяц",
    description="period: YYYY-MM или current. Месяц считается по UTC.",
    responses={422: {"model": ErrorOut}},
)
async def get_invoice(
    period: str, reports: Annotated[PgReportsStore, Depends(get_reports)]
) -> InvoiceOut:
    now = utc_now()
    month = parse_period(period, now)
    invoice = build_invoice(month, await reports.invoice_versions(month), now)
    return InvoiceOut(
        id=month.label,
        period=month.label,
        status=invoice.status,
        lines=[
            InvoiceLineOut(
                id=line.id,
                type=line.type,
                plan=PlanShortOut(id=line.plan_id, name=line.plan_name),
                plan_version=line.plan_version,
                quantity=line.quantity,
                unit=line.unit,
                rate=line.rate,
                amount=line.amount,
            )
            for line in invoice.lines
        ],
        total=invoice.total,
        updated_at=invoice.updated_at,
    )


@router.get(
    "/{period}/lines/{line_id}/audit",
    summary="Аудит строки счёта по сырым событиям",
    description=(
        "Пересчитывает строку по каждому событию той же функцией, что и биллинг. "
        "На большом месяце занимает несколько секунд."
    ),
    responses={404: {"model": ErrorOut}, 422: {"model": ErrorOut}},
)
async def audit_invoice_line(
    period: str, line_id: str, reports: Annotated[PgReportsStore, Depends(get_reports)]
) -> LineAuditOut:
    month = parse_period(period, utc_now())
    parsed = parse_line_id(line_id)
    if parsed is None:
        raise NotFoundError(LINE_NOT_FOUND)
    plan_id, number, line_type = parsed
    found = await reports.plan_version(plan_id, number)
    if found is None:
        raise NotFoundError(LINE_NOT_FOUND)
    plan_name, version = found
    # Строки есть в счёте, только если по версии в этом месяце были события.
    if not await reports.version_has_events(version.id, month):
        raise NotFoundError(LINE_NOT_FOUND)
    audit = await audit_line(
        line_type=line_type,
        plan_id=plan_id,
        plan_name=plan_name,
        version=version,
        events=reports.line_events(version.id, month, cold_only=line_type == "cold_start"),
        duplicates_dropped=await reports.duplicates_dropped(plan_id, month),
    )
    tariff = version.tariff
    return LineAuditOut(
        line_id=audit.line_id,
        type=audit.type,
        formula=audit.formula,
        plan=AuditPlanOut(id=plan_id, name=plan_name, version=version.version),
        rate=audit.rate,
        params=AuditParamsOut(
            rounding_ms=tariff.rounding_ms,
            min_duration_ms=tariff.min_duration_ms,
            cold_start_policy=tariff.cold_start_policy.value,
        ),
        events_count=audit.events_count,
        duplicates_dropped=audit.duplicates_dropped,
        events_hash=audit.events_hash,
        intermediate={
            key: value if isinstance(value, int) else format(value, "f")
            for key, value in audit.intermediate.items()
        },
        amount=audit.amount,
    )
