"""Схема БД: миграция совпадает с описанием таблиц, а правила данных держит сама база."""

import asyncio
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import Connection, Executable, delete, insert, select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from faas_billing.storage.tables import (
    audit_log,
    event_journal,
    functions,
    metadata,
    rated_usage,
    tariff_plans,
    tariff_versions,
    usage_events,
    usage_hourly,
)
from tests.integration.support import alembic_config

pytestmark = pytest.mark.integration

PLAN_ID = uuid.UUID("0c9d7e11-6a2b-4c3d-8e4f-5a6b7c8d9e0f")
VERSION_ID = uuid.UUID("11111111-1111-4111-8111-111111111111")
FUNCTION_ID = uuid.UUID("5b0e1a52-3c1d-4f5e-9a70-1d2c3b4a5f60")
T0 = datetime(2026, 10, 28, 13, 0, tzinfo=UTC)


def version_row(**changes: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": VERSION_ID,
        "plan_id": PLAN_ID,
        "version": 1,
        "valid_from": datetime(2026, 10, 1, tzinfo=UTC),
        "price_per_call": Decimal("0.0000002"),
        "price_per_ms": Decimal("0.000000001"),
        "price_per_gb_second": Decimal("0.0000166"),
        "price_per_vcpu_second": Decimal("0.000018"),
        "rounding_ms": 1,
        "min_duration_ms": 1,
        "cold_start_policy": "as_duration",
        "cold_start_rate_per_second": None,
        "created_by": "test",
    }
    return row | changes


def event_row(**changes: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "function_id": FUNCTION_ID,
        "invocation_id": "b02c7e10",
        "start_ts": T0,
        "duration_ms": 455,
        "init_ms": 320,
        "memory_mb": 512,
        "vcpu": Decimal("0.5"),
        "status": "ok",
        "received_at": T0,
    }
    return row | changes


def cost_row(**changes: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "function_id": FUNCTION_ID,
        "invocation_id": "b02c7e10",
        "tariff_version_id": VERSION_ID,
        "billable_exec_ms": 455,
        "billable_init_ms": 320,
        "gb_seconds": Decimal("0.2275"),
        "vcpu_seconds": Decimal("0.2275"),
        "cost_calls": Decimal("0.0000002"),
        "cost_duration": Decimal("0.000000455"),
        "cost_memory": Decimal("0.0000037765"),
        "cost_cpu": Decimal("0.000004095"),
        "cost_cold_start": Decimal("0.000005856"),
        "cost_total": Decimal("0.0000143825"),
    }
    return row | changes


def hourly_row(**changes: Any) -> dict[str, Any]:
    zero = Decimal(0)
    row: dict[str, Any] = {
        "function_id": FUNCTION_ID,
        "tariff_version_id": VERSION_ID,
        "bucket": T0,
        "calls": 1,
        "cold_calls": 1,
        "error_calls": 0,
        "duration_ms_sum": 455,
        "billable_exec_ms_sum": 455,
        "billable_init_ms_sum": 320,
        "gb_seconds": zero,
        "vcpu_seconds": zero,
        "cost_calls": zero,
        "cost_duration": zero,
        "cost_memory": zero,
        "cost_cpu": zero,
        "cost_cold_start": zero,
    }
    return row | changes


def journal_row(**changes: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "request_id": uuid.UUID("22222222-2222-4222-8222-222222222222"),
        "item_index": 0,
        "received_at": T0,
        "function_id": FUNCTION_ID,
        "invocation_id": "b02c7e10",
        "start_ts": T0,
        "status": "accepted",
        "reason_code": None,
        "reason": None,
    }
    return row | changes


@pytest.fixture
async def db(engine: AsyncEngine) -> AsyncEngine:
    """База с одним планом, версией, функцией и событием."""
    async with engine.begin() as conn:
        await conn.execute(insert(tariff_plans).values(id=PLAN_ID, name="Standard"))
        await conn.execute(insert(tariff_versions).values(version_row()))
        await conn.execute(
            insert(functions).values(
                id=FUNCTION_ID, name="resize-image", plan_id=PLAN_ID, api_key_hash=b"x" * 32
            )
        )
        await conn.execute(insert(usage_events).values(event_row()))
    return engine


async def violation(engine: AsyncEngine, statement: Executable) -> str:
    """Выполняет запрос, который база должна отклонить, и возвращает текст ошибки."""
    with pytest.raises(DBAPIError) as caught:
        async with engine.begin() as conn:
            await conn.execute(statement)
    return str(caught.value.orig)


# --- Миграция ------------------------------------------------------------------------


async def test_table_definitions_match_migration(engine: AsyncEngine) -> None:
    def compare(sync_conn: Connection) -> list[Any]:
        return list(compare_metadata(MigrationContext.configure(sync_conn), metadata))

    async with engine.connect() as conn:
        differences = await conn.run_sync(compare)

    assert differences == []


def test_downgrade_and_upgrade_again(database_url: str) -> None:
    roundtrip_url = database_url.rsplit("/", 1)[0] + "/roundtrip"

    async def create_database() -> None:
        admin = create_async_engine(database_url, isolation_level="AUTOCOMMIT")
        async with admin.connect() as conn:
            await conn.execute(text("DROP DATABASE IF EXISTS roundtrip"))
            await conn.execute(text("CREATE DATABASE roundtrip"))
        await admin.dispose()

    asyncio.run(create_database())
    config = alembic_config(roundtrip_url)
    command.upgrade(config, "head")
    command.downgrade(config, "base")
    command.upgrade(config, "head")


# --- Тарифы --------------------------------------------------------------------------


async def test_prices_are_stored_as_entered(db: AsyncEngine) -> None:
    async with db.connect() as conn:
        price = await conn.scalar(select(tariff_versions.c.price_per_call))

    assert isinstance(price, Decimal)
    assert format(price, "f") == "0.0000002"


@pytest.mark.parametrize(
    ("changes", "constraint"),
    [
        ({"price_per_call": Decimal("-0.1")}, "tariff_versions_price_per_call_range"),
        ({"price_per_ms": Decimal("0.00000000001")}, "tariff_versions_price_per_ms_range"),
        (
            {"price_per_gb_second": Decimal("10000000000")},
            "tariff_versions_price_per_gb_second_range",
        ),
        ({"rounding_ms": 0}, "tariff_versions_rounding_ms"),
        ({"rounding_ms": 1001}, "tariff_versions_rounding_ms"),
        ({"min_duration_ms": 60001}, "tariff_versions_min_duration_ms"),
        ({"cold_start_policy": "sometimes"}, "tariff_versions_policy"),
        ({"cold_start_policy": "separate_rate"}, "tariff_versions_cold_start_rate"),
        ({"cold_start_rate_per_second": Decimal("0.1")}, "tariff_versions_cold_start_rate"),
        ({"version": 0}, "tariff_versions_version_positive"),
        ({"created_by": "x" * 65}, "tariff_versions_created_by"),
    ],
)
async def test_version_checks(db: AsyncEngine, changes: dict[str, Any], constraint: str) -> None:
    row = version_row(id=uuid.uuid4(), version=2, valid_from=datetime(2026, 11, 1, tzinfo=UTC))

    message = await violation(db, insert(tariff_versions).values(row | changes))

    assert constraint in message


@pytest.mark.parametrize(
    ("changes", "constraint"),
    [
        ({"valid_from": datetime(2026, 11, 1, tzinfo=UTC)}, "tariff_versions_plan_version_key"),
        ({"version": 2}, "tariff_versions_plan_valid_from_key"),
    ],
)
async def test_version_uniqueness(
    db: AsyncEngine, changes: dict[str, Any], constraint: str
) -> None:
    message = await violation(
        db, insert(tariff_versions).values(version_row(id=uuid.uuid4(), **changes))
    )

    assert constraint in message


@pytest.mark.parametrize(
    "statement",
    [
        update(tariff_versions).values(price_per_call=Decimal("1")),
        delete(tariff_versions),
        update(usage_events).values(duration_ms=1),
        delete(usage_events),
    ],
    ids=["update-version", "delete-version", "update-event", "delete-event"],
)
async def test_append_only_tables(db: AsyncEngine, statement: Executable) -> None:
    message = await violation(db, statement)

    assert "только дописывается" in message


# --- Функции и события ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("values", "constraint"),
    [
        ({"name": "Resize-Image"}, "functions_name_format"),
        ({"name": "-resize"}, "functions_name_format"),
        ({"name": "resize-image"}, "functions_name_key"),
        ({"api_key_hash": b"y" * 31}, "functions_api_key_hash_sha256"),
        ({"api_key_hash": b"x" * 32}, "functions_api_key_hash_key"),
        ({"plan_id": uuid.uuid4()}, "functions_plan_id_fkey"),
    ],
)
async def test_function_checks(db: AsyncEngine, values: dict[str, Any], constraint: str) -> None:
    row = {"id": uuid.uuid4(), "name": "send-email", "plan_id": PLAN_ID, "api_key_hash": b"z" * 32}

    message = await violation(db, insert(functions).values(row | values))

    assert constraint in message


@pytest.mark.parametrize(
    ("changes", "constraint"),
    [
        ({}, "usage_events_pkey"),  # повтор (function_id, invocation_id): дедупликация
        ({"invocation_id": "with space"}, "usage_events_invocation_id_format"),
        ({"invocation_id": "a" * 65}, "usage_events_invocation_id_format"),
        ({"invocation_id": "new", "duration_ms": 900001}, "usage_events_duration_ms"),
        ({"invocation_id": "new", "init_ms": -1}, "usage_events_init_ms"),
        ({"invocation_id": "new", "memory_mb": 0}, "usage_events_memory_mb"),
        ({"invocation_id": "new", "vcpu": Decimal(0)}, "usage_events_vcpu"),
        ({"invocation_id": "new", "status": "failed"}, "usage_events_status"),
        ({"invocation_id": "new", "function_id": uuid.uuid4()}, "usage_events_function_id_fkey"),
    ],
)
async def test_event_checks(db: AsyncEngine, changes: dict[str, Any], constraint: str) -> None:
    message = await violation(db, insert(usage_events).values(event_row(**changes)))

    assert constraint in message


async def test_event_cost_must_equal_sum_of_parts(db: AsyncEngine) -> None:
    message = await violation(
        db, insert(rated_usage).values(cost_row(cost_total=Decimal("0.0000143826")))
    )

    assert "rated_usage_total" in message


async def test_event_cost_requires_event(db: AsyncEngine) -> None:
    message = await violation(db, insert(rated_usage).values(cost_row(invocation_id="missing")))

    assert "rated_usage_event_fkey" in message


@pytest.mark.parametrize(
    ("changes", "constraint"),
    [
        ({"bucket": datetime(2026, 10, 28, 13, 30, tzinfo=UTC)}, "usage_hourly_bucket_is_hour"),
        ({"cold_calls": 2}, "usage_hourly_counts"),
        ({"error_calls": -1}, "usage_hourly_counts"),
        ({"cost_memory": Decimal("-1")}, "usage_hourly_costs"),
    ],
)
async def test_hourly_checks(db: AsyncEngine, changes: dict[str, Any], constraint: str) -> None:
    message = await violation(db, insert(usage_hourly).values(hourly_row(**changes)))

    assert constraint in message


# --- Журнал и аудит ------------------------------------------------------------------

JOURNAL_CASES: list[tuple[Callable[[], dict[str, Any]], str]] = [
    (lambda: journal_row(reason_code="duplicate", reason="повтор"), "event_journal_status_reason"),
    (lambda: journal_row(status="duplicate"), "event_journal_status_reason"),
    (
        lambda: journal_row(status="rejected", reason_code="conflict", reason="x"),
        "event_journal_status_reason",
    ),
    (
        lambda: journal_row(
            status="duplicate", reason_code="duplicate", reason="повтор", invocation_id=None
        ),
        "event_journal_counted_has_key",
    ),
    (lambda: journal_row(item_index=-1), "event_journal_item_index"),
]


@pytest.mark.parametrize(("make_row", "constraint"), JOURNAL_CASES)
async def test_journal_checks(
    db: AsyncEngine, make_row: Callable[[], dict[str, Any]], constraint: str
) -> None:
    message = await violation(db, insert(event_journal).values(make_row()))

    assert constraint in message


async def test_journal_row_is_unique_per_request_item(db: AsyncEngine) -> None:
    async with db.begin() as conn:
        await conn.execute(insert(event_journal).values(journal_row()))

    message = await violation(db, insert(event_journal).values(journal_row()))

    assert "event_journal_request_item_key" in message


async def test_rejected_journal_row_may_have_no_key(db: AsyncEngine) -> None:
    row = journal_row(
        status="rejected",
        reason_code="invalid_field",
        reason="duration_ms должен быть не меньше 0",
        invocation_id=None,
        start_ts=None,
    )
    async with db.begin() as conn:
        await conn.execute(insert(event_journal).values(row))


@pytest.mark.parametrize(
    ("values", "constraint"),
    [
        ({"to_version": 7}, "audit_log_version_fkey"),
        ({"actor": "x" * 65}, "audit_log_actor"),
        ({"action": "plan_deleted"}, "audit_log_action"),
        ({"from_version": 1}, "audit_log_versions"),
    ],
)
async def test_audit_checks(db: AsyncEngine, values: dict[str, Any], constraint: str) -> None:
    row = {
        "actor": "operator",
        "action": "plan_version_created",
        "plan_id": PLAN_ID,
        "to_version": 1,
    }

    message = await violation(db, insert(audit_log).values(row | values))

    assert constraint in message
