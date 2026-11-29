"""Начальная схема: тарифы, функции, события, расчёт, агрегат, журнал приёма, аудит.

Все правила данных проверяет сама база: CHECK, UNIQUE, внешние ключи, а таблицы,
которые только дописываются, защищены триггером от UPDATE и DELETE.
Правило «новая версия не раньше чем через 60 секунд» зависит от текущего времени и
проверяется в коде: now() в CHECK PostgreSQL не допускается.

Revision ID: 0001
Revises:
"""

from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def _price_check(table: str, column: str) -> str:
    """Ставка: не меньше 0, меньше 10^10, не больше 10 знаков после точки."""
    return (
        f"CONSTRAINT {table}_{column}_range CHECK ("
        f"{column} >= 0 AND {column} < 10000000000 AND scale({column}) <= 10)"
    )


def _append_only(table: str) -> str:
    return (
        f"CREATE TRIGGER {table}_append_only BEFORE UPDATE OR DELETE ON {table} "
        "FOR EACH ROW EXECUTE FUNCTION forbid_change()"
    )


COST_COLUMNS = ("cost_calls", "cost_duration", "cost_memory", "cost_cpu", "cost_cold_start")
COSTS_NOT_NEGATIVE = " AND ".join(f"{column} >= 0" for column in COST_COLUMNS)

UPGRADE = [
    """
    CREATE FUNCTION forbid_change() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        RAISE EXCEPTION 'таблица % только дописывается, % запрещён', TG_TABLE_NAME, TG_OP
            USING ERRCODE = 'restrict_violation';
    END
    $$
    """,
    """
    CREATE TABLE tariff_plans (
        id          UUID PRIMARY KEY,
        name        TEXT NOT NULL,
        created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
        CONSTRAINT tariff_plans_name_key UNIQUE (name),
        CONSTRAINT tariff_plans_name_length CHECK (char_length(name) BETWEEN 1 AND 64)
    )
    """,
    f"""
    CREATE TABLE tariff_versions (
        id                          UUID PRIMARY KEY,
        plan_id                     UUID NOT NULL REFERENCES tariff_plans (id),
        version                     INTEGER NOT NULL,
        valid_from                  TIMESTAMPTZ NOT NULL,
        price_per_call              NUMERIC NOT NULL,
        price_per_ms                NUMERIC NOT NULL,
        price_per_gb_second         NUMERIC NOT NULL,
        price_per_vcpu_second       NUMERIC NOT NULL,
        rounding_ms                 INTEGER NOT NULL,
        min_duration_ms             INTEGER NOT NULL,
        cold_start_policy           TEXT NOT NULL,
        cold_start_rate_per_second  NUMERIC,
        created_at                  TIMESTAMPTZ NOT NULL DEFAULT now(),
        created_by                  TEXT NOT NULL,
        CONSTRAINT tariff_versions_plan_version_key UNIQUE (plan_id, version),
        CONSTRAINT tariff_versions_plan_valid_from_key UNIQUE (plan_id, valid_from),
        CONSTRAINT tariff_versions_version_positive CHECK (version >= 1),
        {_price_check("tariff_versions", "price_per_call")},
        {_price_check("tariff_versions", "price_per_ms")},
        {_price_check("tariff_versions", "price_per_gb_second")},
        {_price_check("tariff_versions", "price_per_vcpu_second")},
        {_price_check("tariff_versions", "cold_start_rate_per_second")},
        CONSTRAINT tariff_versions_rounding_ms CHECK (rounding_ms BETWEEN 1 AND 1000),
        CONSTRAINT tariff_versions_min_duration_ms CHECK (min_duration_ms BETWEEN 0 AND 60000),
        CONSTRAINT tariff_versions_policy
            CHECK (cold_start_policy IN ('free', 'as_duration', 'separate_rate')),
        -- Ставка за секунду инициализации есть тогда и только тогда, когда политика separate_rate.
        CONSTRAINT tariff_versions_cold_start_rate CHECK (
            (cold_start_policy = 'separate_rate') = (cold_start_rate_per_second IS NOT NULL)
        ),
        CONSTRAINT tariff_versions_created_by CHECK (char_length(created_by) BETWEEN 1 AND 64)
    )
    """,
    _append_only("tariff_versions"),
    """
    CREATE TABLE functions (
        id            UUID PRIMARY KEY,
        name          TEXT NOT NULL,
        plan_id       UUID NOT NULL REFERENCES tariff_plans (id),
        api_key_hash  BYTEA NOT NULL,
        created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
        CONSTRAINT functions_name_key UNIQUE (name),
        CONSTRAINT functions_api_key_hash_key UNIQUE (api_key_hash),
        CONSTRAINT functions_name_format CHECK (name ~ '^[a-z0-9][a-z0-9-]{0,62}$'),
        CONSTRAINT functions_api_key_hash_sha256 CHECK (octet_length(api_key_hash) = 32)
    )
    """,
    "CREATE INDEX functions_created_idx ON functions (created_at, id)",
    """
    CREATE TABLE usage_events (
        function_id    UUID NOT NULL REFERENCES functions (id),
        invocation_id  TEXT NOT NULL,
        start_ts       TIMESTAMPTZ NOT NULL,
        duration_ms    INTEGER NOT NULL,
        init_ms        INTEGER NOT NULL,
        memory_mb      INTEGER NOT NULL,
        vcpu           NUMERIC(9, 3) NOT NULL,
        status         TEXT NOT NULL,
        received_at    TIMESTAMPTZ NOT NULL,
        processed_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
        -- Ключ дедупликации: одно событие на пару (функция, invocation_id).
        CONSTRAINT usage_events_pkey PRIMARY KEY (function_id, invocation_id),
        CONSTRAINT usage_events_invocation_id_format
            CHECK (invocation_id ~ '^[A-Za-z0-9_-]{1,64}$'),
        CONSTRAINT usage_events_duration_ms CHECK (duration_ms BETWEEN 0 AND 900000),
        CONSTRAINT usage_events_init_ms CHECK (init_ms BETWEEN 0 AND 60000),
        CONSTRAINT usage_events_memory_mb CHECK (memory_mb > 0),
        CONSTRAINT usage_events_vcpu CHECK (vcpu > 0),
        CONSTRAINT usage_events_status CHECK (status IN ('ok', 'error'))
    )
    """,
    "CREATE INDEX usage_events_function_start_idx ON usage_events (function_id, start_ts)",
    _append_only("usage_events"),
    f"""
    CREATE TABLE rated_usage (
        function_id        UUID NOT NULL,
        invocation_id      TEXT NOT NULL,
        tariff_version_id  UUID NOT NULL REFERENCES tariff_versions (id),
        billable_exec_ms   INTEGER NOT NULL,
        billable_init_ms   INTEGER NOT NULL,
        gb_seconds         NUMERIC NOT NULL,
        vcpu_seconds       NUMERIC NOT NULL,
        cost_calls         NUMERIC(30, 10) NOT NULL,
        cost_duration      NUMERIC(30, 10) NOT NULL,
        cost_memory        NUMERIC(30, 10) NOT NULL,
        cost_cpu           NUMERIC(30, 10) NOT NULL,
        cost_cold_start    NUMERIC(30, 10) NOT NULL,
        cost_total         NUMERIC(30, 10) NOT NULL,
        CONSTRAINT rated_usage_pkey PRIMARY KEY (function_id, invocation_id),
        CONSTRAINT rated_usage_event_fkey FOREIGN KEY (function_id, invocation_id)
            REFERENCES usage_events (function_id, invocation_id),
        CONSTRAINT rated_usage_billable CHECK (billable_exec_ms >= 0 AND billable_init_ms >= 0),
        CONSTRAINT rated_usage_quantities CHECK (gb_seconds >= 0 AND vcpu_seconds >= 0),
        CONSTRAINT rated_usage_costs CHECK ({COSTS_NOT_NEGATIVE}),
        -- Стоимость события — сумма пяти частей.
        CONSTRAINT rated_usage_total CHECK (
            cost_total = cost_calls + cost_duration + cost_memory + cost_cpu + cost_cold_start
        )
    )
    """,
    "CREATE INDEX rated_usage_version_idx ON rated_usage (tariff_version_id)",
    _append_only("rated_usage"),
    f"""
    CREATE TABLE usage_hourly (
        function_id           UUID NOT NULL REFERENCES functions (id),
        tariff_version_id     UUID NOT NULL REFERENCES tariff_versions (id),
        bucket                TIMESTAMPTZ NOT NULL,
        calls                 BIGINT NOT NULL,
        cold_calls            BIGINT NOT NULL,
        error_calls           BIGINT NOT NULL,
        duration_ms_sum       BIGINT NOT NULL,
        billable_exec_ms_sum  BIGINT NOT NULL,
        billable_init_ms_sum  BIGINT NOT NULL,
        gb_seconds            NUMERIC NOT NULL,
        vcpu_seconds          NUMERIC NOT NULL,
        cost_calls            NUMERIC(38, 10) NOT NULL,
        cost_duration         NUMERIC(38, 10) NOT NULL,
        cost_memory           NUMERIC(38, 10) NOT NULL,
        cost_cpu              NUMERIC(38, 10) NOT NULL,
        cost_cold_start       NUMERIC(38, 10) NOT NULL,
        updated_at            TIMESTAMPTZ NOT NULL DEFAULT now(),
        CONSTRAINT usage_hourly_pkey PRIMARY KEY (function_id, tariff_version_id, bucket),
        -- Начало часа по UTC.
        CONSTRAINT usage_hourly_bucket_is_hour CHECK (
            (bucket AT TIME ZONE 'UTC') = date_trunc('hour', bucket AT TIME ZONE 'UTC')
        ),
        CONSTRAINT usage_hourly_counts CHECK (
            calls >= 0 AND cold_calls BETWEEN 0 AND calls AND error_calls BETWEEN 0 AND calls
        ),
        CONSTRAINT usage_hourly_sums CHECK (
            duration_ms_sum >= 0 AND billable_exec_ms_sum >= 0 AND billable_init_ms_sum >= 0
            AND gb_seconds >= 0 AND vcpu_seconds >= 0
        ),
        CONSTRAINT usage_hourly_costs CHECK ({COSTS_NOT_NEGATIVE})
    )
    """,
    "CREATE INDEX usage_hourly_bucket_idx ON usage_hourly (bucket)",
    """
    CREATE TABLE event_journal (
        id             BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        request_id     UUID NOT NULL,
        item_index     INTEGER NOT NULL,
        received_at    TIMESTAMPTZ NOT NULL,
        function_id    UUID NOT NULL REFERENCES functions (id),
        invocation_id  TEXT,
        start_ts       TIMESTAMPTZ,
        status         TEXT NOT NULL,
        reason_code    TEXT,
        reason         TEXT,
        -- Одна строка на событие запроса: повторная доставка сообщения строк не добавит.
        CONSTRAINT event_journal_request_item_key UNIQUE (request_id, item_index),
        CONSTRAINT event_journal_item_index CHECK (item_index >= 0),
        CONSTRAINT event_journal_status_reason CHECK (
            (status = 'accepted' AND reason_code IS NULL AND reason IS NULL)
            OR (status = 'duplicate' AND reason_code IN ('duplicate', 'conflict')
                AND reason IS NOT NULL)
            OR (status = 'rejected'
                AND reason_code IN ('invalid_field', 'too_old', 'in_future', 'no_plan_version')
                AND reason IS NOT NULL)
        ),
        CONSTRAINT event_journal_counted_has_key CHECK (
            status = 'rejected' OR (invocation_id IS NOT NULL AND start_ts IS NOT NULL)
        )
    )
    """,
    "CREATE INDEX event_journal_received_idx ON event_journal (received_at, id)",
    "CREATE INDEX event_journal_function_idx ON event_journal (function_id, received_at)",
    "CREATE INDEX event_journal_invocation_idx ON event_journal (invocation_id)",
    _append_only("event_journal"),
    """
    CREATE TABLE audit_log (
        id            BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        ts            TIMESTAMPTZ NOT NULL DEFAULT now(),
        actor         TEXT NOT NULL,
        action        TEXT NOT NULL,
        plan_id       UUID NOT NULL REFERENCES tariff_plans (id),
        from_version  INTEGER,
        to_version    INTEGER NOT NULL,
        -- Запись аудита ссылается на существующую версию плана.
        CONSTRAINT audit_log_version_fkey FOREIGN KEY (plan_id, to_version)
            REFERENCES tariff_versions (plan_id, version),
        CONSTRAINT audit_log_actor CHECK (char_length(actor) BETWEEN 1 AND 64),
        CONSTRAINT audit_log_action CHECK (action IN ('plan_version_created')),
        CONSTRAINT audit_log_versions CHECK (from_version IS NULL OR from_version < to_version)
    )
    """,
    "CREATE INDEX audit_log_ts_idx ON audit_log (ts, id)",
    _append_only("audit_log"),
]

DOWNGRADE = [
    "DROP TABLE audit_log",
    "DROP TABLE event_journal",
    "DROP TABLE usage_hourly",
    "DROP TABLE rated_usage",
    "DROP TABLE usage_events",
    "DROP TABLE functions",
    "DROP TABLE tariff_versions",
    "DROP TABLE tariff_plans",
    "DROP FUNCTION forbid_change()",
]


def upgrade() -> None:
    # asyncpg выполняет только по одному запросу за вызов, поэтому список, а не один скрипт.
    for statement in UPGRADE:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE:
        op.execute(statement)
