"""Дашборд (эндпоинты 1–3) на настоящей БД.

Данные (тариф BIG_TARIFF, 28 октября 2026, UTC):
  функция A: e0 10:30 тёплый (0.0247215), e1 13:30 холодный (0.0334575),
             e2 13:45 тёплый (0.0247215), e3 15:10 тёплый 100 мс, 256 МБ, 0,25 vCPU (0.014165)
  функция B: e4 13:59:59.999 холодный (0.0334575)
"""

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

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

DAY = datetime(2026, 10, 28, tzinfo=UTC)


def at(hour: int, minute: int = 0, second: int = 0, ms: int = 0) -> datetime:
    return DAY.replace(hour=hour, minute=minute, second=second, microsecond=ms * 1000)


@dataclass
class Data:
    function_a: uuid.UUID
    function_b: uuid.UUID


@pytest.fixture
async def data(engine: AsyncEngine) -> Data:
    plan_id, _ = await create_plan(engine, [(datetime(2026, 10, 1, tzinfo=UTC), BIG_TARIFF)])
    a = await create_function(engine, plan_id, name="resize-image")
    b = await create_function(engine, plan_id, name="send-email")
    await ingest(
        engine,
        make_message(
            a,
            plan_id,
            make_event("e0", at(10, 30), init_ms=0),
            make_event("e1", at(13, 30, 1, 540)),
            make_event("e2", at(13, 45), init_ms=0),
            make_event("e3", at(15, 10), duration_ms=100, init_ms=0, memory_mb=256, vcpu="0.250"),
        ),
        make_message(b, plan_id, make_event("e4", at(13, 59, 59, 999))),
    )
    return Data(a, b)


async def get(api: AsyncClient, path: str, **params: Any) -> Any:
    return await api.get(path, params=params)


# --- 1. Сводка -----------------------------------------------------------------------


async def test_summary(api: AsyncClient, data: Data) -> None:
    response = await get(
        api, "/v1/usage/summary", **{"from": "2026-10-28T13:10:00Z", "to": "2026-10-28T15:20:00Z"}
    )

    assert response.status_code == 200
    body = response.json()
    updated_at = body.pop("updated_at")
    assert body == {
        # Агрегаты часовые: from округлён вниз, to вверх.
        "period": {"from": "2026-10-28T13:00:00.000Z", "to": "2026-10-28T16:00:00.000Z"},
        "calls": 4,
        "calls_change_pct": 300.0,  # в [10:00, 13:00) был один вызов
        "cold_calls": 2,
        "duration_ms_sum": 1465,
        "duration_ms_avg": 366.3,  # 1465 / 4 = 366.25
        "gb_seconds": "0.708",  # 0.2275 · 3 + 0.025 = 0.7075
        "vcpu_seconds": "0.708",
        "cost_total": "0.1058",  # сумма округлённых частей
        "cost_breakdown": {
            "calls": "0.0492",  # 4 · 0.0123
            "duration": "0.0147",  # 0.01465
            "memory": "0.0117",  # 0.0117445
            "cpu": "0.0127",  # 0.012735
            "cold_start": "0.0175",  # 2 · 0.008736
        },
    }
    assert updated_at is not None
    assert updated_at.endswith("Z")


async def test_summary_for_one_function(api: AsyncClient, data: Data) -> None:
    response = await get(
        api,
        "/v1/usage/summary",
        **{"from": "2026-10-28T00:00:00Z", "to": "2026-10-29T00:00:00Z"},
        function_id=str(data.function_b),
    )

    body = response.json()
    assert (body["calls"], body["cold_calls"], body["cost_total"]) == (1, 1, "0.0335")


async def test_summary_of_empty_period(api: AsyncClient, data: Data) -> None:
    response = await get(
        api, "/v1/usage/summary", **{"from": "2026-09-01T00:00:00Z", "to": "2026-09-02T00:00:00Z"}
    )

    body = response.json()
    assert body["calls"] == 0
    assert body["calls_change_pct"] is None
    assert body["duration_ms_avg"] is None
    assert body["gb_seconds"] == body["vcpu_seconds"] == "0.000"
    assert body["cost_total"] == "0.0000"
    assert set(body["cost_breakdown"].values()) == {"0.0000"}
    assert body["updated_at"] is None


async def test_previous_period_without_calls_gives_null_change(
    api: AsyncClient, data: Data
) -> None:
    response = await get(
        api, "/v1/usage/summary", **{"from": "2026-10-28T10:00:00Z", "to": "2026-10-28T11:00:00Z"}
    )

    assert response.json()["calls"] == 1
    assert response.json()["calls_change_pct"] is None


@pytest.mark.parametrize(
    ("params", "field"),
    [
        ({"to": "2026-10-29T00:00:00Z"}, "from"),
        ({"from": "2026-10-28T00:00:00", "to": "2026-10-29T00:00:00Z"}, "from"),
        ({"from": "not-a-date", "to": "2026-10-29T00:00:00Z"}, "from"),
        ({"from": "2026-10-29T00:00:00Z", "to": "2026-10-29T00:00:00Z"}, "to"),
        ({"from": "2026-10-29T00:00:00Z", "to": "2026-10-28T00:00:00Z"}, "to"),
    ],
)
async def test_summary_validation(api: AsyncClient, params: dict[str, str], field: str) -> None:
    response = await get(api, "/v1/usage/summary", **params)

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"
    assert response.json()["error"]["field"] == field


@pytest.mark.parametrize("path", ["/v1/usage/summary", "/v1/usage/timeseries"])
@pytest.mark.parametrize("function_id", ["00000000-0000-4000-8000-000000000000", "not-a-uuid"])
async def test_unknown_function_is_404(api: AsyncClient, path: str, function_id: str) -> None:
    response = await get(
        api,
        path,
        **{"from": "2026-10-28T00:00:00Z", "to": "2026-10-29T00:00:00Z"},
        function_id=function_id,
        granularity="hour",
    )

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"


# --- 2. Ряд --------------------------------------------------------------------------


async def test_hourly_series_has_zero_points_for_empty_hours(api: AsyncClient, data: Data) -> None:
    response = await get(
        api,
        "/v1/usage/timeseries",
        **{"from": "2026-10-28T13:00:00Z", "to": "2026-10-28T16:00:00Z"},
        granularity="hour",
    )

    assert response.status_code == 200
    assert response.json() == {
        "granularity": "hour",
        "points": [
            {
                "bucket_ts": "2026-10-28T13:00:00.000Z",
                "calls": 3,
                "cold_calls": 2,
                "duration_ms_sum": 1365,
                "gb_seconds": "0.683",  # 0.6825
                "vcpu_seconds": "0.683",
                "cost": "0.0916",  # точная сумма 0.0916365, разбивки у точки нет
            },
            {
                "bucket_ts": "2026-10-28T14:00:00.000Z",
                "calls": 0,
                "cold_calls": 0,
                "duration_ms_sum": 0,
                "gb_seconds": "0.000",
                "vcpu_seconds": "0.000",
                "cost": "0.0000",
            },
            {
                "bucket_ts": "2026-10-28T15:00:00.000Z",
                "calls": 1,
                "cold_calls": 0,
                "duration_ms_sum": 100,
                "gb_seconds": "0.025",
                "vcpu_seconds": "0.025",
                "cost": "0.0142",  # 0.014165
            },
        ],
    }


async def test_daily_series_counts_utc_days(api: AsyncClient, data: Data) -> None:
    response = await get(
        api,
        "/v1/usage/timeseries",
        **{"from": "2026-10-27T22:00:00Z", "to": "2026-10-29T02:00:00Z"},
        granularity="day",
    )

    points = response.json()["points"]
    assert [(p["bucket_ts"], p["calls"]) for p in points] == [
        ("2026-10-27T00:00:00.000Z", 0),
        ("2026-10-28T00:00:00.000Z", 5),
        ("2026-10-29T00:00:00.000Z", 0),
    ]


async def test_series_for_one_function(api: AsyncClient, data: Data) -> None:
    response = await get(
        api,
        "/v1/usage/timeseries",
        **{"from": "2026-10-28T13:00:00Z", "to": "2026-10-28T14:00:00Z"},
        granularity="hour",
        function_id=str(data.function_b),
    )

    assert [p["calls"] for p in response.json()["points"]] == [1]


@pytest.mark.parametrize(
    ("params", "field"),
    [
        ({"granularity": "hour", "to": "2026-03-01T00:00:00Z"}, "granularity"),  # 1416 точек
        ({"to": "2026-01-02T00:00:00Z"}, "granularity"),
        ({"granularity": "week", "to": "2026-01-02T00:00:00Z"}, "granularity"),
    ],
)
async def test_series_validation(api: AsyncClient, params: dict[str, str], field: str) -> None:
    response = await get(api, "/v1/usage/timeseries", **{"from": "2026-01-01T00:00:00Z"}, **params)

    assert response.status_code == 422
    assert response.json()["error"]["field"] == field


async def test_daily_series_over_long_period_is_allowed(api: AsyncClient, data: Data) -> None:
    response = await get(
        api,
        "/v1/usage/timeseries",
        **{"from": "2026-01-01T00:00:00Z", "to": "2026-03-01T00:00:00Z"},
        granularity="day",
    )

    assert response.status_code == 200
    assert len(response.json()["points"]) == 59


# --- 3. Топ функций ------------------------------------------------------------------


async def test_top_functions(api: AsyncClient, data: Data) -> None:
    response = await get(
        api,
        "/v1/usage/top-functions",
        **{"from": "2026-10-28T10:00:00Z", "to": "2026-10-28T16:00:00Z"},
        function_id=str(data.function_b),  # не принимается и не фильтрует
    )

    assert response.status_code == 200
    assert response.json() == {
        "items": [
            {
                "function_id": str(data.function_a),
                "name": "resize-image",
                "calls": 4,
                "cold_start_pct": 25.0,
                "cost": "0.0971",  # 0.0970655
            },
            {
                "function_id": str(data.function_b),
                "name": "send-email",
                "calls": 1,
                "cold_start_pct": 100.0,
                "cost": "0.0335",
            },
        ]
    }


async def test_top_functions_limit(api: AsyncClient, data: Data) -> None:
    window = {"from": "2026-10-28T10:00:00Z", "to": "2026-10-28T16:00:00Z"}

    one = await get(api, "/v1/usage/top-functions", **window, limit=1)
    too_many = await get(api, "/v1/usage/top-functions", **window, limit=51)

    assert [item["name"] for item in one.json()["items"]] == ["resize-image"]
    assert too_many.status_code == 422
    assert too_many.json()["error"]["field"] == "limit"


async def test_top_functions_of_empty_period(api: AsyncClient, data: Data) -> None:
    response = await get(
        api,
        "/v1/usage/top-functions",
        **{"from": "2026-09-01T00:00:00Z", "to": "2026-09-02T00:00:00Z"},
    )

    assert response.json() == {"items": []}
