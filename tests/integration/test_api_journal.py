"""Журнал приёма (эндпоинт 15) и журнал аудита (эндпоинт 16)."""

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncEngine

from faas_billing.domain.models import ReasonCode, Rejection
from tests.integration.support import (
    BIG_TARIFF,
    create_function,
    create_plan,
    ingest,
    make_event,
    make_message,
)

pytestmark = pytest.mark.integration

T1 = datetime(2026, 10, 28, 13, 30, 1, 900000, tzinfo=UTC)
T2 = T1 + timedelta(seconds=1)
T3 = T1 + timedelta(seconds=2)
START = datetime(2026, 10, 28, 13, 29, 58, 120000, tzinfo=UTC)


@dataclass
class Data:
    a: uuid.UUID
    b: uuid.UUID


@pytest.fixture
async def data(engine: AsyncEngine) -> Data:
    plan_id, _ = await create_plan(engine, [(datetime(2026, 10, 1, tzinfo=UTC), BIG_TARIFF)])
    a = await create_function(engine, plan_id, name="resize-image")
    b = await create_function(engine, plan_id, name="send-email")
    invalid = Rejection(
        reason_code=ReasonCode.INVALID_FIELD, reason="duration_ms должен быть не меньше 0"
    )
    await ingest(
        engine,
        make_message(a, plan_id, make_event("a91f3c05", START), invalid, received_at=T1),
        make_message(b, plan_id, make_event("c7d04b22", START), received_at=T2),
        make_message(a, plan_id, make_event("a91f3c05", START), received_at=T3),
    )
    return Data(a, b)


async def journal(api: AsyncClient, **params: Any) -> Any:
    response = await api.get("/v1/events", params=params)
    assert response.status_code == 200, response.text
    return response.json()


# --- 15. GET /v1/events --------------------------------------------------------------


async def test_journal_newest_first_with_contract_fields(api: AsyncClient, data: Data) -> None:
    body = await journal(api)

    assert body["next_cursor"] is None
    assert body["items"] == [
        {
            "received_at": "2026-10-28T13:30:03.900Z",
            "invocation_id": "a91f3c05",
            "function_id": str(data.a),
            "function_name": "resize-image",
            "start_ts": "2026-10-28T13:29:58.120Z",
            "status": "duplicate",
            "reason_code": "duplicate",
            "reason": "повтор invocation_id",
        },
        {
            "received_at": "2026-10-28T13:30:02.900Z",
            "invocation_id": "c7d04b22",
            "function_id": str(data.b),
            "function_name": "send-email",
            "start_ts": "2026-10-28T13:29:58.120Z",
            "status": "accepted",
            "reason_code": None,
            "reason": None,
        },
        # Одно время приёма: порядок по id, от новых к старым.
        {
            "received_at": "2026-10-28T13:30:01.900Z",
            "invocation_id": None,
            "function_id": str(data.a),
            "function_name": "resize-image",
            "start_ts": None,
            "status": "rejected",
            "reason_code": "invalid_field",
            "reason": "duration_ms должен быть не меньше 0",
        },
        {
            "received_at": "2026-10-28T13:30:01.900Z",
            "invocation_id": "a91f3c05",
            "function_id": str(data.a),
            "function_name": "resize-image",
            "start_ts": "2026-10-28T13:29:58.120Z",
            "status": "accepted",
            "reason_code": None,
            "reason": None,
        },
    ]


@pytest.mark.parametrize(
    ("params", "expected"),
    [
        ({"status": "duplicate"}, ["duplicate"]),
        ({"status": "rejected"}, ["rejected"]),
        ({"invocation_id": "a91f3c05"}, ["duplicate", "accepted"]),
        ({"from": "2026-10-28T13:30:02Z"}, ["duplicate", "accepted"]),
        ({"to": "2026-10-28T13:30:02.900Z"}, ["rejected", "accepted"]),
    ],
)
async def test_journal_filters(
    api: AsyncClient, data: Data, params: dict[str, str], expected: list[str]
) -> None:
    body = await journal(api, **params)

    assert [item["status"] for item in body["items"]] == expected


async def test_journal_filter_by_function(api: AsyncClient, data: Data) -> None:
    body = await journal(api, function_id=str(data.b))

    assert [item["invocation_id"] for item in body["items"]] == ["c7d04b22"]


@pytest.mark.parametrize("function_id", ["00000000-0000-4000-8000-000000000000", "nope"])
async def test_journal_unknown_function_gives_empty_list(
    api: AsyncClient, data: Data, function_id: str
) -> None:
    assert await journal(api, function_id=function_id) == {"items": [], "next_cursor": None}


async def test_journal_pagination(api: AsyncClient, data: Data) -> None:
    seen: list[tuple[str, str | None]] = []
    cursor = None
    while True:
        body = await journal(api, limit=1, **({"cursor": cursor} if cursor else {}))
        seen += [(item["status"], item["invocation_id"]) for item in body["items"]]
        cursor = body["next_cursor"]
        if cursor is None:
            break

    assert seen == [
        ("duplicate", "a91f3c05"),
        ("accepted", "c7d04b22"),
        ("rejected", None),
        ("accepted", "a91f3c05"),
    ]


@pytest.mark.parametrize(
    ("params", "field"),
    [({"status": "lost"}, "status"), ({"cursor": "x"}, "cursor"), ({"limit": 0}, "limit")],
)
async def test_journal_validation(api: AsyncClient, params: dict[str, Any], field: str) -> None:
    response = await api.get("/v1/events", params=params)

    assert response.status_code == 422
    assert response.json()["error"]["field"] == field


# --- 16. GET /v1/audit-log -----------------------------------------------------------

RATES: dict[str, Any] = {
    "price_per_call": "0.0000002",
    "price_per_ms": "0.000000001",
    "price_per_gb_second": "0.0000166",
    "price_per_vcpu_second": "0.000018",
    "rounding_ms": 1,
    "min_duration_ms": 1,
    "cold_start_policy": "free",
}


async def test_audit_log_records_version_changes(api: AsyncClient) -> None:
    plan = (
        await api.post(
            "/v1/plans",
            json={"name": "Standard", "valid_from": "2026-01-01T00:00:00Z"} | RATES,
            headers={"X-Actor": "ops-anna"},
        )
    ).json()
    await api.post(f"/v1/plans/{plan['id']}/versions", json=RATES)

    response = await api.get("/v1/audit-log")

    assert response.status_code == 200
    body = response.json()
    assert body["next_cursor"] is None
    items = body["items"]
    assert [(i["actor"], i["action"], i["from_version"], i["to_version"]) for i in items] == [
        ("operator", "plan_version_created", 1, 2),
        ("ops-anna", "plan_version_created", None, 1),
    ]
    assert items[0]["plan"] == {"id": plan["id"], "name": "Standard"}
    assert list(items[0]) == ["ts", "actor", "action", "plan", "from_version", "to_version"]


async def test_audit_log_pagination_and_period(api: AsyncClient) -> None:
    for name in ("A", "B", "C"):
        await api.post("/v1/plans", json={"name": name} | RATES)

    first = (await api.get("/v1/audit-log", params={"limit": 2})).json()
    second = (
        await api.get("/v1/audit-log", params={"limit": 2, "cursor": first["next_cursor"]})
    ).json()
    future = (await api.get("/v1/audit-log", params={"from": "2099-01-01T00:00:00Z"})).json()

    assert [i["plan"]["name"] for i in first["items"]] == ["C", "B"]
    assert [i["plan"]["name"] for i in second["items"]] == ["A"]
    assert second["next_cursor"] is None
    assert future == {"items": [], "next_cursor": None}


async def test_audit_log_validation(api: AsyncClient) -> None:
    response = await api.get(
        "/v1/audit-log", params={"from": "2026-10-02T00:00:00Z", "to": "2026-10-01T00:00:00Z"}
    )

    assert response.status_code == 422
    assert response.json()["error"]["field"] == "to"
