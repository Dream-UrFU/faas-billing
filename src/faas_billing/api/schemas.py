"""Pydantic-модели запросов и ответов. Не выходят за пределы слоя api."""

from typing import Literal
from uuid import UUID

from pydantic import BaseModel


class ErrorDetailOut(BaseModel):
    field: str | None
    message: str


class ErrorBodyOut(BaseModel):
    code: str
    message: str
    field: str | None
    # Есть только у validation_error: все ошибки сразу, чтобы подсветить несколько полей.
    details: list[ErrorDetailOut] | None = None


class ErrorOut(BaseModel):
    error: ErrorBodyOut


class HealthOut(BaseModel):
    status: Literal["ok"]


class ReadyOut(BaseModel):
    status: Literal["ok"]
    checks: dict[str, Literal["ok"]]


# --- 0. POST /v1/events ---------------------------------------------------------------


class IngestResultOut(BaseModel):
    invocation_id: str | None
    status: Literal["accepted", "rejected"]
    reason_code: str | None
    reason: str | None


class IngestOut(BaseModel):
    accepted: int
    rejected: int
    results: list[IngestResultOut]
    # Нового поля нет в контракте, контракт разрешает добавлять поля в ответы.
    request_id: UUID
