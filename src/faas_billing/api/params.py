"""Общие параметры запросов и их проверки."""

from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import Query
from pydantic import AwareDatetime

from faas_billing.domain.errors import NotFoundError, ValidationFailedError

FromParam = Annotated[
    AwareDatetime, Query(alias="from", description="Начало периода, включительно, ISO 8601")
]
ToParam = Annotated[AwareDatetime, Query(description="Конец периода, не включая, ISO 8601")]
OptionalFromParam = Annotated[
    AwareDatetime | None, Query(alias="from", description="Начало периода, включительно")
]
OptionalToParam = Annotated[AwareDatetime | None, Query(description="Конец периода, не включая")]


def parse_id(value: str, not_found: str) -> UUID:
    """id непрозрачны: строка, которая не UUID, — это просто несуществующий объект (404)."""
    try:
        return UUID(value)
    except ValueError as exc:
        raise NotFoundError(not_found) from exc


def require_order(start: datetime | None, end: datetime | None) -> None:
    if start is not None and end is not None and end <= start:
        raise ValidationFailedError("to должен быть позже from", field="to")
