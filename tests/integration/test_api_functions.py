"""Функции (эндпоинты 4, 5, 6) на настоящей БД."""

import re
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine

from faas_billing.catalog.keys import hash_api_key
from faas_billing.domain.models import ReasonCode, Rejection
from faas_billing.storage.tables import functions
from tests.integration.support import (
    BIG_TARIFF,
    create_function,
    create_plan,
    ingest,
    make_event,
    make_message,
)

pytestmark = pytest.mark.integration

TIMESTAMP = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$")
OCT_1 = datetime(2026, 10, 1, tzinfo=UTC)


@pytest.fixture
async def plan_id(engine: AsyncEngine) -> uuid.UUID:
    plan, _ = await create_plan(engine, [(OCT_1, BIG_TARIFF)])
    return plan


async def create(api: AsyncClient, body: dict[str, Any], **headers: str) -> Any:
    return await api.post("/v1/functions", json=body, headers=headers)


# --- 5. POST /v1/functions -----------------------------------------------------------


async def test_create_function(api: AsyncClient, engine: AsyncEngine, plan_id: uuid.UUID) -> None:
    response = await create(api, {"name": "resize-image", "plan_id": str(plan_id)})

    assert response.status_code == 201
    body = response.json()
    assert list(body) == ["id", "name", "mode", "plan", "api_key", "created_at"]
    assert body["name"] == "resize-image"
    assert body["mode"] == "production"
    assert body["plan"] == {"id": str(plan_id), "name": "Standard", "version": 1}
    assert re.fullmatch(r"fb_live_[0-9a-f]{32}", body["api_key"])
    assert TIMESTAMP.match(body["created_at"])
    # В БД только хэш ключа.
    async with engine.connect() as conn:
        stored = await conn.scalar(select(functions.c.api_key_hash))
    assert stored == hash_api_key(body["api_key"])


async def test_mode_production_is_accepted(api: AsyncClient, plan_id: uuid.UUID) -> None:
    response = await create(api, {"name": "a", "plan_id": str(plan_id), "mode": "production"})

    assert response.status_code == 201


async def test_duplicate_name_is_409(api: AsyncClient, plan_id: uuid.UUID) -> None:
    await create(api, {"name": "resize-image", "plan_id": str(plan_id)})

    response = await create(api, {"name": "resize-image", "plan_id": str(plan_id)})

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "conflict"
    assert response.json()["error"]["field"] == "name"


@pytest.mark.parametrize(
    ("body", "field"),
    [
        ({"name": "Resize-Image"}, "name"),
        ({"name": "-resize"}, "name"),
        ({"name": "a" * 64}, "name"),
        ({"name": ""}, "name"),
        ({"plan_id": "00000000-0000-4000-8000-000000000000"}, "plan_id"),
        ({"plan_id": "not-a-uuid"}, "plan_id"),
        ({"mode": "sandbox"}, "mode"),
    ],
)
async def test_create_validation(
    api: AsyncClient, plan_id: uuid.UUID, body: dict[str, str], field: str
) -> None:
    response = await create(api, {"name": "resize-image", "plan_id": str(plan_id)} | body)

    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "validation_error"
    assert error["field"] == field


async def test_missing_fields_are_listed_in_details(api: AsyncClient) -> None:
    response = await create(api, {})

    assert response.status_code == 422
    assert [d["field"] for d in response.json()["error"]["details"]] == ["name", "plan_id"]


async def test_long_actor_header_is_422(api: AsyncClient, plan_id: uuid.UUID) -> None:
    response = await create(api, {"name": "a", "plan_id": str(plan_id)}, **{"X-Actor": "x" * 65})

    assert response.status_code == 422
    assert response.json()["error"]["field"] == "X-Actor"


async def test_plan_without_active_version_has_null_version(
    api: AsyncClient, engine: AsyncEngine
) -> None:
    future, _ = await create_plan(
        engine, [(datetime.now(UTC) + timedelta(days=1), BIG_TARIFF)], name="Future"
    )

    response = await create(api, {"name": "later", "plan_id": str(future)})

    assert response.json()["plan"]["version"] is None


# --- 4. GET /v1/functions ------------------------------------------------------------


async def test_list_is_paginated_newest_first(api: AsyncClient, plan_id: uuid.UUID) -> None:
    created = []
    for i in range(5):
        response = await create(api, {"name": f"fn-{i}", "plan_id": str(plan_id)})
        created.append(response.json()["id"])

    seen: list[str] = []
    cursor = None
    pages = 0
    while True:
        params: dict[str, Any] = {"limit": 2} | ({"cursor": cursor} if cursor else {})
        page = (await api.get("/v1/functions", params=params)).json()
        assert set(page) == {"items", "next_cursor"}
        seen += [item["id"] for item in page["items"]]
        pages += 1
        cursor = page["next_cursor"]
        if cursor is None:
            break

    assert pages == 3
    assert seen == list(reversed(created))


async def test_list_item_shape(api: AsyncClient, plan_id: uuid.UUID) -> None:
    await create(api, {"name": "resize-image", "plan_id": str(plan_id)})

    [item] = (await api.get("/v1/functions")).json()["items"]

    assert list(item) == ["id", "name", "mode", "plan", "created_at"]
    assert item["plan"] == {"id": str(plan_id), "name": "Standard", "version": 1}


@pytest.mark.parametrize(
    ("params", "field"),
    [({"cursor": "garbage!"}, "cursor"), ({"limit": 0}, "limit"), ({"limit": 201}, "limit")],
)
async def test_list_validation(api: AsyncClient, params: dict[str, Any], field: str) -> None:
    response = await api.get("/v1/functions", params=params)

    assert response.status_code == 422
    assert response.json()["error"]["field"] == field


async def test_empty_list(api: AsyncClient) -> None:
    assert (await api.get("/v1/functions")).json() == {"items": [], "next_cursor": None}


# --- 6. GET /v1/functions/{id}/events ------------------------------------------------

T = datetime(2026, 10, 28, 13, 30, 1, 540000, tzinfo=UTC)


@pytest.fixture
async def function_id(engine: AsyncEngine, plan_id: uuid.UUID) -> uuid.UUID:
    function = await create_function(engine, plan_id)
    rejected = Rejection(
        reason_code=ReasonCode.INVALID_FIELD, reason="duration_ms должен быть не меньше 0"
    )
    await ingest(
        engine,
        make_message(
            function,
            plan_id,
            make_event("b02c7e10", T),
            make_event("warm", T - timedelta(minutes=1), init_ms=0, status="error"),
            make_event("old", T - timedelta(days=1)),
            make_event("b02c7e10", T),  # дубль: в списке не появится
            rejected,  # отклонено: тоже нет
        ),
    )
    return function


async def test_events_have_contract_shape(api: AsyncClient, function_id: uuid.UUID) -> None:
    response = await api.get(f"/v1/functions/{function_id}/events", params={"limit": 1})

    assert response.status_code == 200
    body = response.json()
    assert body["items"] == [
        {
            "invocation_id": "b02c7e10",
            "start_ts": "2026-10-28T13:30:01.540Z",
            "duration_ms": 455,
            "init_ms": 320,
            "memory_mb": 512,
            "vcpu": 0.5,
            "cold_start": True,
            "status": "ok",
            "plan_version": 1,
            "cost": "0.0334575000",  # 10 знаков
        }
    ]
    assert body["next_cursor"] is not None


async def test_events_are_newest_first_without_duplicates(
    api: AsyncClient, function_id: uuid.UUID
) -> None:
    items = (await api.get(f"/v1/functions/{function_id}/events")).json()["items"]

    assert [(i["invocation_id"], i["cold_start"], i["status"]) for i in items] == [
        ("b02c7e10", True, "ok"),
        ("warm", False, "error"),
        ("old", True, "ok"),
    ]


async def test_events_pagination(api: AsyncClient, function_id: uuid.UUID) -> None:
    first = (await api.get(f"/v1/functions/{function_id}/events", params={"limit": 2})).json()
    second = (
        await api.get(
            f"/v1/functions/{function_id}/events",
            params={"limit": 2, "cursor": first["next_cursor"]},
        )
    ).json()

    assert [i["invocation_id"] for i in first["items"]] == ["b02c7e10", "warm"]
    assert [i["invocation_id"] for i in second["items"]] == ["old"]
    assert second["next_cursor"] is None


async def test_events_filter_by_start_ts(api: AsyncClient, function_id: uuid.UUID) -> None:
    response = await api.get(
        f"/v1/functions/{function_id}/events",
        params={"from": "2026-10-28T13:00:00Z", "to": "2026-10-28T13:30:01.540Z"},
    )

    assert [i["invocation_id"] for i in response.json()["items"]] == ["warm"]


async def test_events_of_function_without_events(
    api: AsyncClient, engine: AsyncEngine, plan_id: uuid.UUID
) -> None:
    quiet = await create_function(engine, plan_id, name="quiet")

    response = await api.get(f"/v1/functions/{quiet}/events")

    assert response.json() == {"items": [], "next_cursor": None}


@pytest.mark.parametrize("function", ["00000000-0000-4000-8000-000000000000", "not-a-uuid"])
async def test_events_of_unknown_function_is_404(api: AsyncClient, function: str) -> None:
    response = await api.get(f"/v1/functions/{function}/events")

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"


@pytest.mark.parametrize(
    ("params", "field"),
    [
        ({"from": "2026-10-29T00:00:00Z", "to": "2026-10-28T00:00:00Z"}, "to"),
        ({"cursor": "bad"}, "cursor"),
        ({"limit": 500}, "limit"),
    ],
)
async def test_events_validation(
    api: AsyncClient, function_id: uuid.UUID, params: dict[str, Any], field: str
) -> None:
    response = await api.get(f"/v1/functions/{function_id}/events", params=params)

    assert response.status_code == 422
    assert response.json()["error"]["field"] == field
