"""Статистика функции (эндпоинт 11) по сырым событиям.

10 событий 28 октября с длительностью 10, 20, ..., 100 мс (512 МБ, 0,5 vCPU, BIG_TARIFF).
Три первых — холодные с init 100, 200 и 300 мс.
  стоимость тёплой части: 10 · 0.0123 + 550 мс · 0.0000273 = 0.138015
  cold start: 0.00273 + 0.00546 + 0.00819 = 0.01638
  итого 0.154395
"""

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from httpx import AsyncClient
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

T = datetime(2026, 10, 28, 9, tzinfo=UTC)
WINDOW = {"from": "2026-10-28T00:00:00Z", "to": "2026-10-29T00:00:00Z"}


@pytest.fixture
async def function_id(engine: AsyncEngine) -> uuid.UUID:
    plan_id, _ = await create_plan(engine, [(datetime(2026, 10, 1, tzinfo=UTC), BIG_TARIFF)])
    function = await create_function(engine, plan_id)
    events = [
        make_event(
            f"e{i}",
            T + timedelta(minutes=i),
            duration_ms=10 * i,
            init_ms=100 * i if i <= 3 else 0,
        )
        for i in range(1, 11)
    ]
    await ingest(engine, make_message(function, plan_id, *events))
    return function


async def test_function_details(api: AsyncClient, function_id: uuid.UUID) -> None:
    response = await api.get(f"/v1/functions/{function_id}", params=WINDOW)

    assert response.status_code == 200
    body = response.json()
    assert list(body) == ["id", "name", "mode", "plan", "created_at", "stats"]
    assert body["plan"]["version"] == 1
    assert body["stats"] == {
        "calls": 10,
        "duration_ms_sum": 550,
        # percentile_disc: значения из данных, без интерполяции.
        "duration_ms": {"p50": 50, "p95": 100, "p99": 100},
        "cold_start": {
            "calls": 3,
            "calls_pct": 30.0,
            "init_ms_avg": 200.0,
            "cost": "0.0164",
            "cost_pct": 10.6,  # 0.01638 / 0.154395
        },
        "cost_total": "0.1544",
    }


async def test_period_without_events(api: AsyncClient, function_id: uuid.UUID) -> None:
    response = await api.get(
        f"/v1/functions/{function_id}",
        params={"from": "2026-10-01T00:00:00Z", "to": "2026-10-02T00:00:00Z"},
    )

    assert response.json()["stats"] == {
        "calls": 0,
        "duration_ms_sum": 0,
        "duration_ms": {"p50": None, "p95": None, "p99": None},
        "cold_start": {
            "calls": 0,
            "calls_pct": None,
            "init_ms_avg": None,
            "cost": "0.0000",
            "cost_pct": None,
        },
        "cost_total": "0.0000",
    }


async def test_period_of_exactly_31_days_is_allowed(
    api: AsyncClient, function_id: uuid.UUID
) -> None:
    response = await api.get(
        f"/v1/functions/{function_id}",
        params={"from": "2026-10-01T00:00:00Z", "to": "2026-11-01T00:00:00Z"},
    )

    assert response.status_code == 200
    assert response.json()["stats"]["calls"] == 10


@pytest.mark.parametrize(
    ("params", "field"),
    [
        ({"from": "2026-10-01T00:00:00Z", "to": "2026-11-01T00:00:00.001Z"}, "to"),
        ({"to": "2026-10-29T00:00:00Z"}, "from"),
        ({"from": "2026-10-28T00:00:00Z"}, "to"),
        ({"from": "2026-10-29T00:00:00Z", "to": "2026-10-28T00:00:00Z"}, "to"),
    ],
)
async def test_validation(
    api: AsyncClient, function_id: uuid.UUID, params: dict[str, str], field: str
) -> None:
    response = await api.get(f"/v1/functions/{function_id}", params=params)

    assert response.status_code == 422
    assert response.json()["error"]["field"] == field


@pytest.mark.parametrize("function", ["00000000-0000-4000-8000-000000000000", "nope"])
async def test_unknown_function_is_404(api: AsyncClient, function: str) -> None:
    response = await api.get(f"/v1/functions/{function}", params=WINDOW)

    assert response.status_code == 404
