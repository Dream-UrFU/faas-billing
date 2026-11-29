"""Зависимости FastAPI. Ресурсы процесса создаются в lifespan и лежат в app.state.

Тесты подменяют их через app.dependency_overrides.
"""

from collections.abc import Awaitable, Callable, Mapping
from typing import Annotated

from fastapi import Depends, Header, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from faas_billing.catalog.keys import hash_api_key
from faas_billing.config import Settings
from faas_billing.domain.errors import UnauthorizedError
from faas_billing.domain.models import FunctionAuth
from faas_billing.ingest.service import Publisher
from faas_billing.storage.catalog_store import PgCatalogStore
from faas_billing.storage.reports_store import PgReportsStore

# Проверка готовности для /readyz: True, если зависимость отвечает.
Probe = Callable[[], Awaitable[bool]]

DEFAULT_ACTOR = "operator"
MAX_ACTOR_LENGTH = 64

_bearer = HTTPBearer(auto_error=False, description="API-ключ функции: fb_live_...")


def get_probes(request: Request) -> Mapping[str, Probe]:
    probes: Mapping[str, Probe] = request.app.state.probes
    return probes


def get_settings_dep(request: Request) -> Settings:
    settings: Settings = request.app.state.settings
    return settings


def get_publisher(request: Request) -> Publisher:
    publisher: Publisher = request.app.state.publisher
    return publisher


def get_catalog(request: Request) -> PgCatalogStore:
    return PgCatalogStore(request.app.state.engine)


def get_reports(request: Request) -> PgReportsStore:
    return PgReportsStore(request.app.state.engine)


async def authenticate_function(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
    catalog: Annotated[PgCatalogStore, Depends(get_catalog)],
) -> FunctionAuth:
    """Функция по заголовку Authorization: Bearer <api_key>. Нет или неверный ключ: 401."""
    if credentials is None or not credentials.credentials.strip():
        raise UnauthorizedError("Нет ключа функции: нужен заголовок Authorization: Bearer <key>")
    function = await catalog.find_function_by_key_hash(
        hash_api_key(credentials.credentials.strip())
    )
    if function is None:
        raise UnauthorizedError("Неверный ключ функции")
    return function


def get_actor(
    x_actor: Annotated[
        str | None,
        Header(max_length=MAX_ACTOR_LENGTH, description="Кто выполняет действие, для аудита"),
    ] = None,
) -> str:
    """Автор изменения из заголовка X-Actor. Без заголовка или с пустым — operator."""
    return x_actor.strip() if x_actor and x_actor.strip() else DEFAULT_ACTOR
