"""Общие фикстуры.

- API-тесты (tests/api) гоняют приложение через httpx.ASGITransport без lifespan:
  БД и очередь подменяются через dependency_overrides.
- Интеграционные и сквозные тесты (tests/integration, tests/e2e) поднимают настоящие
  PostgreSQL и NATS JetStream в контейнерах (testcontainers). Контейнеры стартуют один раз
  на сессию и только если тест их запросил; миграции применяются один раз; перед каждым
  тестом таблицы очищаются. Нужен запущенный Docker.
"""

from collections.abc import AsyncIterator, Iterator, Mapping

import pytest
from alembic import command
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from testcontainers.community.postgres import PostgresContainer
from testcontainers.core.container import DockerContainer
from testcontainers.core.wait_strategies import LogMessageWaitStrategy

from faas_billing.api.deps import Probe, get_probes
from faas_billing.api.main import create_app
from faas_billing.config import Settings
from faas_billing.storage.tables import ALL_TABLES
from tests.integration.support import alembic_config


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


# --- Настоящие PostgreSQL и NATS ----------------------------------------------------

POSTGRES_IMAGE = "postgres:16-alpine"
NATS_IMAGE = "nats:2.10-alpine"


@pytest.fixture(scope="session")
def postgres_container() -> Iterator[PostgresContainer]:
    with PostgresContainer(
        POSTGRES_IMAGE, username="billing", password="billing", dbname="billing", driver="asyncpg"
    ) as container:
        yield container


@pytest.fixture(scope="session")
def database_url(postgres_container: PostgresContainer) -> str:
    """Адрес базы с применёнными миграциями."""
    url: str = postgres_container.get_connection_url()
    command.upgrade(alembic_config(url), "head")
    return url


@pytest.fixture(scope="session")
def nats_url() -> Iterator[str]:
    container = (
        DockerContainer(NATS_IMAGE)
        .with_command("-js")
        .with_exposed_ports(4222)
        .waiting_for(LogMessageWaitStrategy("Server is ready"))
    )
    with container:
        host = container.get_container_host_ip()
        port = container.get_exposed_port(4222)
        yield f"nats://{host}:{port}"


@pytest.fixture
async def engine(database_url: str) -> AsyncIterator[AsyncEngine]:
    """Движок к чистой базе: все таблицы очищены перед тестом."""
    db = create_async_engine(database_url)
    async with db.begin() as conn:
        await conn.execute(text(f"TRUNCATE {', '.join(ALL_TABLES)} RESTART IDENTITY CASCADE"))
    yield db
    await db.dispose()


@pytest.fixture
def api_app(engine: AsyncEngine, database_url: str) -> FastAPI:
    """Приложение на настоящей БД. Эндпоинтам 1–16, кроме приёма, очередь не нужна,
    поэтому lifespan не запускается, а движок кладётся в app.state напрямую."""
    settings = Settings(
        _env_file=None,
        database_url=database_url,
        nats_url="nats://not-used:4222",
        log_format="console",
    )
    app = create_app(settings)
    app.state.engine = engine
    return app


@pytest.fixture
async def api(api_app: FastAPI) -> AsyncIterator[AsyncClient]:
    transport = ASGITransport(app=api_app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        yield client
