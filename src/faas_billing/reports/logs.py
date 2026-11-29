"""Записи журнала приёма (эндпоинт 15) и журнала аудита (эндпоинт 16)."""

from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from uuid import UUID


@dataclass(frozen=True, slots=True, kw_only=True)
class JournalFilter:
    function_id: UUID | None = None
    status: Literal["accepted", "duplicate", "rejected"] | None = None
    start: datetime | None = None  # по received_at
    end: datetime | None = None
    invocation_id: str | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class JournalView:
    id: int
    received_at: datetime
    invocation_id: str | None
    function_id: UUID
    function_name: str
    start_ts: datetime | None
    status: str
    reason_code: str | None
    reason: str | None


@dataclass(frozen=True, slots=True, kw_only=True)
class AuditEntryView:
    id: int
    ts: datetime
    actor: str
    action: str
    plan_id: UUID
    plan_name: str
    from_version: int | None
    to_version: int
