"""Журнал аудита (эндпоинт 16). В MVP один тип записи: plan_version_created."""

from typing import Annotated

from fastapi import APIRouter, Depends

from faas_billing.api.deps import get_reports
from faas_billing.api.pagination import (
    DEFAULT_LIMIT,
    CursorParam,
    LimitParam,
    decode_time_int,
    paginate,
)
from faas_billing.api.params import OptionalFromParam, OptionalToParam, require_order
from faas_billing.api.routing import DecimalJSONRoute
from faas_billing.api.schemas import AuditItemOut, AuditPageOut, ErrorOut, PlanShortOut
from faas_billing.storage.reports_store import PgReportsStore

router = APIRouter(route_class=DecimalJSONRoute, prefix="/v1", tags=["audit"])


@router.get(
    "/audit-log",
    summary="Журнал изменений тарифов, от новых к старым",
    responses={422: {"model": ErrorOut}},
)
async def get_audit_log(
    reports: Annotated[PgReportsStore, Depends(get_reports)],
    from_: OptionalFromParam = None,
    to: OptionalToParam = None,
    limit: LimitParam = DEFAULT_LIMIT,
    cursor: CursorParam = None,
) -> AuditPageOut:
    require_order(from_, to)
    after = decode_time_int(cursor) if cursor else None
    rows = await reports.audit_log(from_, to, limit, after)
    page, next_cursor = paginate(rows, limit, lambda entry: (entry.ts, entry.id))
    return AuditPageOut(
        items=[
            AuditItemOut(
                ts=entry.ts,
                actor=entry.actor,
                action=entry.action,
                plan=PlanShortOut(id=entry.plan_id, name=entry.plan_name),
                from_version=entry.from_version,
                to_version=entry.to_version,
            )
            for entry in page
        ],
        next_cursor=next_cursor,
    )
