"""Единый формат ошибок из контракта.

    {"error": {"code": "...", "message": "...", "field": "...", "details": [...]}}

field и message описывают первую ошибку. details есть только у validation_error.
Сюда сходятся все виды исключений: ошибки валидации FastAPI, HTTPException
(404 на неизвестный путь, 405), доменные ошибки, недоступность БД и очереди, прочие сбои.
"""

from collections.abc import Mapping, Sequence
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import DBAPIError, InterfaceError, OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from starlette.exceptions import HTTPException as StarletteHTTPException

from faas_billing.domain.errors import (
    BadRequestError,
    ConflictError,
    DomainError,
    FieldIssue,
    NotFoundError,
    PayloadTooLargeError,
    UnauthorizedError,
    UnavailableError,
    ValidationFailedError,
)
from faas_billing.obs import get_logger

log = get_logger(__name__)

# Коды из таблицы «Ошибки» контракта. method_not_allowed и internal_error в контракте
# нет, но эти ответы тоже должны быть в общем формате.
CODE_BY_STATUS: dict[int, str] = {
    400: "bad_request",
    401: "unauthorized",
    404: "not_found",
    405: "method_not_allowed",
    409: "conflict",
    413: "payload_too_large",
    422: "validation_error",
    500: "internal_error",
    503: "unavailable",
}

DEFAULT_MESSAGES: dict[int, str] = {
    400: "Тело запроса не разбирается как JSON",
    401: "Нет или неверный ключ функции",
    404: "Не найдено",
    405: "Метод не поддерживается",
    409: "Конфликт",
    413: "Слишком большой запрос",
    500: "Внутренняя ошибка сервера",
    503: "Сервис временно недоступен, повторите запрос",
}

STATUS_BY_DOMAIN_ERROR: dict[type[DomainError], int] = {
    BadRequestError: 400,
    UnauthorizedError: 401,
    PayloadTooLargeError: 413,
    NotFoundError: 404,
    ConflictError: 409,
    ValidationFailedError: 422,
    UnavailableError: 503,
}


def error_response(
    status_code: int,
    message: str,
    field: str | None = None,
    details: Sequence[FieldIssue] | None = None,
    headers: Mapping[str, str] | None = None,
) -> JSONResponse:
    body: dict[str, Any] = {
        "code": CODE_BY_STATUS.get(status_code, "http_error"),
        "message": message,
        "field": field,
    }
    if details is not None:
        body["details"] = [{"field": item.field, "message": item.message} for item in details]
    return JSONResponse(status_code=status_code, content={"error": body}, headers=headers)


# --- Ошибки валидации Pydantic -------------------------------------------------------

_LOCATIONS = {"body", "query", "path", "header", "cookie"}


def format_location(loc: Sequence[str | int]) -> str:
    """Путь поля из loc Pydantic: ("body", "events", 3, "duration_ms") → events[3].duration_ms."""
    parts = list(loc)
    source = parts[0] if parts and parts[0] in _LOCATIONS else None
    if source is not None and len(parts) > 1:
        parts = parts[1:]
    if source == "header" and len(parts) == 1 and isinstance(parts[0], str):
        # FastAPI приводит имена заголовков к нижнему регистру: x-actor → X-Actor.
        return "-".join(word.capitalize() for word in parts[0].split("-"))
    path = ""
    for part in parts:
        if isinstance(part, int):
            path += f"[{part}]"
        else:
            path = f"{path}.{part}" if path else part
    return path


# Тексты для частых ошибок Pydantic. Для остальных берётся исходный текст Pydantic.
_MESSAGE_TEMPLATES: dict[str, str] = {
    "missing": "{field} обязателен",
    "int_type": "{field} должен быть целым числом",
    "int_parsing": "{field} должен быть целым числом",
    "int_from_float": "{field} должен быть целым числом",
    "string_type": "{field} должен быть строкой",
    "bool_type": "{field} должен быть true или false",
    "greater_than": "{field} должен быть больше {gt}",
    "greater_than_equal": "{field} должен быть не меньше {ge}",
    "less_than": "{field} должен быть меньше {lt}",
    "less_than_equal": "{field} должен быть не больше {le}",
    "string_too_short": "{field} должен быть не короче {min_length} символов",
    "string_too_long": "{field} должен быть не длиннее {max_length} символов",
    "string_pattern_mismatch": "{field} не соответствует формату",
    "literal_error": "{field} должен быть одним из: {expected}",
    "enum": "{field} должен быть одним из: {expected}",
    "datetime_type": "{field} должен быть датой и временем ISO 8601",
    "datetime_parsing": "{field} должен быть датой и временем ISO 8601",
    "datetime_from_date_parsing": "{field} должен быть датой и временем ISO 8601",
    "timezone_aware": "{field} должен содержать часовой пояс, например Z",
    "decimal_type": "{field} должен быть числом",
    "decimal_parsing": "{field} должен быть числом",
    "decimal_max_places": "{field} должен иметь не больше {decimal_places} знаков после точки",
    "uuid_type": "{field} должен быть UUID",
    "uuid_parsing": "{field} должен быть UUID",
    "dict_type": "{field} должен быть объектом",
    "model_type": "{field} должен быть объектом",
    "model_attributes_type": "{field} должен быть объектом",
    "list_type": "{field} должен быть массивом",
    "too_short": "{field} должен содержать не меньше {min_length} элементов",
    "too_long": "{field} должен содержать не больше {max_length} элементов",
}


def translate_error(error: Mapping[str, Any], field: str) -> str:
    """Текст ошибки Pydantic по-русски, с именем поля в начале, как в примерах контракта."""
    error_type = str(error.get("type", ""))
    ctx: Mapping[str, Any] = error.get("ctx") or {}
    if error_type == "value_error" and "error" in ctx:
        # Свои валидаторы пишут сказуемое без имени поля: "должен быть не меньше 0".
        return f"{field} {ctx['error']}"
    template = _MESSAGE_TEMPLATES.get(error_type)
    if template is None:
        return f"{field}: {error.get('msg', 'неверное значение')}"
    values = {key: str(value).replace(" or ", " или ") for key, value in ctx.items()}
    try:
        return template.format(field=field, **values)
    except (KeyError, IndexError):
        return f"{field}: {error.get('msg', 'неверное значение')}"


def issues_from_pydantic(errors: Sequence[Mapping[str, Any]]) -> list[FieldIssue]:
    issues = []
    for error in errors:
        field = format_location(error.get("loc", ()))
        issues.append(FieldIssue(field or None, translate_error(error, field or "значение")))
    return issues


# --- Обработчики ---------------------------------------------------------------------
# Starlette требует сигнатуру (Request, Exception), поэтому тип уточняется через isinstance.


async def _on_request_validation(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, RequestValidationError)
    errors = list(exc.errors())
    if any(error.get("type") == "json_invalid" for error in errors):
        return error_response(400, DEFAULT_MESSAGES[400])
    issues = issues_from_pydantic(errors)
    first = issues[0]
    return error_response(422, first.message, first.field, details=issues)


async def _on_http_exception(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, StarletteHTTPException)
    message = DEFAULT_MESSAGES.get(exc.status_code, str(exc.detail))
    return error_response(exc.status_code, message, headers=exc.headers)


async def _on_domain_error(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, DomainError)
    status_code = next(
        (status for cls, status in STATUS_BY_DOMAIN_ERROR.items() if isinstance(exc, cls)),
        500,
    )
    if isinstance(exc, ValidationFailedError):
        return error_response(422, exc.message, exc.field, details=exc.issues)
    headers = {"WWW-Authenticate": "Bearer"} if isinstance(exc, UnauthorizedError) else None
    return error_response(status_code, exc.message, exc.field, headers=headers)


def _is_unavailable(exc: Exception) -> bool:
    """Сбой связи с БД: соединение не открылось, оборвалось или пул исчерпан."""
    if isinstance(exc, OperationalError | InterfaceError | PoolTimeoutError | OSError):
        return True
    return isinstance(exc, DBAPIError) and exc.connection_invalidated


async def _on_infrastructure_error(request: Request, exc: Exception) -> JSONResponse:
    if _is_unavailable(exc):
        log.warning("dependency_unavailable", error=repr(exc))
        return error_response(503, DEFAULT_MESSAGES[503])
    return await _on_unexpected(request, exc)


async def _on_unexpected(request: Request, exc: Exception) -> JSONResponse:
    log.error("unhandled_error", path=request.url.path, exc_info=exc)
    return error_response(500, DEFAULT_MESSAGES[500])


def install_error_handlers(app: FastAPI) -> None:
    app.add_exception_handler(RequestValidationError, _on_request_validation)
    app.add_exception_handler(StarletteHTTPException, _on_http_exception)
    app.add_exception_handler(DomainError, _on_domain_error)
    app.add_exception_handler(DBAPIError, _on_infrastructure_error)
    app.add_exception_handler(PoolTimeoutError, _on_infrastructure_error)
    app.add_exception_handler(OSError, _on_infrastructure_error)
    app.add_exception_handler(Exception, _on_unexpected)
