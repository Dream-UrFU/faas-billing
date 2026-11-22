"""Подключение к PostgreSQL через SQLAlchemy 2.0 (async, Core) и asyncpg."""

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

# Сколько ждать установки соединения. По умолчанию asyncpg ждёт 60 секунд,
# и при упавшей БД запрос висел бы минуту вместо быстрого ответа 503.
CONNECT_TIMEOUT_SECONDS = 5


def create_engine(database_url: str, pool_size: int) -> AsyncEngine:
    return create_async_engine(
        database_url,
        pool_size=pool_size,
        pool_pre_ping=True,
        connect_args={"timeout": CONNECT_TIMEOUT_SECONDS},
    )


async def ping_database(engine: AsyncEngine) -> bool:
    """Проверка для /readyz: соединение открывается и выполняет запрос."""
    async with engine.connect() as conn:
        await conn.execute(text("SELECT 1"))
    return True
