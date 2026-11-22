"""Наблюдаемость: структурные логи (structlog) и метрики Prometheus."""

import logging
import sys

import structlog
from prometheus_client import Histogram

HTTP_REQUEST_DURATION = Histogram(
    "http_request_duration_seconds",
    "Время обработки HTTP-запроса",
    ["route", "code"],
)


def configure_logging(level: str, fmt: str) -> None:
    """Настраивает structlog. fmt: json для серверов, console для локальной отладки."""
    shared: list[structlog.typing.Processor] = [
        structlog.contextvars.merge_contextvars,
        structlog.processors.add_log_level,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
    ]
    renderer: list[structlog.typing.Processor]
    if fmt == "json":
        renderer = [structlog.processors.format_exc_info, structlog.processors.JSONRenderer()]
    else:
        renderer = [structlog.dev.ConsoleRenderer()]
    structlog.configure(
        processors=[*shared, *renderer],
        wrapper_class=structlog.make_filtering_bound_logger(
            logging.getLevelNamesMapping()[level.upper()]
        ),
        logger_factory=structlog.PrintLoggerFactory(sys.stdout),
        cache_logger_on_first_use=True,
    )


def get_logger(name: str) -> structlog.typing.FilteringBoundLogger:
    logger: structlog.typing.FilteringBoundLogger = structlog.get_logger(name)
    return logger
