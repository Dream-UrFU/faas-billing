"""Путь события целиком: POST /v1/events → JetStream → воркер → PostgreSQL.

API запускается со своим lifespan (настоящие соединения), воркер — фоновой задачей.
"""

import asyncio
import contextlib
import json
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import timedelta
from functools import partial
from typing import Any

import nats
import pytest
from httpx import ASGITransport, AsyncClient
from nats.js.errors import NotFoundError
from prometheus_client import REGISTRY
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine

from faas_billing.api.main import create_app, lifespan
from faas_billing.config import Settings
from faas_billing.domain.timeutil import isoformat_ms, utc_now
from faas_billing.queue.stream import STREAM
from faas_billing.rating.tariff_cache import TariffCache
from faas_billing.storage.rating_store import load_tariff_snapshot
from faas_billing.storage.tables import event_journal, rated_usage
from faas_billing.worker.runner import Worker
from tests.integration.support import STANDARD_V3, create_function, create_plan, wait_for

pytestmark = pytest.mark.integration

API_KEY = "fb_live_00000000000000000000000000000001"


@dataclass
class Stack:
    client: AsyncClient
    engine: AsyncEngine


@pytest.fixture
async def stack(engine: AsyncEngine, database_url: str, nats_url: str) -> AsyncIterator[Stack]:
    # Чистый стрим: прошлые тесты не должны оставлять сообщений.
    nc = await nats.connect(nats_url)
    with contextlib.suppress(NotFoundError):
        await nc.jetstream().delete_stream(STREAM)
    await nc.close()

    plan_id, _ = await create_plan(engine, [(utc_now() - timedelta(days=40), STANDARD_V3)])
    await create_function(engine, plan_id, api_key=API_KEY)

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
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            yield Stack(client, engine)
        stop.set()
        await task


def event(invocation_id: str, **changes: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "invocation_id": invocation_id,
        "start_ts": isoformat_ms(utc_now() - timedelta(minutes=1)),
        "duration_ms": 455,
        "init_ms": 320,
        "memory_mb": 512,
        "vcpu": 0.5,
    }
    return body | changes


async def post(stack: Stack, *events: dict[str, Any]) -> Any:
    response = await stack.client.post(
        "/v1/events",
        content=json.dumps({"events": list(events)}),
        headers={"Authorization": f"Bearer {API_KEY}", "Content-Type": "application/json"},
    )
    assert response.status_code == 202, response.text
    return response.json()


async def journal_count(engine: AsyncEngine) -> int:
    async with engine.connect() as conn:
        return int(await conn.scalar(select(func.count()).select_from(event_journal)) or 0)


async def journal(engine: AsyncEngine) -> list[tuple[Any, ...]]:
    async with engine.connect() as conn:
        rows = await conn.execute(
            select(
                event_journal.c.invocation_id,
                event_journal.c.status,
                event_journal.c.reason_code,
                event_journal.c.request_id,
            ).order_by(event_journal.c.id)
        )
        return [tuple(row) for row in rows]


async def test_event_goes_through_queue_and_worker(stack: Stack) -> None:
    body = await post(stack, event("a"), event("b", init_ms=0), event("bad", duration_ms=-1))
    await wait_for(lambda: _count_is(stack.engine, 3))

    rows = await journal(stack.engine)
    assert [row[:3] for row in rows] == [
        ("a", "accepted", None),
        ("b", "accepted", None),
        ("bad", "rejected", "invalid_field"),  # id корректный, поэтому сохраняется в журнале
    ]
    assert {str(row[3]) for row in rows} == {body["request_id"]}
    async with stack.engine.connect() as conn:
        costs = dict(
            (
                await conn.execute(select(rated_usage.c.invocation_id, rated_usage.c.cost_total))
            ).all()
        )
    assert format(costs["a"], "f") == "0.0000143825"
    assert format(costs["b"], "f") == "0.0000085265"


async def test_repeat_reaches_journal_as_duplicate(stack: Stack) -> None:
    """Очередь не отбрасывает дубли (нет Nats-Msg-Id): дубль доходит до журнала."""
    same = event("a")
    await post(stack, same)
    await post(stack, same)
    await post(stack, same | {"duration_ms": 1})
    await wait_for(lambda: _count_is(stack.engine, 3))

    assert [row[:3] for row in await journal(stack.engine)] == [
        ("a", "accepted", None),
        ("a", "duplicate", "duplicate"),
        ("a", "duplicate", "conflict"),
    ]
    async with stack.engine.connect() as conn:
        assert await conn.scalar(select(func.count()).select_from(rated_usage)) == 1


async def test_event_from_the_future_waits_in_the_queue(stack: Stack) -> None:
    deferred_before = deferred_count()
    future = isoformat_ms(utc_now() + timedelta(minutes=3))

    await post(stack, event(f"f-{uuid.uuid4().hex[:8]}", start_ts=future))
    await wait_for(lambda: _deferred_more_than(deferred_before))

    # Версию тарифа, которая начнёт действовать до этого start_ts, ещё могут создать,
    # поэтому событие пока не учтено и не попало в журнал.
    assert await journal_count(stack.engine) == 0


async def _count_is(engine: AsyncEngine, expected: int) -> bool:
    return await journal_count(engine) == expected


def deferred_count() -> float:
    return REGISTRY.get_sample_value("rater_deferred_messages_total") or 0.0


async def _deferred_more_than(before: float) -> bool:
    return deferred_count() > before
