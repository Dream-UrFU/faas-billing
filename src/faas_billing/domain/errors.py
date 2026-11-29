"""Ошибки предметной области.

Сервисы бросают эти исключения, слой api переводит их в HTTP-ответ формата контракта.
Модуль ничего не знает про HTTP: код ответа выбирает api/errors.py.
"""

from collections.abc import Sequence
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class FieldIssue:
    """Ошибка в одном поле запроса. field — путь через точку: rates.price_per_call."""

    field: str | None
    message: str


class DomainError(Exception):
    """Базовая ошибка. field — поле запроса, к которому относится ошибка, если есть."""

    def __init__(self, message: str, field: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.field = field


class BadRequestError(DomainError):
    """Тело запроса не разбирается или не той формы."""


class UnauthorizedError(DomainError):
    """Нет или неверный ключ функции."""


class PayloadTooLargeError(DomainError):
    """Слишком много событий или слишком большое тело запроса."""


class NotFoundError(DomainError):
    """Нет объекта с таким id."""


class ConflictError(DomainError):
    """Повтор уникального имени функции или плана."""


class ValidationFailedError(DomainError):
    """Нарушено правило в данных запроса (например, valid_from раньше чем через 60 секунд)."""

    def __init__(
        self,
        message: str,
        field: str | None = None,
        *,
        issues: Sequence[FieldIssue] = (),
    ) -> None:
        super().__init__(message, field)
        self.issues: list[FieldIssue] = list(issues) or [FieldIssue(field, message)]


class UnavailableError(DomainError):
    """База данных или очередь недоступна. Запрос можно повторить."""
