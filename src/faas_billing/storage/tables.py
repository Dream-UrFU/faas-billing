"""Таблицы для запросов (SQLAlchemy Core).

Схему в БД создаёт миграция migrations/versions/0001_initial.py: там же все CHECK,
внешние ключи и триггеры. Здесь описаны столбцы, ключи и индексы. Тест
tests/integration/test_schema.py сверяет это описание с базой после миграции.
"""

from sqlalchemy import (
    BigInteger,
    Column,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Identity,
    Index,
    Integer,
    LargeBinary,
    MetaData,
    Numeric,
    PrimaryKeyConstraint,
    Table,
    Text,
    UniqueConstraint,
    Uuid,
    func,
)

metadata = MetaData()


def _timestamp(name: str, *, nullable: bool = False, default_now: bool = False) -> Column[object]:
    return Column(
        name,
        DateTime(timezone=True),
        nullable=nullable,
        server_default=func.now() if default_now else None,
    )


def _cost_columns(precision: int) -> list[Column[object]]:
    return [
        Column(name, Numeric(precision, 10), nullable=False)
        for name in ("cost_calls", "cost_duration", "cost_memory", "cost_cpu", "cost_cold_start")
    ]


tariff_plans = Table(
    "tariff_plans",
    metadata,
    Column("id", Uuid, primary_key=True),
    Column("name", Text, nullable=False),
    _timestamp("created_at", default_now=True),
    UniqueConstraint("name", name="tariff_plans_name_key"),
)

# Версии неизменяемы: только INSERT (UPDATE и DELETE запрещены триггером).
# Ставки хранятся в NUMERIC без масштаба: "0.0000002" возвращается как введено.
tariff_versions = Table(
    "tariff_versions",
    metadata,
    Column("id", Uuid, primary_key=True),
    Column("plan_id", Uuid, ForeignKey("tariff_plans.id"), nullable=False),
    Column("version", Integer, nullable=False),
    _timestamp("valid_from"),
    Column("price_per_call", Numeric, nullable=False),
    Column("price_per_ms", Numeric, nullable=False),
    Column("price_per_gb_second", Numeric, nullable=False),
    Column("price_per_vcpu_second", Numeric, nullable=False),
    Column("rounding_ms", Integer, nullable=False),
    Column("min_duration_ms", Integer, nullable=False),
    Column("cold_start_policy", Text, nullable=False),
    Column("cold_start_rate_per_second", Numeric, nullable=True),
    _timestamp("created_at", default_now=True),
    Column("created_by", Text, nullable=False),
    UniqueConstraint("plan_id", "version", name="tariff_versions_plan_version_key"),
    UniqueConstraint("plan_id", "valid_from", name="tariff_versions_plan_valid_from_key"),
)

functions = Table(
    "functions",
    metadata,
    Column("id", Uuid, primary_key=True),
    Column("name", Text, nullable=False),
    Column("plan_id", Uuid, ForeignKey("tariff_plans.id"), nullable=False),
    # sha256 от API-ключа. Сам ключ не хранится.
    Column("api_key_hash", LargeBinary, nullable=False),
    _timestamp("created_at", default_now=True),
    UniqueConstraint("name", name="functions_name_key"),
    UniqueConstraint("api_key_hash", name="functions_api_key_hash_key"),
)
Index("functions_created_idx", functions.c.created_at, functions.c.id)

# Сырые события, только INSERT. Первичный ключ (function_id, invocation_id) — это и есть
# дедупликация: второй INSERT того же ключа не пройдёт.
usage_events = Table(
    "usage_events",
    metadata,
    Column("function_id", Uuid, ForeignKey("functions.id"), nullable=False),
    Column("invocation_id", Text, nullable=False),
    _timestamp("start_ts"),
    Column("duration_ms", Integer, nullable=False),
    Column("init_ms", Integer, nullable=False),
    Column("memory_mb", Integer, nullable=False),
    Column("vcpu", Numeric(9, 3), nullable=False),
    Column("status", Text, nullable=False),
    _timestamp("received_at"),
    _timestamp("processed_at", default_now=True),
    PrimaryKeyConstraint("function_id", "invocation_id", name="usage_events_pkey"),
)
Index("usage_events_function_start_idx", usage_events.c.function_id, usage_events.c.start_ts)

# Результат расчёта, 1:1 с событием: версия тарифа, тарифицируемое время и пять частей
# стоимости по 10 знаков. Только INSERT.
rated_usage = Table(
    "rated_usage",
    metadata,
    Column("function_id", Uuid, nullable=False),
    Column("invocation_id", Text, nullable=False),
    Column("tariff_version_id", Uuid, ForeignKey("tariff_versions.id"), nullable=False),
    Column("billable_exec_ms", Integer, nullable=False),
    Column("billable_init_ms", Integer, nullable=False),
    Column("gb_seconds", Numeric, nullable=False),
    Column("vcpu_seconds", Numeric, nullable=False),
    *_cost_columns(30),
    Column("cost_total", Numeric(30, 10), nullable=False),
    PrimaryKeyConstraint("function_id", "invocation_id", name="rated_usage_pkey"),
    ForeignKeyConstraint(
        ["function_id", "invocation_id"],
        ["usage_events.function_id", "usage_events.invocation_id"],
        name="rated_usage_event_fkey",
    ),
)
Index("rated_usage_version_idx", rated_usage.c.tariff_version_id)

# Часовой агрегат: всё, что нужно сводке, ряду, топу и счёту, без чтения сырых событий.
# Обновляется в той же транзакции, что и вставка событий.
usage_hourly = Table(
    "usage_hourly",
    metadata,
    Column("function_id", Uuid, ForeignKey("functions.id"), nullable=False),
    Column("tariff_version_id", Uuid, ForeignKey("tariff_versions.id"), nullable=False),
    _timestamp("bucket"),
    Column("calls", BigInteger, nullable=False),
    Column("cold_calls", BigInteger, nullable=False),
    Column("error_calls", BigInteger, nullable=False),
    Column("duration_ms_sum", BigInteger, nullable=False),
    Column("billable_exec_ms_sum", BigInteger, nullable=False),
    Column("billable_init_ms_sum", BigInteger, nullable=False),
    Column("gb_seconds", Numeric, nullable=False),
    Column("vcpu_seconds", Numeric, nullable=False),
    *_cost_columns(38),
    _timestamp("updated_at", default_now=True),
    PrimaryKeyConstraint("function_id", "tariff_version_id", "bucket", name="usage_hourly_pkey"),
)
Index("usage_hourly_bucket_idx", usage_hourly.c.bucket)

# Журнал приёма: каждое пришедшее событие и его судьба. Строка однозначно задаётся
# парой (request_id, item_index), поэтому повторная доставка сообщения не добавит строк.
event_journal = Table(
    "event_journal",
    metadata,
    Column("id", BigInteger, Identity(always=True), primary_key=True),
    Column("request_id", Uuid, nullable=False),
    Column("item_index", Integer, nullable=False),
    _timestamp("received_at"),
    Column("function_id", Uuid, ForeignKey("functions.id"), nullable=False),
    Column("invocation_id", Text, nullable=True),
    _timestamp("start_ts", nullable=True),
    Column("status", Text, nullable=False),
    Column("reason_code", Text, nullable=True),
    Column("reason", Text, nullable=True),
    UniqueConstraint("request_id", "item_index", name="event_journal_request_item_key"),
)
Index("event_journal_received_idx", event_journal.c.received_at, event_journal.c.id)
Index("event_journal_function_idx", event_journal.c.function_id, event_journal.c.received_at)
Index("event_journal_invocation_idx", event_journal.c.invocation_id)

audit_log = Table(
    "audit_log",
    metadata,
    Column("id", BigInteger, Identity(always=True), primary_key=True),
    _timestamp("ts", default_now=True),
    Column("actor", Text, nullable=False),
    Column("action", Text, nullable=False),
    Column("plan_id", Uuid, ForeignKey("tariff_plans.id"), nullable=False),
    Column("from_version", Integer, nullable=True),
    Column("to_version", Integer, nullable=False),
    ForeignKeyConstraint(
        ["plan_id", "to_version"],
        ["tariff_versions.plan_id", "tariff_versions.version"],
        name="audit_log_version_fkey",
    ),
)
Index("audit_log_ts_idx", audit_log.c.ts, audit_log.c.id)

ALL_TABLES = (
    "audit_log",
    "event_journal",
    "usage_hourly",
    "rated_usage",
    "usage_events",
    "functions",
    "tariff_versions",
    "tariff_plans",
)
