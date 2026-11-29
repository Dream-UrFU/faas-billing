"""Единый формат ошибок. Для проверки к приложению подключается тестовый роутер."""

from decimal import Decimal
from typing import Annotated

import pytest
from fastapi import APIRouter, Body, FastAPI, Header, Query
from httpx import AsyncClient
from pydantic import BaseModel, Field
from sqlalchemy.exc import OperationalError

from faas_billing.api.routing import DecimalJSONRoute, parse_json
from faas_billing.domain.errors import (
    BadRequestError,
    ConflictError,
    DomainError,
    NotFoundError,
    PayloadTooLargeError,
    UnauthorizedError,
    UnavailableError,
    ValidationFailedError,
)


class RatesIn(BaseModel):
    price_per_call: str
    rounding_ms: int = Field(ge=1, le=1000, strict=True)


class ItemIn(BaseModel):
    duration_ms: int = Field(ge=0, le=900_000, strict=True)


class PayloadIn(BaseModel):
    rates: RatesIn
    events: list[ItemIn]


DOMAIN_ERRORS: dict[str, DomainError] = {
    "bad-request": BadRequestError("Нет массива events", field="events"),
    "unauthorized": UnauthorizedError("Нет или неверный ключ функции"),
    "too-large": PayloadTooLargeError("Больше 500 событий в запросе"),
    "not-found": NotFoundError("Функция не найдена"),
    "conflict": ConflictError("Имя занято", field="name"),
    "rule": ValidationFailedError(
        "valid_from должен быть не раньше чем через 60 секунд", field="valid_from"
    ),
    "unavailable": UnavailableError("Очередь недоступна"),
}

router = APIRouter(route_class=DecimalJSONRoute, prefix="/test")


@router.post("/payload")
async def payload(body: PayloadIn) -> dict[str, int]:
    return {"events": len(body.events)}


@router.post("/raw")
async def raw(body: Annotated[dict[str, object], Body()]) -> dict[str, str]:
    return {key: type(value).__name__ for key, value in body.items()}


@router.get("/query")
async def query(limit: Annotated[int, Query(ge=1, le=200)] = 50) -> dict[str, int]:
    return {"limit": limit}


@router.get("/header")
async def header(x_actor: Annotated[str | None, Header(max_length=64)] = None) -> dict[str, str]:
    return {"actor": x_actor or "operator"}


@router.get("/domain/{name}")
async def domain_error(name: str) -> None:
    raise DOMAIN_ERRORS[name]


@router.get("/os-error")
async def os_error() -> None:
    raise ConnectionRefusedError("connection refused")


@router.get("/db-error")
async def db_error() -> None:
    raise OperationalError("SELECT 1", {}, Exception("server closed the connection"))


@router.get("/boom")
async def boom() -> None:
    raise RuntimeError("boom")


@pytest.fixture
def app(app: FastAPI) -> FastAPI:
    app.include_router(router)
    return app


def assert_error(body: dict[str, object], code: str) -> dict[str, object]:
    assert set(body) == {"error"}
    error = body["error"]
    assert isinstance(error, dict)
    assert error["code"] == code
    assert isinstance(error["message"], str)
    assert error["message"]
    assert "field" in error
    if code != "validation_error":
        assert "details" not in error
    return error


async def test_unknown_path_is_404(client: AsyncClient) -> None:
    response = await client.get("/v1/nothing-here")

    assert response.status_code == 404
    error = assert_error(response.json(), "not_found")
    assert error["field"] is None


async def test_wrong_method_is_405(client: AsyncClient) -> None:
    response = await client.post("/healthz")

    assert response.status_code == 405
    assert_error(response.json(), "method_not_allowed")


@pytest.mark.parametrize("content", [b'{"rates": ', b"not json", b'{"x": NaN}', b"\xff\xfe"])
async def test_unparseable_body_is_400(client: AsyncClient, content: bytes) -> None:
    response = await client.post(
        "/test/payload", content=content, headers={"Content-Type": "application/json"}
    )

    assert response.status_code == 400
    assert_error(response.json(), "bad_request")


async def test_validation_error_lists_all_fields(client: AsyncClient) -> None:
    response = await client.post(
        "/test/payload",
        json={
            "rates": {"rounding_ms": "5"},
            "events": [{"duration_ms": 10}, {"duration_ms": -1}],
        },
    )

    assert response.status_code == 422
    error = assert_error(response.json(), "validation_error")
    details = error["details"]
    assert isinstance(details, list)
    assert [item["field"] for item in details] == [
        "rates.price_per_call",
        "rates.rounding_ms",
        "events[1].duration_ms",
    ]
    assert error["field"] == details[0]["field"]
    assert error["message"] == details[0]["message"]
    messages = {item["field"]: item["message"] for item in details}
    assert messages["rates.price_per_call"] == "rates.price_per_call обязателен"
    assert messages["rates.rounding_ms"] == "rates.rounding_ms должен быть целым числом"
    assert messages["events[1].duration_ms"] == "events[1].duration_ms должен быть не меньше 0"


async def test_query_parameter_error(client: AsyncClient) -> None:
    response = await client.get("/test/query", params={"limit": 500})

    assert response.status_code == 422
    error = assert_error(response.json(), "validation_error")
    assert error["field"] == "limit"
    assert error["message"] == "limit должен быть не больше 200"


async def test_header_error_uses_header_name(client: AsyncClient) -> None:
    response = await client.get("/test/header", headers={"X-Actor": "a" * 65})

    assert response.status_code == 422
    error = assert_error(response.json(), "validation_error")
    assert error["field"] == "X-Actor"


async def test_json_numbers_never_become_float(client: AsyncClient) -> None:
    response = await client.post(
        "/test/raw",
        content=b'{"vcpu": 0.5, "price": 1e-7, "calls": 3}',
        headers={"Content-Type": "application/json"},
    )

    assert response.status_code == 200
    assert response.json() == {"vcpu": "Decimal", "price": "Decimal", "calls": "int"}


def test_parse_json_keeps_decimal_text() -> None:
    assert parse_json(b'{"v": 0.1, "w": 0.000000001}') == {
        "v": Decimal("0.1"),
        "w": Decimal("0.000000001"),
    }


@pytest.mark.parametrize(
    ("name", "status", "code", "field"),
    [
        ("bad-request", 400, "bad_request", "events"),
        ("unauthorized", 401, "unauthorized", None),
        ("too-large", 413, "payload_too_large", None),
        ("not-found", 404, "not_found", None),
        ("conflict", 409, "conflict", "name"),
        ("unavailable", 503, "unavailable", None),
    ],
)
async def test_domain_errors(
    client: AsyncClient, name: str, status: int, code: str, field: str | None
) -> None:
    response = await client.get(f"/test/domain/{name}")

    assert response.status_code == status
    error = assert_error(response.json(), code)
    assert error["field"] == field
    assert error["message"] == DOMAIN_ERRORS[name].message


async def test_unauthorized_has_bearer_challenge(client: AsyncClient) -> None:
    response = await client.get("/test/domain/unauthorized")

    assert response.headers["WWW-Authenticate"] == "Bearer"


async def test_business_rule_error_has_details(client: AsyncClient) -> None:
    response = await client.get("/test/domain/rule")

    assert response.status_code == 422
    error = assert_error(response.json(), "validation_error")
    message = "valid_from должен быть не раньше чем через 60 секунд"
    assert error["field"] == "valid_from"
    assert error["message"] == message
    assert error["details"] == [{"field": "valid_from", "message": message}]


@pytest.mark.parametrize("path", ["/test/os-error", "/test/db-error"])
async def test_dependency_failure_is_503(client: AsyncClient, path: str) -> None:
    response = await client.get(path)

    assert response.status_code == 503
    assert_error(response.json(), "unavailable")


async def test_unexpected_error_is_500_without_internals(client: AsyncClient) -> None:
    response = await client.get("/test/boom")

    assert response.status_code == 500
    error = assert_error(response.json(), "internal_error")
    assert "boom" not in str(error["message"])
