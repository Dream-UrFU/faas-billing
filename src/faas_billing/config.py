"""Настройки процессов.

Читаются из переменных окружения (и файла `.env`, если он есть) один раз при старте.
Неверное или отсутствующее значение роняет процесс сразу с понятной ошибкой.
"""

from functools import lru_cache
from typing import Annotated, Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


class DatabaseSettings(BaseSettings):
    """Только подключение к БД: этого достаточно миграциям, сиду и сверке."""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    database_url: str = Field(description="postgresql+asyncpg://user:password@host:5432/db")

    @field_validator("database_url")
    @classmethod
    def _require_asyncpg(cls, value: str) -> str:
        if not value.startswith("postgresql+asyncpg://"):
            raise ValueError("DATABASE_URL должен начинаться с postgresql+asyncpg://")
        return value


class Settings(DatabaseSettings):
    """Настройки api и worker."""

    nats_url: str = Field(description="nats://host:4222")
    # В env задаётся через запятую: CORS_ORIGINS=https://billing.example.ru,http://localhost:5173
    cors_origins: Annotated[list[str], NoDecode] = ["http://localhost:5173"]
    db_pool_size: int = Field(default=10, ge=1)
    log_level: Literal["debug", "info", "warning", "error"] = "info"
    log_format: Literal["json", "console"] = "json"

    # Приём событий.
    ingest_max_batch: int = Field(default=500, ge=1)
    ingest_max_body_bytes: int = Field(default=1_048_576, ge=1024)

    # Воркер.
    worker_batch_events: int = Field(default=2000, ge=1)
    worker_fetch_messages: int = Field(default=20, ge=1)
    worker_fetch_wait_seconds: float = Field(default=0.5, gt=0)
    worker_metrics_port: int = Field(default=9100, ge=0)
    tariff_cache_refresh_seconds: float = Field(default=10, gt=0)

    @field_validator("nats_url")
    @classmethod
    def _require_nats_scheme(cls, value: str) -> str:
        if not value.startswith(("nats://", "tls://")):
            raise ValueError("NATS_URL должен начинаться с nats:// или tls://")
        return value

    @field_validator("cors_origins", mode="before")
    @classmethod
    def _split_origins(cls, value: object) -> object:
        if isinstance(value, str):
            return [item.strip() for item in value.split(",") if item.strip()]
        return value

    @field_validator("log_level", "log_format", mode="before")
    @classmethod
    def _lowercase(cls, value: object) -> object:
        return value.lower() if isinstance(value, str) else value


@lru_cache
def get_settings() -> Settings:
    """Настройки процесса. Создаются при первом вызове и дальше не меняются."""
    return Settings()
