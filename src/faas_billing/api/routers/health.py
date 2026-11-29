"""Служебные эндпоинты: /healthz, /readyz, /metrics. В контракт не входят."""

import asyncio
from collections.abc import Mapping
from typing import Annotated

from fastapi import APIRouter, Depends, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from faas_billing.api.deps import Probe, get_probes
from faas_billing.api.routing import DecimalJSONRoute
from faas_billing.api.schemas import ErrorOut, HealthOut, ReadyOut
from faas_billing.domain.errors import UnavailableError

PROBE_TIMEOUT_SECONDS = 2

router = APIRouter(route_class=DecimalJSONRoute, tags=["service"])


@router.get("/healthz", summary="Процесс жив")
async def healthz() -> HealthOut:
    return HealthOut(status="ok")


async def _passes(probe: Probe) -> bool:
    try:
        return await asyncio.wait_for(probe(), timeout=PROBE_TIMEOUT_SECONDS)
    except Exception:
        return False


@router.get(
    "/readyz",
    summary="PostgreSQL и NATS доступны",
    responses={503: {"model": ErrorOut}},
)
async def readyz(probes: Annotated[Mapping[str, Probe], Depends(get_probes)]) -> ReadyOut:
    results = {name: await _passes(probe) for name, probe in probes.items()}
    failed = [name for name, ok in results.items() if not ok]
    if failed:
        raise UnavailableError("Недоступно: " + ", ".join(failed))
    return ReadyOut(status="ok", checks=dict.fromkeys(results, "ok"))


@router.get("/metrics", include_in_schema=False)
async def metrics() -> Response:
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)
