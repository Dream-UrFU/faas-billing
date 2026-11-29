"""Сквозной тест: генератор нагрузки → API → JetStream → воркер → PostgreSQL → счёт.

Генератор шлёт поток с холодными стартами, повторами, конфликтами, опозданиями и
невалидными событиями. Проверяется:
- учтено ровно столько событий, сколько новых в потоке, дубли и отказы — в журнале;
- сумма счёта по плану генератора за каждый месяц совпадает с эталоном, посчитанным тем же
  модулем pricing;
- сверка событий с часовым агрегатом не находит расхождений.
"""

import asyncio
import contextlib
import uuid
from collections.abc import AsyncIterator
from decimal import Decimal
from functools import partial
from typing import Any

import nats
import pytest
from httpx import ASGITransport, AsyncClient
from nats.js.errors import NotFoundError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine

from faas_billing.api.main import create_app, lifespan
from faas_billing.config import Settings
from faas_billing.domain.timeutil import utc_now
from faas_billing.loadgen.generator import LoadConfig
from faas_billing.loadgen.runner import Report, run
from faas_billing.queue.stream import STREAM
from faas_billing.rating.tariff_cache import TariffCache
from faas_billing.storage.rating_store import load_tariff_snapshot
from faas_billing.storage.reports_store import PgReportsStore
from faas_billing.storage.tables import event_journal, usage_events
from faas_billing.worker.runner import Worker
from tests.integration.support import wait_for

pytestmark = pytest.mark.e2e

CONFIG = LoadConfig(
    events=800,
    functions=3,
    cold_ratio=0.2,
    dup_ratio=0.1,
    conflict_ratio=0.03,
    late_ratio=0.15,
    invalid_ratio=0.03,
    seed=7,
)


@pytest.fixture
async def client(
    engine: AsyncEngine, database_url: str, nats_url: str
) -> AsyncIterator[AsyncClient]:
    """API со своим lifespan и воркер фоновой задачей, как в docker-compose."""
    nc = await nats.connect(nats_url)
    with contextlib.suppress(NotFoundError):
        await nc.jetstream().delete_stream(STREAM)
    await nc.close()
    settings = Settings(
        _env_file=None, database_url=database_url, nats_url=nats_url, log_format="console"
    )
    app = create_app(settings)
    async with lifespan(app):
        worker = Worker(
            engine=engine,
            js=app.state.nats.jetstream(),
            cache=TariffCache(partial(load_tariff_snapshot, engine), refresh_interval_seconds=10),
            batch_events=2000,
            fetch_messages=20,
            fetch_wait_seconds=0.2,
        )
        stop = asyncio.Event()
        task = asyncio.create_task(worker.run(stop))
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
            yield http
        stop.set()
        await task


async def journal_counts(engine: AsyncEngine, function_ids: list[str]) -> dict[str, int]:
    ids = [uuid.UUID(value) for value in function_ids]
    async with engine.connect() as conn:
        rows = await conn.execute(
            select(event_journal.c.status, func.count())
            .where(event_journal.c.function_id.in_(ids))
            .group_by(event_journal.c.status)
        )
        return dict(rows.all())


async def test_loadgen_stream_is_billed_exactly(client: AsyncClient, engine: AsyncEngine) -> None:
    report: Report = await run(client, CONFIG, utc_now(), batch_size=40, rps=0)
    expected = report.expected
    functions = report.setup.function_ids

    async def all_processed() -> bool:
        return sum((await journal_counts(engine, functions)).values()) == report.sent_events

    await wait_for(all_processed, limit_seconds=60)

    # Сколько учтено, сколько отброшено.
    assert await journal_counts(engine, functions) == {
        "accepted": expected.accepted,
        "duplicate": expected.duplicates,
        "rejected": expected.rejected,
    }
    async with engine.connect() as conn:
        stored = await conn.scalar(
            select(func.count())
            .select_from(usage_events)
            .where(usage_events.c.function_id.in_([uuid.UUID(f) for f in functions]))
        )
    assert stored == expected.accepted

    # Счёт совпадает с эталоном в каждом месяце потока.
    for month, total in expected.invoice_totals().items():
        body: Any = (await client.get(f"/v1/invoices/{month}")).json()
        lines = [line for line in body["lines"] if line["plan"]["id"] == report.setup.plan_id]
        assert len(lines) == 5, month
        assert sum(Decimal(line["amount"]) for line in lines) == total, month
        cost = expected.cost_by_month[month].rounded(4)
        assert {line["type"]: line["amount"] for line in lines} == {
            name: format(getattr(cost, name), "f")
            for name in ("calls", "duration", "memory", "cpu", "cold_start")
        }

    # Сверка: суммы по событиям равны часовому агрегату.
    assert await PgReportsStore(engine).reconcile() == []
