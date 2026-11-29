"""Счёт (эндпоинт 13) и аудит строки (эндпоинт 14) на настоящей БД.

Данные за октябрь 2026:
  план Alpha, версия 1 (STANDARD_V3): функция alpha-fn, событие 5 октября;
  план Standard, версия 1 с 1 октября (BIG_TARIFF, as_duration): холодное e1 и тёплое e2;
  план Standard, версия 2 с 15 октября (separate_rate, 0.05 за секунду): холодное e3 и тёплое e4;
  в ноябре ещё одно событие Standard v2, в октябрьский счёт оно не входит.
  Повтор e1 и конфликтный e2 дают две строки duplicate в журнале.
"""

import hashlib
import uuid
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncEngine

from faas_billing.domain.models import EventData
from faas_billing.domain.timeutil import utc_now
from faas_billing.pricing import ColdStartPolicy
from faas_billing.reports.invoice import event_hash_line
from tests.integration.support import (
    BIG_TARIFF,
    STANDARD_V3,
    create_function,
    create_plan,
    ingest,
    make_event,
    make_message,
)

pytestmark = pytest.mark.integration

SEPARATE = replace(
    BIG_TARIFF,
    cold_start_policy=ColdStartPolicy.SEPARATE_RATE,
    cold_start_rate_per_second=Decimal("0.05"),
)


def oct_(day: int, hour: int = 10) -> datetime:
    return datetime(2026, 10, day, hour, tzinfo=UTC)


@dataclass
class Data:
    standard: uuid.UUID
    alpha: uuid.UUID
    function: uuid.UUID
    v1_events: list[EventData]


@pytest.fixture
async def data(engine: AsyncEngine) -> Data:
    standard, _ = await create_plan(engine, [(oct_(1, 0), BIG_TARIFF), (oct_(15, 0), SEPARATE)])
    alpha, _ = await create_plan(engine, [(oct_(1, 0), STANDARD_V3)], name="Alpha")
    function = await create_function(engine, standard, name="resize-image")
    alpha_fn = await create_function(engine, alpha, name="alpha-fn")
    e1 = make_event("e1", oct_(10, 10))
    e2 = make_event("e2", oct_(10, 11), init_ms=0)
    await ingest(
        engine,
        make_message(function, standard, e1, e2),
        make_message(alpha_fn, alpha, make_event("e5", oct_(5))),
    )
    await ingest(
        engine,
        make_message(
            function,
            standard,
            make_event("e3", oct_(20)),
            make_event("e4", oct_(21), init_ms=0),
            make_event("e6", datetime(2026, 11, 2, tzinfo=UTC)),
            e1,  # повтор: duplicate
            replace(e2, duration_ms=1),  # тот же id, другие данные: conflict
        ),
    )
    return Data(standard, alpha, function, [e1, e2])


async def invoice(api: AsyncClient, period: str = "2026-10") -> Any:
    response = await api.get(f"/v1/invoices/{period}")
    assert response.status_code == 200, response.text
    return response.json()


def lines_by_id(body: Any) -> dict[str, Any]:
    return {line["id"]: line for line in body["lines"]}


# --- 13. Счёт ------------------------------------------------------------------------


async def test_invoice_lines_by_version_and_type(api: AsyncClient, data: Data) -> None:
    body = await invoice(api)

    assert (body["id"], body["period"], body["status"], body["currency"]) == (
        "2026-10",
        "2026-10",
        "closed",
        "RUB",
    )
    # Порядок: план (по имени), версия, тип.
    assert [
        (line["plan"]["name"], line["plan_version"], line["type"]) for line in body["lines"]
    ] == [
        (plan, version, kind)
        for plan, version in (("Alpha", 1), ("Standard", 1), ("Standard", 2))
        for kind in ("calls", "duration", "memory", "cpu", "cold_start")
    ]
    assert body["updated_at"] is not None


async def test_invoice_line_values(api: AsyncClient, data: Data) -> None:
    lines = lines_by_id(await invoice(api))
    prefix = f"{data.standard}-v1"

    def line(kind: str) -> Any:
        return lines[f"{prefix}-{kind}"]

    assert line("calls") == {
        "id": f"{prefix}-calls",
        "type": "calls",
        "plan": {"id": str(data.standard), "name": "Standard"},
        "plan_version": 1,
        "quantity": "2",
        "unit": "call",
        "rate": "0.0123",
        "amount": "0.0246",
    }
    assert (line("duration")["quantity"], line("duration")["unit"], line("duration")["amount"]) == (
        "910",
        "ms",
        "0.0091",
    )
    assert (line("memory")["quantity"], line("memory")["unit"], line("memory")["amount"]) == (
        "0.455",
        "gb_second",
        "0.0076",  # 2 · 0.0037765
    )
    assert (line("cpu")["quantity"], line("cpu")["unit"], line("cpu")["amount"]) == (
        "0.455",
        "vcpu_second",
        "0.0082",  # 2 · 0.004095
    )
    # as_duration: ставки у строки cold_start нет, количество — холодные вызовы.
    assert (line("cold_start")["quantity"], line("cold_start")["unit"]) == ("1", "cold_call")
    assert line("cold_start")["rate"] is None
    assert line("cold_start")["amount"] == "0.0087"  # 0.008736


async def test_separate_rate_cold_start_line(api: AsyncClient, data: Data) -> None:
    line = lines_by_id(await invoice(api))[f"{data.standard}-v2-cold_start"]

    assert (line["quantity"], line["unit"], line["rate"], line["amount"]) == (
        "0.320",  # секунды инициализации
        "init_second",
        "0.05",
        "0.0160",  # 0.32 · 0.05
    )


async def test_invoice_total_is_sum_of_lines(api: AsyncClient, data: Data) -> None:
    body = await invoice(api)

    assert Decimal(body["total"]) == sum(Decimal(line["amount"]) for line in body["lines"])
    assert len(body["total"].split(".")[1]) == 4


async def test_month_without_events(api: AsyncClient, data: Data) -> None:
    body = await invoice(api, "2026-09")

    assert body["lines"] == []
    assert body["total"] == "0.0000"
    assert body["updated_at"] is None


async def test_current_month(api: AsyncClient, data: Data) -> None:
    body = await invoice(api, "current")

    now = utc_now()
    assert body["id"] == body["period"] == f"{now.year:04d}-{now.month:02d}"
    assert body["status"] == "open"


@pytest.mark.parametrize("period", ["2026-13", "october", "2026-1", "2099-01"])
async def test_bad_period_is_422(api: AsyncClient, period: str) -> None:
    response = await api.get(f"/v1/invoices/{period}")

    assert response.status_code == 422
    assert response.json()["error"]["field"] == "period"


# --- 14. Аудит строки ----------------------------------------------------------------


async def audit(api: AsyncClient, line: str, period: str = "2026-10") -> Any:
    return await api.get(f"/v1/invoices/{period}/lines/{line}/audit")


async def test_audit_of_memory_line(api: AsyncClient, data: Data) -> None:
    line = f"{data.standard}-v1-memory"

    response = await audit(api, line)

    assert response.status_code == 200
    body = response.json()
    expected_hash = hashlib.sha256(
        b"".join(event_hash_line(data.function, e) for e in data.v1_events)
    ).hexdigest()
    assert body == {
        "line_id": line,
        "type": "memory",
        "formula": "sum(max(min_duration_ms, round_up(duration_ms, rounding_ms)) / 1000 "
        "* memory_mb / 1024) * price_per_gb_second",
        "plan": {"id": str(data.standard), "name": "Standard", "version": 1},
        "rate": "0.0166",
        "params": {"rounding_ms": 1, "min_duration_ms": 1, "cold_start_policy": "as_duration"},
        "events_count": 2,
        "duplicates_dropped": 2,
        "events_hash": expected_hash,
        "intermediate": {"billable_ms_sum": 910, "gb_seconds": "0.455"},
        "amount": "0.0076",
    }


@pytest.mark.parametrize(
    ("kind", "count", "intermediate"),
    [
        ("calls", 2, {"calls": 2}),
        ("duration", 2, {"billable_ms_sum": 910}),
        ("cpu", 2, {"billable_ms_sum": 910, "vcpu_seconds": "0.455"}),
        ("cold_start", 1, {"cold_calls": 1, "init_billable_ms_sum": 320}),
    ],
)
async def test_audit_intermediate_by_type(
    api: AsyncClient, data: Data, kind: str, count: int, intermediate: dict[str, Any]
) -> None:
    body = (await audit(api, f"{data.standard}-v1-{kind}")).json()

    assert body["events_count"] == count
    assert body["intermediate"] == intermediate


async def test_audit_amount_matches_invoice_for_every_line(api: AsyncClient, data: Data) -> None:
    """Пересчёт по сырым событиям совпадает с суммой строки, посчитанной по агрегату."""
    for line in (await invoice(api))["lines"]:
        body = (await audit(api, line["id"])).json()
        assert body["amount"] == line["amount"], line["id"]
        assert body["rate"] == line["rate"], line["id"]


async def test_events_hash_is_deterministic_and_tracks_the_set(
    api: AsyncClient, engine: AsyncEngine, data: Data
) -> None:
    line = f"{data.standard}-v1-calls"
    first = (await audit(api, line)).json()["events_hash"]
    again = (await audit(api, line)).json()["events_hash"]

    await ingest(engine, make_message(data.function, data.standard, make_event("e7", oct_(12))))
    changed = (await audit(api, line)).json()["events_hash"]

    assert first == again
    assert changed != first


async def test_separate_rate_audit(api: AsyncClient, data: Data) -> None:
    body = (await audit(api, f"{data.standard}-v2-cold_start")).json()

    assert body["rate"] == "0.05"
    assert (
        body["formula"] == "sum(round_up(init_ms, rounding_ms)) / 1000 * cold_start_rate_per_second"
    )
    assert body["params"]["cold_start_policy"] == "separate_rate"
    assert body["amount"] == "0.0160"


@pytest.mark.parametrize(
    "line",
    [
        "not-a-line",
        "00000000-0000-4000-8000-000000000000-v1-calls",  # нет такого плана
        "{standard}-v9-calls",  # нет такой версии
        "{standard}-v1-free_tier",  # нет такого типа строки
    ],
)
async def test_unknown_line_is_404(api: AsyncClient, data: Data, line: str) -> None:
    response = await audit(api, line.format(standard=data.standard))

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"


async def test_line_of_month_without_events_is_404(api: AsyncClient, data: Data) -> None:
    response = await audit(api, f"{data.standard}-v1-calls", period="2026-11")

    assert response.status_code == 404


async def test_audit_bad_period_is_422(api: AsyncClient, data: Data) -> None:
    response = await audit(api, f"{data.standard}-v1-calls", period="2026-99")

    assert response.status_code == 422
    assert response.json()["error"]["field"] == "period"
