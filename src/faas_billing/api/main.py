"""Сборка приложения FastAPI.

Запуск: uvicorn --factory faas_billing.api.main:create_app
Фабрика вместо глобального app: импорт модуля не читает настройки и ничего не подключает,
поэтому тесты собирают приложение со своими настройками и заглушками.
"""

import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from functools import partial

import structlog
from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware

from faas_billing.api.errors import install_error_handlers
from faas_billing.api.routers import (
    audit_log,
    events,
    functions,
    health,
    invoices,
    plans,
    usage,
)
from faas_billing.config import Settings, get_settings
from faas_billing.obs import HTTP_REQUEST_DURATION, configure_logging, get_logger
from faas_billing.queue.codec import max_message_bytes
from faas_billing.queue.connection import connect_nats, ping_nats
from faas_billing.queue.stream import JetStreamPublisher, ensure_stream
from faas_billing.storage.db import create_engine, ping_database

log = get_logger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Соединения с PostgreSQL и NATS создаются один раз при старте и закрываются при остановке."""
    settings: Settings = app.state.settings
    engine = create_engine(settings.database_url, settings.db_pool_size)
    nc = await connect_nats(settings.nats_url, name="faas-billing-api")
    # Сообщение на запрос не может быть больше max_message_bytes (см. queue/codec.py).
    # Если сервер NATS принимает меньше, лучше не стартовать, чем отвечать 413 на валидные пачки.
    needed = max_message_bytes(settings.ingest_max_batch)
    if needed > nc.max_payload:
        await nc.close()
        raise RuntimeError(f"max_payload NATS {nc.max_payload} меньше нужных {needed} байт")
    js = nc.jetstream()
    await ensure_stream(js)
    app.state.engine = engine
    app.state.nats = nc
    app.state.publisher = JetStreamPublisher(js, nc.max_payload)
    app.state.probes = {
        "postgres": partial(ping_database, engine),
        "nats": partial(ping_nats, nc),
    }
    log.info("api_started")
    try:
        yield
    finally:
        await nc.drain()
        await engine.dispose()
        log.info("api_stopped")


async def request_context(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    """request_id в логах и заголовке ответа, время запроса в метрике."""
    request_id = request.headers.get("x-request-id") or uuid.uuid4().hex
    structlog.contextvars.clear_contextvars()
    structlog.contextvars.bind_contextvars(request_id=request_id)
    started = time.perf_counter()
    response = await call_next(request)
    elapsed = time.perf_counter() - started
    route = getattr(request.scope.get("route"), "path", "unmatched")
    HTTP_REQUEST_DURATION.labels(route, str(response.status_code)).observe(elapsed)
    response.headers["X-Request-ID"] = request_id
    log.info(
        "http_request",
        method=request.method,
        route=route,
        status=response.status_code,
        duration_ms=round(elapsed * 1000, 1),
    )
    return response


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(settings.log_level, settings.log_format)
    app = FastAPI(
        title="FaaS-биллинг",
        version="0.1.0",
        description="Бэкенд MVP биллинга FaaS-функций. Контракт: docs/API_CONTRACT.md.",
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_methods=["GET", "POST"],
        allow_headers=["Authorization", "Content-Type", "X-Actor"],
    )
    app.middleware("http")(request_context)
    install_error_handlers(app)
    app.include_router(health.router)
    app.include_router(events.router)
    app.include_router(usage.router)
    app.include_router(functions.router)
    app.include_router(plans.router)
    app.include_router(invoices.router)
    app.include_router(audit_log.router)
    return app
