"""Общие фикстуры.

API-тесты гоняют приложение через httpx.ASGITransport без запуска lifespan, поэтому
настоящие PostgreSQL и NATS им не нужны: зависимости подменяются через dependency_overrides.
"""

from collections.abc import AsyncIterator, Mapping

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from faas_billing.api.deps import Probe, get_probes
from faas_billing.api.main import create_app
from faas_billing.config import Settings


@pytest.fixture
def settings() -> Settings:
    return Settings(
        _env_file=None,
        database_url="postgresql+asyncpg://billing:billing@localhost:5432/billing",
        nats_url="nats://localhost:4222",
        log_format="console",
    )


@pytest.fixture
def probe_results() -> dict[str, bool | Exception]:
    """Что вернут проверки /readyz. Тест может поменять значения до запроса."""
    return {"postgres": True, "nats": True}


def _probe(result: bool | Exception) -> Probe:
    async def probe() -> bool:
        if isinstance(result, Exception):
            raise result
        return result

    return probe


@pytest.fixture
def app(settings: Settings, probe_results: dict[str, bool | Exception]) -> FastAPI:
    application = create_app(settings)

    def fake_probes() -> Mapping[str, Probe]:
        return {name: _probe(result) for name, result in probe_results.items()}

    application.dependency_overrides[get_probes] = fake_probes
    return application


@pytest.fixture
async def client(app: FastAPI) -> AsyncIterator[AsyncClient]:
    # raise_app_exceptions=False: тест на 500 должен получить ответ, а не исключение.
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as http:
        yield http
