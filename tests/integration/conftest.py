"""Интеграционные тесты: настоящие PostgreSQL и NATS JetStream в контейнерах (testcontainers).

Контейнеры поднимаются один раз на сессию, миграции применяются один раз. Перед каждым
тестом таблицы очищаются (TRUNCATE), а стрим NATS пересоздаётся, поэтому тесты не зависят
друг от друга. Нужен запущенный Docker.
"""

from collections.abc import AsyncIterator, Iterator

import pytest
from alembic import command
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from testcontainers.community.postgres import PostgresContainer
from testcontainers.core.container import DockerContainer
from testcontainers.core.wait_strategies import LogMessageWaitStrategy

from faas_billing.storage.tables import ALL_TABLES
from tests.integration.support import alembic_config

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
