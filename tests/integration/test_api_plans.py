"""Тарифы (эндпоинты 7–10) на настоящей БД."""

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine

from faas_billing.domain.timeutil import isoformat_ms, parse_iso
from faas_billing.storage.tables import audit_log
from tests.integration.support import BIG_TARIFF, STANDARD_V3, create_plan

pytestmark = pytest.mark.integration

RATES: dict[str, Any] = {
    "price_per_call": "0.0000002",
    "price_per_ms": "0.000000001",
    "price_per_gb_second": "0.0000166",
    "price_per_vcpu_second": "0.000018",
    "rounding_ms": 1,
    "min_duration_ms": 1,
    "cold_start_policy": "as_duration",
    "cold_start_rate_per_second": None,
}


def soon(seconds: float) -> str:
    return isoformat_ms(datetime.now(UTC) + timedelta(seconds=seconds))


async def create_plan_api(api: AsyncClient, name: str = "Standard", **changes: Any) -> Any:
    return await api.post("/v1/plans", json={"name": name} | RATES | changes)


async def audit_rows(engine: AsyncEngine) -> list[tuple[Any, ...]]:
    async with engine.connect() as conn:
        rows = await conn.execute(
            select(audit_log.c.actor, audit_log.c.from_version, audit_log.c.to_version).order_by(
                audit_log.c.id
            )
        )
        return [tuple(row) for row in rows]


# --- 8. POST /v1/plans ---------------------------------------------------------------


async def test_create_plan(api: AsyncClient, engine: AsyncEngine) -> None:
    before = datetime.now(UTC) - timedelta(seconds=1)

    response = await api.post(
        "/v1/plans", json={"name": "Standard"} | RATES, headers={"X-Actor": "ops-anna"}
    )

    assert response.status_code == 201
    body = response.json()
    assert list(body) == ["id", "name", "version"]
    version = body["version"]
    assert list(version) == [
        "version",
        "status",
        "valid_from",
        "price_per_call",
        "price_per_ms",
        "price_per_gb_second",
        "price_per_vcpu_second",
        "rounding_ms",
        "min_duration_ms",
        "cold_start_policy",
        "cold_start_rate_per_second",
        "created_at",
        "created_by",
    ]
    assert version["version"] == 1
    assert version["status"] == "active"  # по умолчанию действует с «сейчас»
    assert before <= parse_iso(version["valid_from"]) <= datetime.now(UTC) + timedelta(seconds=1)
    # Ставки — как введены, без дополнения нулями.
    assert {k: version[k] for k in RATES} == RATES
    assert version["created_by"] == "ops-anna"
    assert await audit_rows(engine) == [("ops-anna", None, 1)]


async def test_rates_are_returned_as_entered(api: AsyncClient) -> None:
    response = await create_plan_api(api, price_per_call="0.0010", price_per_ms="0")

    version = response.json()["version"]
    assert (version["price_per_call"], version["price_per_ms"]) == ("0.0010", "0")


async def test_default_actor_is_operator(api: AsyncClient, engine: AsyncEngine) -> None:
    response = await create_plan_api(api)

    assert response.json()["version"]["created_by"] == "operator"
    assert await audit_rows(engine) == [("operator", None, 1)]


async def test_first_version_may_start_in_the_past_or_future(api: AsyncClient) -> None:
    past = await create_plan_api(api, "Past", valid_from="2026-01-01T00:00:00Z")
    future = await create_plan_api(api, "Future", valid_from=soon(3600))

    assert past.json()["version"]["status"] == "active"
    assert past.json()["version"]["valid_from"] == "2026-01-01T00:00:00.000Z"
    assert future.json()["version"]["status"] == "scheduled"


async def test_separate_rate_policy(api: AsyncClient) -> None:
    response = await create_plan_api(
        api, cold_start_policy="separate_rate", cold_start_rate_per_second="0.00005"
    )

    assert response.status_code == 201
    assert response.json()["version"]["cold_start_rate_per_second"] == "0.00005"


async def test_duplicate_plan_name_is_409(api: AsyncClient) -> None:
    await create_plan_api(api)

    response = await create_plan_api(api)

    assert response.status_code == 409
    assert response.json()["error"]["field"] == "name"


@pytest.mark.parametrize(
    ("changes", "field"),
    [
        ({"price_per_call": 0.0000002}, "price_per_call"),  # число, а не строка
        ({"price_per_call": "-0.1"}, "price_per_call"),
        ({"price_per_ms": "0.00000000001"}, "price_per_ms"),  # 11 знаков
        ({"price_per_gb_second": "1e-7"}, "price_per_gb_second"),
        ({"rounding_ms": 0}, "rounding_ms"),
        ({"rounding_ms": 1001}, "rounding_ms"),
        ({"min_duration_ms": 60001}, "min_duration_ms"),
        ({"cold_start_policy": "always"}, "cold_start_policy"),
        ({"cold_start_policy": "separate_rate"}, "cold_start_rate_per_second"),
        ({"cold_start_rate_per_second": "0.1"}, "cold_start_rate_per_second"),
        ({"name": ""}, "name"),
        ({"name": "x" * 65}, "name"),
        ({"valid_from": "2026-01-01T00:00:00"}, "valid_from"),
    ],
)
async def test_create_plan_validation(
    api: AsyncClient, changes: dict[str, Any], field: str
) -> None:
    response = await create_plan_api(api, **changes)

    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "validation_error"
    assert error["field"] == field


async def test_all_errors_are_in_details(api: AsyncClient) -> None:
    response = await create_plan_api(api, price_per_call="-1", rounding_ms=0, name="")

    fields = {d["field"] for d in response.json()["error"]["details"]}
    assert fields == {"price_per_call", "rounding_ms", "name"}


# --- 7. GET /v1/plans и 9. GET /v1/plans/{id}/versions -------------------------------


async def test_list_plans(api: AsyncClient, engine: AsyncEngine) -> None:
    now = datetime.now(UTC)
    standard, _ = await create_plan(
        engine,
        [(now - timedelta(days=60), STANDARD_V3), (now - timedelta(days=30), BIG_TARIFF),
         (now + timedelta(days=2), STANDARD_V3)],
    )  # fmt: skip
    await create_plan(engine, [(now + timedelta(days=1), STANDARD_V3)], name="Beta")

    response = await api.get("/v1/plans")

    assert response.status_code == 200
    items = response.json()["items"]
    assert [item["name"] for item in items] == ["Beta", "Standard"]
    beta, std = items
    assert beta["current_version"] is None
    assert beta["scheduled_version"]["version"] == 1
    assert std["id"] == str(standard)
    assert std["current_version"]["version"] == 2
    assert std["scheduled_version"]["version"] == 3
    assert list(std) == ["id", "name", "current_version", "scheduled_version", "created_at"]
    assert list(std["current_version"]) == ["version", "valid_from"]


async def test_versions_newest_first_with_statuses(api: AsyncClient, engine: AsyncEngine) -> None:
    now = datetime.now(UTC)
    plan_id, _ = await create_plan(
        engine,
        [(now - timedelta(days=60), STANDARD_V3), (now - timedelta(days=30), BIG_TARIFF),
         (now + timedelta(days=2), STANDARD_V3)],
    )  # fmt: skip

    response = await api.get(f"/v1/plans/{plan_id}/versions")

    assert response.status_code == 200
    items = response.json()["items"]
    assert [(v["version"], v["status"]) for v in items] == [
        (3, "scheduled"),
        (2, "active"),
        (1, "archived"),
    ]
    assert items[1]["price_per_call"] == "0.0123"


@pytest.mark.parametrize("plan", ["00000000-0000-4000-8000-000000000000", "nope"])
async def test_versions_of_unknown_plan_is_404(api: AsyncClient, plan: str) -> None:
    response = await api.get(f"/v1/plans/{plan}/versions")

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"


# --- 10. POST /v1/plans/{id}/versions ------------------------------------------------


@pytest.fixture
async def plan_id(api: AsyncClient) -> str:
    response = await create_plan_api(api, valid_from="2026-01-01T00:00:00Z")
    plan: str = response.json()["id"]
    return plan


async def add_version(api: AsyncClient, plan: str, **changes: Any) -> Any:
    return await api.post(f"/v1/plans/{plan}/versions", json=RATES | changes)


async def test_new_version_defaults_to_now_plus_60_seconds(
    api: AsyncClient, engine: AsyncEngine, plan_id: str
) -> None:
    before = datetime.now(UTC)

    response = await api.post(
        f"/v1/plans/{plan_id}/versions", json=RATES, headers={"X-Actor": "ops-anna"}
    )

    assert response.status_code == 201
    body = response.json()
    assert (body["version"], body["status"], body["created_by"]) == (2, "scheduled", "ops-anna")
    valid_from = parse_iso(body["valid_from"])
    assert before + timedelta(seconds=59) <= valid_from <= datetime.now(UTC) + timedelta(seconds=61)
    assert await audit_rows(engine) == [("operator", None, 1), ("ops-anna", 1, 2)]


async def test_version_sooner_than_60_seconds_is_422(api: AsyncClient, plan_id: str) -> None:
    response = await add_version(api, plan_id, valid_from=soon(30))

    assert response.status_code == 422
    error = response.json()["error"]
    assert error["field"] == "valid_from"
    assert error["message"] == "valid_from должен быть не раньше чем через 60 секунд"


async def test_version_in_the_past_is_422(api: AsyncClient, plan_id: str) -> None:
    response = await add_version(api, plan_id, valid_from="2026-02-01T00:00:00Z")

    assert response.status_code == 422
    assert response.json()["error"]["field"] == "valid_from"


async def test_version_must_be_after_scheduled_one(api: AsyncClient, plan_id: str) -> None:
    first = await add_version(api, plan_id, valid_from=soon(300))
    earlier = await add_version(api, plan_id, valid_from=soon(120))
    default = await add_version(api, plan_id)  # «сейчас + 60 с» раньше запланированной
    later = await add_version(api, plan_id, valid_from=soon(600))

    assert first.status_code == 201
    assert earlier.status_code == 422
    assert "позже valid_from предыдущей версии" in earlier.json()["error"]["message"]
    assert default.status_code == 422
    assert later.status_code == 201
    assert later.json()["version"] == 3


@pytest.mark.parametrize("plan", ["00000000-0000-4000-8000-000000000000", "nope"])
async def test_version_of_unknown_plan_is_404(api: AsyncClient, plan: str) -> None:
    response = await add_version(api, plan, valid_from=soon(300))

    assert response.status_code == 404


async def test_version_validation(api: AsyncClient, plan_id: str) -> None:
    response = await add_version(api, plan_id, price_per_vcpu_second="abc")

    assert response.status_code == 422
    assert response.json()["error"]["field"] == "price_per_vcpu_second"


async def test_concurrent_versions_get_distinct_numbers(api: AsyncClient, plan_id: str) -> None:
    """Строка плана блокируется: одновременные запросы не получат один номер версии."""
    responses = await asyncio.gather(
        *(add_version(api, plan_id, valid_from=soon(300 + 60 * i)) for i in range(5))
    )

    assert {r.status_code for r in responses} <= {201, 422}
    created = sorted(r.json()["version"] for r in responses if r.status_code == 201)
    assert created
    assert created == list(range(2, 2 + len(created)))
    versions = (await api.get(f"/v1/plans/{plan_id}/versions")).json()["items"]
    assert len(versions) == 1 + len(created)
