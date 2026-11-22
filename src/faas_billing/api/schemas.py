"""Pydantic-модели запросов и ответов. Не выходят за пределы слоя api."""

from typing import Literal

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
