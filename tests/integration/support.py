"""Вспомогательные функции интеграционных тестов: данные в БД и сообщения очереди."""

import asyncio
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from functools import partial
from pathlib import Path

from alembic.config import Config
from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncEngine

from faas_billing.catalog.keys import hash_api_key
from faas_billing.domain.models import (
    AcceptedItem,
    EventData,
    IngestItem,
    IngestMessage,
    RejectedItem,
    Rejection,
)
from faas_billing.pricing import ColdStartPolicy, Tariff
from faas_billing.rating.processor import process_batch
from faas_billing.rating.tariff_cache import TariffCache
from faas_billing.storage.rating_store import PgRatingStore, load_tariff_snapshot
from faas_billing.storage.tables import functions, tariff_plans, tariff_versions

ROOT = Path(__file__).resolve().parents[2]

# Версия 3 плана Standard из контракта.
STANDARD_V3 = Tariff(
    price_per_call=Decimal("0.0000002"),
    price_per_ms=Decimal("0.000000001"),
    price_per_gb_second=Decimal("0.0000166"),
    price_per_vcpu_second=Decimal("0.000018"),
    rounding_ms=1,
    min_duration_ms=1,
    cold_start_policy=ColdStartPolicy.AS_DURATION,
)
DOUBLE_CALL_PRICE = replace(STANDARD_V3, price_per_call=Decimal("0.0000004"))

# Тариф для API-тестов: крупные ставки, чтобы суммы были видны при 4 знаках.
# Событие 455 мс, init 320 мс, 512 МБ, 0,5 vCPU стоит по нему:
#   calls 0.0123, duration 0.00455, memory 0.0037765, cpu 0.004095,
#   cold_start 0.0032 + 0.32 · 0.0173 = 0.008736, итого 0.0334575.
BIG_TARIFF = Tariff(
    price_per_call=Decimal("0.0123"),
    price_per_ms=Decimal("0.00001"),
    price_per_gb_second=Decimal("0.0166"),
    price_per_vcpu_second=Decimal("0.018"),
    rounding_ms=1,
    min_duration_ms=1,
    cold_start_policy=ColdStartPolicy.AS_DURATION,
)


def alembic_config(database_url: str) -> Config:
    """Конфигурация Alembic, направленная на заданную базу."""
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("sqlalchemy.url", database_url)
    config.attributes["configure_logger"] = False
    return config


async def create_plan(
    engine: AsyncEngine,
    versions: Sequence[tuple[datetime, Tariff]],
    name: str = "Standard",
) -> tuple[uuid.UUID, list[uuid.UUID]]:
    """План с версиями 1, 2, ... напрямую в БД (в обход правила 60 секунд, как сид)."""
    plan_id = uuid.uuid4()
    version_ids = [uuid.uuid4() for _ in versions]
    async with engine.begin() as conn:
        await conn.execute(insert(tariff_plans).values(id=plan_id, name=name))
        for number, ((valid_from, tariff), version_id) in enumerate(
            zip(versions, version_ids, strict=True), start=1
        ):
            await conn.execute(
                insert(tariff_versions).values(
                    id=version_id,
                    plan_id=plan_id,
                    version=number,
                    valid_from=valid_from,
                    price_per_call=tariff.price_per_call,
                    price_per_ms=tariff.price_per_ms,
                    price_per_gb_second=tariff.price_per_gb_second,
                    price_per_vcpu_second=tariff.price_per_vcpu_second,
                    rounding_ms=tariff.rounding_ms,
                    min_duration_ms=tariff.min_duration_ms,
                    cold_start_policy=tariff.cold_start_policy.value,
                    cold_start_rate_per_second=tariff.cold_start_rate_per_second,
                    created_by="test",
                )
            )
    return plan_id, version_ids


async def create_function(
    engine: AsyncEngine, plan_id: uuid.UUID, name: str = "resize-image", api_key: str | None = None
) -> uuid.UUID:
    function_id = uuid.uuid4()
    key_hash = hash_api_key(api_key or f"fb_live_{uuid.uuid4().hex}")
    async with engine.begin() as conn:
        await conn.execute(
            insert(functions).values(
                id=function_id, name=name, plan_id=plan_id, api_key_hash=key_hash
            )
        )
    return function_id


def make_event(
    invocation_id: str,
    start_ts: datetime,
    *,
    duration_ms: int = 455,
    init_ms: int = 320,
    memory_mb: int = 512,
    vcpu: str = "0.500",
    status: str = "ok",
) -> EventData:
    return EventData(
        invocation_id=invocation_id,
        start_ts=start_ts,
        duration_ms=duration_ms,
        init_ms=init_ms,
        memory_mb=memory_mb,
        vcpu=Decimal(vcpu),
        status=status,
    )


def make_message(
    function_id: uuid.UUID,
    plan_id: uuid.UUID,
    *items: EventData | Rejection,
    received_at: datetime | None = None,
) -> IngestMessage:
    """Сообщение, как его построил бы Ingest для одного запроса."""
    built: list[IngestItem] = [
        RejectedItem(index, item) if isinstance(item, Rejection) else AcceptedItem(index, item)
        for index, item in enumerate(items)
    ]
    return IngestMessage(
        request_id=uuid.uuid4(),
        received_at=received_at or datetime.now(UTC),
        function_id=function_id,
        plan_id=plan_id,
        items=tuple(built),
    )


async def wait_for(condition: Callable[[], Awaitable[bool]], limit_seconds: float = 15.0) -> None:
    """Ждёт, пока условие станет истинным: воркер обрабатывает события асинхронно."""
    async with asyncio.timeout(limit_seconds):
        while not await condition():  # noqa: ASYNC110 - ждём строки в БД, Event тут не на чем
            await asyncio.sleep(0.1)


async def ingest(engine: AsyncEngine, *messages: IngestMessage) -> None:
    """Прогоняет сообщения через тот же процессор, что и воркер, в одной транзакции."""
    cache = TariffCache(partial(load_tariff_snapshot, engine), refresh_interval_seconds=10)
    await cache.start_batch()
    async with engine.begin() as conn:
        await process_batch(messages, cache, PgRatingStore(conn))
