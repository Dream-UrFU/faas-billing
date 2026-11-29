"""Деньги в JSON — только строки. Проверяется каждый эндпоинт, который отдаёт деньги.

Две проверки на каждый ответ:
1. все денежные поля по путям из контракта — строки с десятичной записью числа;
2. во всём ответе нет ни одного дробного JSON-числа, кроме полей, которые по контракту
   числа и не деньги (vcpu, проценты, средние).
"""

import re
import uuid
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import pytest
from httpx import AsyncClient, Response
from sqlalchemy.ext.asyncio import AsyncEngine

from tests.integration.support import (
    BIG_TARIFF,
    create_function,
    create_plan,
    ingest,
    make_event,
    make_message,
)

pytestmark = pytest.mark.integration

DECIMAL_STRING = re.compile(r"^\d+(\.\d+)?$")
NUMBER_FIELDS = {
    "vcpu",
    "calls_change_pct",
    "duration_ms_avg",
    "cold_start_pct",
    "calls_pct",
    "cost_pct",
    "init_ms_avg",
}
WINDOW = {"from": "2026-10-28T00:00:00Z", "to": "2026-10-29T00:00:00Z"}
RATES: dict[str, Any] = {
    "price_per_call": "0.0123",
    "price_per_ms": "0.00001",
    "price_per_gb_second": "0.0166",
    "price_per_vcpu_second": "0.018",
    "rounding_ms": 1,
    "min_duration_ms": 1,
    "cold_start_policy": "separate_rate",
    "cold_start_rate_per_second": "0.00005",
}
VERSION_MONEY = [
    "price_per_call",
    "price_per_ms",
    "price_per_gb_second",
    "price_per_vcpu_second",
    "cold_start_rate_per_second",
]


@dataclass
class Data:
    plan_id: uuid.UUID
    function_id: uuid.UUID


@pytest.fixture
async def data(engine: AsyncEngine) -> Data:
    plan_id, _ = await create_plan(engine, [(datetime(2026, 10, 1, tzinfo=UTC), BIG_TARIFF)])
    function_id = await create_function(engine, plan_id)
    t = datetime(2026, 10, 28, 13, 30, tzinfo=UTC)
    await ingest(
        engine,
        make_message(function_id, plan_id, make_event("a", t), make_event("b", t, init_ms=0)),
    )
    return Data(plan_id, function_id)


def resolve(body: Any, path: str) -> Iterator[Any]:
    """Значения по пути вида "cost_breakdown.*" или "items[].cost"."""
    head, _, rest = path.partition(".")
    if head == "*":
        values = list(body.values())
    elif head.endswith("[]"):
        values = list(body[head[:-2]])
    else:
        values = [body[head]]
    for value in values:
        if rest:
            yield from resolve(value, rest)
        else:
            yield value


def floats(body: Any, key: str = "") -> Iterator[str]:
    """Ключи, под которыми в ответе лежит дробное JSON-число."""
    if isinstance(body, float):
        yield key
    elif isinstance(body, dict):
        for name, value in body.items():
            yield from floats(value, name)
    elif isinstance(body, list):
        for value in body:
            yield from floats(value, key)


def assert_money_as_strings(response: Response, paths: list[str]) -> None:
    """Путь с ? на конце допускает null (например, rate строки cold_start)."""
    assert response.status_code < 300, response.text
    body = response.json()
    found = 0
    for raw_path in paths:
        nullable = raw_path.endswith("?")
        path = raw_path.removesuffix("?")
        for value in resolve(body, path):
            if nullable and value is None:
                continue
            found += 1
            assert isinstance(value, str), f"{path}: {value!r} не строка"
            assert DECIMAL_STRING.match(value), f"{path}: {value!r} не десятичная запись"
    assert found > 0, "в ответе нет ни одного денежного поля"
    unexpected = set(floats(body)) - NUMBER_FIELDS
    assert not unexpected, f"дробные числа в полях {unexpected}"


Call = Callable[[AsyncClient, Data], Awaitable[Response]]


async def _summary(api: AsyncClient, data: Data) -> Response:
    return await api.get("/v1/usage/summary", params=WINDOW)


async def _timeseries(api: AsyncClient, data: Data) -> Response:
    return await api.get("/v1/usage/timeseries", params=WINDOW | {"granularity": "hour"})


async def _top(api: AsyncClient, data: Data) -> Response:
    return await api.get("/v1/usage/top-functions", params=WINDOW)


async def _function_events(api: AsyncClient, data: Data) -> Response:
    return await api.get(f"/v1/functions/{data.function_id}/events")


async def _create_plan(api: AsyncClient, data: Data) -> Response:
    return await api.post("/v1/plans", json={"name": "Money"} | RATES)


async def _versions(api: AsyncClient, data: Data) -> Response:
    return await api.get(f"/v1/plans/{data.plan_id}/versions")


async def _create_version(api: AsyncClient, data: Data) -> Response:
    return await api.post(f"/v1/plans/{data.plan_id}/versions", json=RATES)


async def _function_details(api: AsyncClient, data: Data) -> Response:
    return await api.get(f"/v1/functions/{data.function_id}", params=WINDOW)


async def _calculate(api: AsyncClient, data: Data) -> Response:
    body = {"rates": RATES, "calls": 1000, "duration_ms": 100, "memory_mb": 256, "vcpu": 0.25}
    return await api.post("/v1/plans/calculate", json=body)


async def _invoice(api: AsyncClient, data: Data) -> Response:
    return await api.get("/v1/invoices/2026-10")


async def _line_audit(api: AsyncClient, data: Data) -> Response:
    return await api.get(f"/v1/invoices/2026-10/lines/{data.plan_id}-v1-memory/audit")


ENDPOINTS: list[tuple[str, Call, list[str]]] = [
    ("1 summary", _summary, ["cost_total", "cost_breakdown.*", "gb_seconds", "vcpu_seconds"]),
    ("2 timeseries", _timeseries, ["points[].cost", "points[].gb_seconds"]),
    ("3 top-functions", _top, ["items[].cost"]),
    ("6 function events", _function_events, ["items[].cost"]),
    ("8 create plan", _create_plan, [f"version.{name}" for name in VERSION_MONEY]),
    ("9 versions", _versions, [f"items[].{name}" for name in VERSION_MONEY[:4]]),
    ("10 create version", _create_version, VERSION_MONEY),
    ("11 function details", _function_details, ["stats.cost_total", "stats.cold_start.cost"]),
    ("12 calculate", _calculate, ["cost_total", "cost_per_call", "cost_breakdown.*"]),
    ("13 invoice", _invoice, ["total", "lines[].amount", "lines[].quantity", "lines[].rate?"]),
    ("14 line audit", _line_audit, ["amount", "rate", "intermediate.gb_seconds"]),
]


@pytest.mark.parametrize(("name", "call", "paths"), ENDPOINTS, ids=[e[0] for e in ENDPOINTS])
async def test_money_fields_are_strings(
    api: AsyncClient, data: Data, name: str, call: Call, paths: list[str]
) -> None:
    assert_money_as_strings(await call(api, data), paths)
