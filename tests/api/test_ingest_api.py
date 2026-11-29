"""POST /v1/events: ключ, форма тела, лимиты, проверка каждого события, ответ 202.

БД и очередь заменены заглушками: ключ ищется в словаре, сообщения складываются в список.
"""

import json
import uuid
from collections.abc import AsyncIterator
from datetime import timedelta, timezone
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from faas_billing.api.deps import get_catalog, get_publisher
from faas_billing.api.main import create_app
from faas_billing.catalog.keys import hash_api_key
from faas_billing.config import Settings
from faas_billing.domain.errors import UnavailableError
from faas_billing.domain.models import AcceptedItem, FunctionAuth, IngestMessage
from faas_billing.domain.timeutil import isoformat_ms, to_utc_ms, utc_now

API_KEY = "fb_live_8f3a52c07d1e4b9a8c6f0e2d4b6a80c1"
FUNCTION = FunctionAuth(id=uuid.uuid4(), plan_id=uuid.uuid4())
AUTH = {"Authorization": f"Bearer {API_KEY}"}


class FakeCatalog:
    async def find_function_by_key_hash(self, key_hash: bytes) -> FunctionAuth | None:
        return FUNCTION if key_hash == hash_api_key(API_KEY) else None


class FakePublisher:
    def __init__(self, fail: bool = False) -> None:
        self.messages: list[IngestMessage] = []
        self.fail = fail

    async def publish(self, message: IngestMessage) -> None:
        if self.fail:
            raise UnavailableError("Очередь недоступна, повторите запрос")
        self.messages.append(message)


@pytest.fixture
def publisher() -> FakePublisher:
    return FakePublisher()


def build_app(settings: Settings, publisher: FakePublisher) -> FastAPI:
    app = create_app(settings)
    app.dependency_overrides[get_catalog] = FakeCatalog
    app.dependency_overrides[get_publisher] = lambda: publisher
    return app


@pytest.fixture
def app(settings: Settings, publisher: FakePublisher) -> FastAPI:
    return build_app(settings, publisher)


def recent(**delta: float) -> str:
    return isoformat_ms(utc_now() - timedelta(minutes=1) + timedelta(**delta))


def event(**changes: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "invocation_id": "b02c7e10",
        "start_ts": recent(),
        "duration_ms": 455,
        "init_ms": 320,
        "memory_mb": 512,
        "vcpu": 0.5,
        "status": "ok",
    }
    body.update(changes)
    return {key: value for key, value in body.items() if value is not ...}


async def post(client: AsyncClient, body: object, headers: dict[str, str] = AUTH) -> Any:
    return await client.post(
        "/v1/events",
        content=json.dumps(body),
        headers=headers | {"Content-Type": "application/json"},
    )


# --- 401 -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "headers",
    [{}, {"Authorization": "Bearer fb_live_wrong"}, {"Authorization": f"Basic {API_KEY}"}],
    ids=["no-header", "wrong-key", "wrong-scheme"],
)
async def test_unauthorized(
    client: AsyncClient, publisher: FakePublisher, headers: dict[str, str]
) -> None:
    response = await post(client, {"events": [event()]}, headers=headers)

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "unauthorized"
    assert publisher.messages == []


# --- 400 и 413 -----------------------------------------------------------------------


@pytest.mark.parametrize(
    "content",
    [b'{"events": [', b"[]", b'{"events": {}}', b"{}", b'"events"'],
    ids=["broken-json", "array", "events-object", "no-events", "string"],
)
async def test_bad_body_is_400(client: AsyncClient, content: bytes) -> None:
    response = await client.post(
        "/v1/events", content=content, headers=AUTH | {"Content-Type": "application/json"}
    )

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "bad_request"


async def test_more_than_500_events_is_413(client: AsyncClient, publisher: FakePublisher) -> None:
    response = await post(client, {"events": [event(invocation_id=f"e{i}") for i in range(501)]})

    assert response.status_code == 413
    error = response.json()["error"]
    assert error["code"] == "payload_too_large"
    assert error["field"] == "events"
    assert publisher.messages == []


async def test_body_over_limit_is_413(settings: Settings, publisher: FakePublisher) -> None:
    app = build_app(settings.model_copy(update={"ingest_max_body_bytes": 1024}), publisher)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await post(client, {"events": [event(invocation_id=f"e{i}") for i in range(20)]})

    assert response.status_code == 413
    assert response.json()["error"]["code"] == "payload_too_large"


# --- 202 -----------------------------------------------------------------------------


async def test_accepted_response_has_contract_shape(
    client: AsyncClient, publisher: FakePublisher
) -> None:
    response = await post(client, {"events": [event()]})

    assert response.status_code == 202
    body = response.json()
    assert set(body) == {"accepted", "rejected", "results", "request_id"}
    assert body["accepted"] == 1
    assert body["rejected"] == 0
    assert body["results"] == [
        {"invocation_id": "b02c7e10", "status": "accepted", "reason_code": None, "reason": None}
    ]
    [message] = publisher.messages
    assert str(message.request_id) == body["request_id"]
    assert message.function_id == FUNCTION.id
    assert message.plan_id == FUNCTION.plan_id


async def test_contract_curl_example(client: AsyncClient, publisher: FakePublisher) -> None:
    """Пример с экрана онбординга: без init_ms и status, с vcpu 0.25."""
    body = {
        "events": [
            event(
                invocation_id="test-1",
                duration_ms=120,
                memory_mb=256,
                vcpu=0.25,
                init_ms=...,
                status=...,
            )
        ]
    }

    response = await post(client, body)

    assert response.status_code == 202
    item = publisher.messages[0].items[0]
    assert isinstance(item, AcceptedItem)
    assert item.event.init_ms == 0
    assert item.event.status == "ok"
    assert format(item.event.vcpu, "f") == "0.250"


async def test_start_ts_is_converted_to_utc_milliseconds(
    client: AsyncClient, publisher: FakePublisher
) -> None:
    moment = utc_now() - timedelta(minutes=1)
    local = moment.astimezone(timezone(timedelta(hours=3))).isoformat()  # +03:00, микросекунды

    response = await post(client, {"events": [event(start_ts=local)]})

    assert response.json()["accepted"] == 1
    item = publisher.messages[0].items[0]
    assert isinstance(item, AcceptedItem)
    assert item.event.start_ts == to_utc_ms(moment)
    assert item.event.start_ts.utcoffset() == timedelta(0)


async def test_one_bad_event_does_not_reject_the_batch(
    client: AsyncClient, publisher: FakePublisher
) -> None:
    body = {"events": [event(invocation_id="good"), event(invocation_id="bad", duration_ms=-1)]}

    response = await post(client, body)

    assert response.status_code == 202
    result = response.json()
    assert (result["accepted"], result["rejected"]) == (1, 1)
    assert result["results"][1] == {
        "invocation_id": "bad",
        "status": "rejected",
        "reason_code": "invalid_field",
        "reason": "duration_ms должен быть не меньше 0",
    }
    assert len(publisher.messages[0].items) == 2


async def test_all_rejected_is_still_202(client: AsyncClient) -> None:
    response = await post(client, {"events": [event(duration_ms=-1), event(memory_mb=0)]})

    assert response.status_code == 202
    assert response.json()["accepted"] == 0


@pytest.mark.parametrize(
    ("changes", "reason_code", "reason"),
    [
        ({"invocation_id": "with space"}, "invalid_field", "invocation_id должен содержать"),
        ({"invocation_id": "x" * 65}, "invalid_field", "invocation_id должен содержать"),
        ({"invocation_id": ...}, "invalid_field", "invocation_id обязателен"),
        ({"start_ts": "2026-10-28T13:30:01"}, "invalid_field", "часовой пояс"),
        ({"start_ts": 1761658201}, "invalid_field", "start_ts должен быть строкой"),
        ({"duration_ms": 900_001}, "invalid_field", "duration_ms должен быть не больше 900000"),
        ({"duration_ms": 455.0}, "invalid_field", "duration_ms должен быть целым числом"),
        ({"duration_ms": "455"}, "invalid_field", "duration_ms должен быть целым числом"),
        ({"duration_ms": True}, "invalid_field", "duration_ms должен быть целым числом"),
        ({"init_ms": 60_001}, "invalid_field", "init_ms должен быть не больше 60000"),
        ({"memory_mb": 0}, "invalid_field", "memory_mb должен быть больше 0"),
        ({"vcpu": 0}, "invalid_field", "vcpu должен быть больше 0"),
        ({"vcpu": "0.5"}, "invalid_field", "vcpu должен быть числом"),
        ({"vcpu": 0.1234}, "invalid_field", "vcpu должен иметь не больше 3 знаков"),
        ({"status": "failed"}, "invalid_field", "status должен быть одним из"),
        ({"start_ts": recent(days=-31)}, "too_old", "start_ts старше 30 дней"),
        ({"start_ts": recent(minutes=7)}, "in_future", "start_ts позже чем через 5 минут"),
    ],
)
async def test_event_rules(
    client: AsyncClient, changes: dict[str, Any], reason_code: str, reason: str
) -> None:
    response = await post(client, {"events": [event(**changes)]})

    result = response.json()["results"][0]
    assert result["status"] == "rejected"
    assert result["reason_code"] == reason_code
    assert reason in result["reason"]


async def test_unreadable_invocation_id_is_null(client: AsyncClient) -> None:
    response = await post(client, {"events": [event(invocation_id="bad id", duration_ms=-1), 42]})

    results = response.json()["results"]
    assert [r["invocation_id"] for r in results] == [None, None]
    assert results[1]["reason"] == "событие должно быть объектом"


async def test_empty_batch(client: AsyncClient) -> None:
    response = await post(client, {"events": []})

    assert response.status_code == 202
    assert response.json() | {"request_id": None} == {
        "accepted": 0,
        "rejected": 0,
        "results": [],
        "request_id": None,
    }


async def test_queue_unavailable_is_503(settings: Settings) -> None:
    app = build_app(settings, FakePublisher(fail=True))
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await post(client, {"events": [event()]})

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "unavailable"


@pytest.fixture
async def client(app: FastAPI) -> AsyncIterator[AsyncClient]:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        yield http
