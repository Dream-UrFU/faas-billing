"""Отправка потока в API: план и функции создаются через API, события — пачками.

Генератор создаёт свой план (имя loadgen-...), первая версия которого действует с 40 дней
назад, поэтому опоздавшие события тоже получают версию тарифа. Ставки крупнее реальных,
чтобы суммы в счёте были видны при 4 знаках.
"""

import asyncio
import json
import time
import uuid
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx

from faas_billing.domain.timeutil import isoformat_ms
from faas_billing.loadgen.generator import (
    Expected,
    LoadConfig,
    PlannedEvent,
    expected_outcome,
    generate,
)
from faas_billing.pricing import ColdStartPolicy, Tariff

LOADGEN_RATES: dict[str, Any] = {
    "price_per_call": "0.0001",
    "price_per_ms": "0.000002",
    "price_per_gb_second": "0.0166",
    "price_per_vcpu_second": "0.018",
    "rounding_ms": 10,
    "min_duration_ms": 50,
    "cold_start_policy": "as_duration",
    "cold_start_rate_per_second": None,
}
LOADGEN_TARIFF = Tariff(
    price_per_call=Decimal(LOADGEN_RATES["price_per_call"]),
    price_per_ms=Decimal(LOADGEN_RATES["price_per_ms"]),
    price_per_gb_second=Decimal(LOADGEN_RATES["price_per_gb_second"]),
    price_per_vcpu_second=Decimal(LOADGEN_RATES["price_per_vcpu_second"]),
    rounding_ms=LOADGEN_RATES["rounding_ms"],
    min_duration_ms=LOADGEN_RATES["min_duration_ms"],
    cold_start_policy=ColdStartPolicy(LOADGEN_RATES["cold_start_policy"]),
)
RETRY_DELAYS = (0.5, 1.0, 2.0, 5.0, 10.0)


@dataclass(frozen=True, slots=True, kw_only=True)
class Setup:
    plan_id: str
    function_ids: list[str]
    api_keys: list[str]


@dataclass(frozen=True, slots=True, kw_only=True)
class Report:
    setup: Setup
    expected: Expected
    sent_events: int
    requests: int
    elapsed_seconds: float

    def as_json(self) -> dict[str, Any]:
        return {
            "plan_id": self.setup.plan_id,
            "function_ids": self.setup.function_ids,
            "sent_events": self.sent_events,
            "requests": self.requests,
            "elapsed_seconds": round(self.elapsed_seconds, 2),
            "events_per_second": round(self.sent_events / max(self.elapsed_seconds, 1e-9), 1),
            "expected": {
                "accepted": self.expected.accepted,
                "duplicates": self.expected.duplicates,
                "rejected": self.expected.rejected,
                "invoice_totals": {
                    month: format(total, "f")
                    for month, total in self.expected.invoice_totals().items()
                },
            },
        }


def _json_number(value: object) -> float:
    # vcpu — не деньги: 0.25, 0.5, 1 и 2 точно представимы и в JSON выйдут как есть.
    if isinstance(value, Decimal):
        return float(value)
    raise TypeError(f"{type(value).__name__} не сериализуется")


def _encode(events: list[dict[str, Any]]) -> bytes:
    return json.dumps({"events": events}, default=_json_number).encode("utf-8")


async def setup(client: httpx.AsyncClient, functions: int, now: datetime) -> Setup:
    suffix = uuid.uuid4().hex[:8]
    plan = await client.post(
        "/v1/plans",
        json={"name": f"loadgen-{suffix}", "valid_from": isoformat_ms(now - timedelta(days=40))}
        | LOADGEN_RATES,
        headers={"X-Actor": "loadgen"},
    )
    plan.raise_for_status()
    plan_id = plan.json()["id"]
    function_ids, keys = [], []
    for index in range(functions):
        response = await client.post(
            "/v1/functions", json={"name": f"loadgen-{suffix}-{index}", "plan_id": plan_id}
        )
        response.raise_for_status()
        function_ids.append(response.json()["id"])
        keys.append(response.json()["api_key"])
    return Setup(plan_id=plan_id, function_ids=function_ids, api_keys=keys)


async def _post_batch(
    client: httpx.AsyncClient, api_key: str, events: list[dict[str, Any]]
) -> None:
    """Одна пачка. 503 — очередь недоступна, сообщение не опубликовано: можно повторить."""
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    for delay in (*RETRY_DELAYS, None):
        response = await client.post("/v1/events", content=_encode(events), headers=headers)
        if response.status_code != 503 or delay is None:
            response.raise_for_status()
            return
        await asyncio.sleep(delay)


async def send(
    client: httpx.AsyncClient,
    planned: list[PlannedEvent],
    api_keys: list[str],
    batch_size: int,
    rps: float,
) -> int:
    """Отправляет поток пачками до batch_size событий одной функции. rps = 0 — без паузы.

    Порядок событий внутри функции сохраняется: исходное событие всегда уходит раньше
    своего повтора, поэтому учтённым остаётся именно оно.
    """
    by_function: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for item in planned:
        by_function[item.function_index].append(item.body)
    batches = [
        (api_keys[index], events[start : start + batch_size])
        for index, events in sorted(by_function.items())
        for start in range(0, len(events), batch_size)
    ]
    started = time.monotonic()
    sent = 0
    for api_key, events in batches:
        await _post_batch(client, api_key, events)
        sent += len(events)
        if rps > 0:
            ahead = sent / rps - (time.monotonic() - started)
            if ahead > 0:
                await asyncio.sleep(ahead)
    return len(batches)


async def run(
    client: httpx.AsyncClient, config: LoadConfig, now: datetime, batch_size: int, rps: float
) -> Report:
    planned = generate(config, now)
    created = await setup(client, config.functions, now)
    started = time.monotonic()
    requests = await send(client, planned, created.api_keys, batch_size, rps)
    return Report(
        setup=created,
        expected=expected_outcome(planned, LOADGEN_TARIFF),
        sent_events=len(planned),
        requests=requests,
        elapsed_seconds=time.monotonic() - started,
    )
