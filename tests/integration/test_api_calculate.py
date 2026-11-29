"""Калькулятор (эндпоинт 12). БД не нужна, но тест идёт через то же приложение."""

from typing import Any

import pytest
from httpx import AsyncClient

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
CONTRACT_REQUEST: dict[str, Any] = {
    "rates": RATES,
    "calls": 1_000_000,
    "duration_ms": 100,
    "memory_mb": 256,
    "vcpu": 0.25,
    "cold_calls": 0,
    "init_ms": 0,
}


async def calculate(api: AsyncClient, body: dict[str, Any]) -> Any:
    return await api.post("/v1/plans/calculate", json=body)


async def test_contract_example(api: AsyncClient) -> None:
    response = await calculate(api, CONTRACT_REQUEST)

    assert response.status_code == 200
    assert response.json() == {
        "cost_total": "1.1650",
        "cost_per_call": "0.0000011650",
        "cost_breakdown": {
            "calls": "0.2000",
            "duration": "0.1000",
            "memory": "0.4150",
            "cpu": "0.4500",
            "cold_start": "0.0000",
        },
    }


async def test_optional_fields_default_to_zero(api: AsyncClient) -> None:
    body = {k: v for k, v in CONTRACT_REQUEST.items() if k not in {"cold_calls", "init_ms"}}

    response = await calculate(api, body)

    assert response.json()["cost_total"] == "1.1650"


async def test_cold_calls_add_cold_start_part(api: AsyncClient) -> None:
    response = await calculate(api, CONTRACT_REQUEST | {"cold_calls": 100_000, "init_ms": 300})

    breakdown = response.json()["cost_breakdown"]
    # 100 000 · (300 · 0.000000001 + 0.3 · (0.25 · 0.0000166 + 0.25 · 0.000018))
    #   = 100 000 · (0.0000003 + 0.000002595) = 0.2895
    assert breakdown["cold_start"] == "0.2895"
    assert response.json()["cost_total"] == "1.4545"
    assert response.json()["cost_per_call"] == "0.0000011650"  # тёплый вызов


@pytest.mark.parametrize(
    ("changes", "field"),
    [
        ({"rates": RATES | {"price_per_call": "-1"}}, "rates.price_per_call"),
        ({"rates": {k: v for k, v in RATES.items() if k != "price_per_ms"}}, "rates.price_per_ms"),
        (
            {"rates": RATES | {"cold_start_policy": "separate_rate"}},
            "rates.cold_start_rate_per_second",
        ),
        ({"calls": 0}, "calls"),
        ({"calls": 10**12 + 1}, "calls"),
        ({"calls": "1000"}, "calls"),
        ({"cold_calls": 1_000_001}, "cold_calls"),
        ({"duration_ms": 900_001}, "duration_ms"),
        ({"memory_mb": 0}, "memory_mb"),
        ({"vcpu": 0.1234}, "vcpu"),
        ({"init_ms": 60_001}, "init_ms"),
    ],
)
async def test_validation(api: AsyncClient, changes: dict[str, Any], field: str) -> None:
    response = await calculate(api, CONTRACT_REQUEST | changes)

    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "validation_error"
    assert error["field"] == field
