import pytest
from pydantic import ValidationError

from faas_billing.config import Settings

DB = "postgresql+asyncpg://billing:billing@localhost:5432/billing"
NATS = "nats://localhost:4222"


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("DATABASE_URL", "NATS_URL", "CORS_ORIGINS", "LOG_LEVEL", "LOG_FORMAT"):
        monkeypatch.delenv(name, raising=False)


def test_reads_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", DB)
    monkeypatch.setenv("NATS_URL", NATS)
    monkeypatch.setenv("CORS_ORIGINS", "https://billing.example.ru, http://localhost:5173")
    monkeypatch.setenv("LOG_LEVEL", "DEBUG")

    settings = Settings(_env_file=None)

    assert settings.database_url == DB
    assert settings.cors_origins == ["https://billing.example.ru", "http://localhost:5173"]
    assert settings.log_level == "debug"


def test_defaults() -> None:
    settings = Settings(_env_file=None, database_url=DB, nats_url=NATS)
    assert settings.cors_origins == ["http://localhost:5173"]
    assert settings.log_format == "json"


def test_missing_required_values_fail_fast() -> None:
    with pytest.raises(ValidationError) as caught:
        Settings(_env_file=None)
    missing = {error["loc"][0] for error in caught.value.errors()}
    assert missing == {"database_url", "nats_url"}


def test_database_url_must_use_asyncpg() -> None:
    with pytest.raises(ValidationError, match="postgresql\\+asyncpg"):
        Settings(_env_file=None, database_url="postgresql://x@y/z", nats_url=NATS)
