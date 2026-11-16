-- =====================================================================
-- FaaS Billing — схема базы данных
-- PostgreSQL 15+
--
-- Описание таблиц и решений:   docs/database.md
-- Аудит и журнал:              docs/audit.md
--
-- Что гарантирует сама база (а не только код приложения):
--   * дубль события не создаст второе начисление: UNIQUE (function_id, invocation_id);
--   * у принятого события всегда есть начисление, и по тарифу,
--     действовавшему в момент вызова;
--   * у события ровно одно действующее начисление (проверка при COMMIT); исправление —
--     только сторно (зеркальная копия с минусом) + новая ревизия;
--   * события, начисления, версии тарифов и журнал только дописываются;
--   * тариф нельзя поменять задним числом;
--   * закрытый счёт не меняется, итог и хэши считает база;
--   * изменения тарифов, клиентов, функций, ключей и закрытие счёта
--     пишутся в журнал аудита триггерами — «мимо журнала» не получится;
--   * журнал аудита связан в цепочку хэшей SHA-256.
-- =====================================================================

BEGIN;

-- ---------------------------------------------------------------------
-- Настройки
-- ---------------------------------------------------------------------

-- Минимальный запас между созданием версии тарифа (или назначением плана)
-- и началом её действия. Должен быть больше, чем «будущее» окно приёма
-- событий (5 минут на рассинхрон часов), иначе событие, уже посчитанное
-- по старому тарифу, оказалось бы в сроке действия нового.
CREATE FUNCTION billing_min_tariff_lead() RETURNS interval
LANGUAGE sql IMMUTABLE AS $$ SELECT interval '10 minutes' $$;

-- Сколько ждать после конца месяца, прежде чем закрывать счёт.
-- Окно приёма опоздавших событий 72 часа + час запаса.
CREATE FUNCTION billing_finalize_grace() RETURNS interval
LANGUAGE sql IMMUTABLE AS $$ SELECT interval '73 hours' $$;

-- Расчётный период — календарный месяц по UTC.
CREATE FUNCTION billing_period_start(p_at timestamptz) RETURNS date
LANGUAGE sql IMMUTABLE AS $$
    SELECT date_trunc('month', p_at AT TIME ZONE 'UTC')::date
$$;

-- ---------------------------------------------------------------------
-- Общие функции
-- ---------------------------------------------------------------------

-- Запрет изменения строк в append-only таблицах.
CREATE FUNCTION forbid_modification() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'Таблица % только для добавления: операция % запрещена',
        TG_TABLE_NAME, TG_OP
        USING ERRCODE = 'restrict_violation';
END;
$$;

-- Вешает запрет UPDATE/DELETE/TRUNCATE на таблицу.
CREATE FUNCTION make_append_only(p_table regclass) RETURNS void
LANGUAGE plpgsql AS $$
BEGIN
    EXECUTE format(
        'CREATE TRIGGER trg_append_only_row BEFORE UPDATE OR DELETE ON %s
             FOR EACH ROW EXECUTE FUNCTION forbid_modification()', p_table);
    EXECUTE format(
        'CREATE TRIGGER trg_append_only_truncate BEFORE TRUNCATE ON %s
             FOR EACH STATEMENT EXECUTE FUNCTION forbid_modification()', p_table);
END;
$$;

-- ---------------------------------------------------------------------
-- Клиенты и API-ключи
-- Регистрации пользователей нет: клиента и ключ создаёт администратор.
-- Ключ хранится только в виде SHA-256, проверка запроса — по хэшу.
-- ---------------------------------------------------------------------

CREATE TABLE clients (
    id          uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
    name        text        NOT NULL UNIQUE,
    created_at  timestamptz NOT NULL DEFAULT now(),
    archived_at timestamptz
);

CREATE TABLE api_keys (
    id          uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
    client_id   uuid        NOT NULL REFERENCES clients (id),
    key_prefix  varchar(12) NOT NULL,              -- начало ключа, чтобы узнать его в UI
    key_hash    bytea       NOT NULL UNIQUE,       -- sha256(ключ), сам ключ не хранится
    created_at  timestamptz NOT NULL DEFAULT now(),
    revoked_at  timestamptz,
    UNIQUE (id, client_id),                        -- цель составных FK
    CHECK (octet_length(key_hash) = 32)
);

CREATE INDEX ix_api_keys_client ON api_keys (client_id);

-- ---------------------------------------------------------------------
-- Функции (FaaS)
-- ---------------------------------------------------------------------

CREATE TABLE functions (
    id          uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
    client_id   uuid        NOT NULL REFERENCES clients (id),
    name        text        NOT NULL,
    runtime     text        NOT NULL,              -- python3.12, nodejs20, ...
    memory_mb   integer     NOT NULL CHECK (memory_mb BETWEEN 64 AND 16384), -- настройка по умолчанию
    created_at  timestamptz NOT NULL DEFAULT now(),
    archived_at timestamptz,
    UNIQUE (client_id, name),
    UNIQUE (id, client_id)                         -- цель составного FK из usage_events
);

-- ---------------------------------------------------------------------
-- Тарифные планы и их версии
-- Версия тарифа неизменяема. Срок действия версии — от valid_from
-- до valid_from следующей версии того же плана, поэтому старую версию
-- не нужно «закрывать» через UPDATE.
-- ---------------------------------------------------------------------

CREATE TABLE tariff_plans (
    id          uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
    code        text        NOT NULL UNIQUE,       -- 'basic', 'pro'
    name        text        NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now(),
    archived_at timestamptz                        -- архивный план нельзя назначать и менять
);

CREATE TABLE tariff_plan_versions (
    id                      uuid           PRIMARY KEY DEFAULT gen_random_uuid(),
    plan_id                 uuid           NOT NULL REFERENCES tariff_plans (id),
    version                 integer        NOT NULL CHECK (version > 0),
    valid_from              timestamptz    NOT NULL,
    currency                char(3)        NOT NULL DEFAULT 'RUB',

    -- цены (за единицу)
    price_per_invocation    numeric(20,10) NOT NULL CHECK (price_per_invocation >= 0),
    price_per_gb_second     numeric(20,10) NOT NULL CHECK (price_per_gb_second  >= 0),
    price_per_cpu_second    numeric(20,10) NOT NULL CHECK (price_per_cpu_second >= 0),
    price_per_cold_start    numeric(20,10) NOT NULL DEFAULT 0 CHECK (price_per_cold_start >= 0),

    -- правила округления времени
    bill_init_duration      boolean        NOT NULL DEFAULT true,  -- тарифицировать ли время cold start
    billing_granularity_ms  integer        NOT NULL DEFAULT 1   CHECK (billing_granularity_ms > 0),
    min_billed_ms           integer        NOT NULL DEFAULT 1   CHECK (min_billed_ms >= 0),

    params_hash             bytea          NOT NULL,           -- считает триггер, см. tariff_params()
    created_at              timestamptz    NOT NULL DEFAULT now(),
    created_by              text           NOT NULL,

    UNIQUE (plan_id, version),
    UNIQUE (plan_id, valid_from)
);

-- Назначение плана клиенту. Тоже без UPDATE: смена плана — новая строка.
CREATE TABLE client_plan_assignments (
    id          uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
    client_id   uuid        NOT NULL REFERENCES clients (id),
    plan_id     uuid        NOT NULL REFERENCES tariff_plans (id),
    valid_from  timestamptz NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now(),
    created_by  text        NOT NULL,
    UNIQUE (client_id, valid_from)
);

-- Параметры версии тарифа, от которых считается params_hash.
-- Хэш = sha256 от текстового вида этого jsonb.
CREATE FUNCTION tariff_params(v tariff_plan_versions) RETURNS jsonb
LANGUAGE sql IMMUTABLE AS $$
    SELECT jsonb_build_object(
        'plan_id',                v.plan_id,
        'version',                v.version,
        'valid_from_us',          (extract(epoch FROM v.valid_from) * 1000000)::bigint,
        'currency',               v.currency,
        'price_per_invocation',   v.price_per_invocation::text,
        'price_per_gb_second',    v.price_per_gb_second::text,
        'price_per_cpu_second',   v.price_per_cpu_second::text,
        'price_per_cold_start',   v.price_per_cold_start::text,
        'bill_init_duration',     v.bill_init_duration,
        'billing_granularity_ms', v.billing_granularity_ms,
        'min_billed_ms',          v.min_billed_ms)
$$;

CREATE FUNCTION tariff_versions_hash() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    NEW.params_hash := sha256(convert_to(tariff_params(NEW)::text, 'UTF8'));
    RETURN NEW;
END;
$$;

CREATE TRIGGER trg_tpv_hash BEFORE INSERT ON tariff_plan_versions
    FOR EACH ROW EXECUTE FUNCTION tariff_versions_hash();

-- Правила времени для версий тарифа:
--   * версия начинает действовать не раньше, чем через billing_min_tariff_lead();
--   * номера версий идут подряд, и каждая следующая начинается позже предыдущей;
--   * в архивный план версии не добавляются.
-- Для начального наполнения базы задним числом (seed) владелец схемы
-- может временно выключить этот триггер — см. docs/database.md.
CREATE FUNCTION tariff_versions_time_rules() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    v_archived    timestamptz;
    v_last_ver    integer;
    v_last_from   timestamptz;
BEGIN
    -- версии одного плана добавляются по одной
    SELECT archived_at INTO v_archived FROM tariff_plans WHERE id = NEW.plan_id FOR NO KEY UPDATE;
    IF v_archived IS NOT NULL THEN
        RAISE EXCEPTION 'План % в архиве, новые версии запрещены', NEW.plan_id
            USING ERRCODE = 'check_violation';
    END IF;

    NEW.created_at := clock_timestamp();
    IF NEW.valid_from < NEW.created_at + billing_min_tariff_lead() THEN
        RAISE EXCEPTION 'Версия тарифа должна начинать действовать не раньше чем через % (valid_from = %)',
            billing_min_tariff_lead(), NEW.valid_from
            USING ERRCODE = 'check_violation';
    END IF;

    SELECT max(version), max(valid_from) INTO v_last_ver, v_last_from
    FROM tariff_plan_versions WHERE plan_id = NEW.plan_id;
    IF NEW.version <> COALESCE(v_last_ver, 0) + 1 THEN
        RAISE EXCEPTION 'Следующая версия плана должна иметь номер %, а не %',
            COALESCE(v_last_ver, 0) + 1, NEW.version
            USING ERRCODE = 'check_violation';
    END IF;
    IF NEW.valid_from <= v_last_from THEN
        RAISE EXCEPTION 'Версия % должна начинаться позже предыдущей (%)', NEW.version, v_last_from
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER trg_tpv_time_rules BEFORE INSERT ON tariff_plan_versions
    FOR EACH ROW EXECUTE FUNCTION tariff_versions_time_rules();

-- Те же правила для назначения плана клиенту.
CREATE FUNCTION plan_assignments_time_rules() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    v_last_from timestamptz;
BEGIN
    PERFORM 1 FROM clients WHERE id = NEW.client_id FOR NO KEY UPDATE;
    IF EXISTS (SELECT 1 FROM tariff_plans WHERE id = NEW.plan_id AND archived_at IS NOT NULL) THEN
        RAISE EXCEPTION 'План % в архиве, назначать его нельзя', NEW.plan_id
            USING ERRCODE = 'check_violation';
    END IF;

    NEW.created_at := clock_timestamp();
    IF NEW.valid_from < NEW.created_at + billing_min_tariff_lead() THEN
        RAISE EXCEPTION 'План должен начинать действовать не раньше чем через % (valid_from = %)',
            billing_min_tariff_lead(), NEW.valid_from
            USING ERRCODE = 'check_violation';
    END IF;

    SELECT max(valid_from) INTO v_last_from
    FROM client_plan_assignments WHERE client_id = NEW.client_id;
    IF NEW.valid_from <= v_last_from THEN
        RAISE EXCEPTION 'Новое назначение должно начинаться позже предыдущего (%)', v_last_from
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER trg_cpa_time_rules BEFORE INSERT ON client_plan_assignments
    FOR EACH ROW EXECUTE FUNCTION plan_assignments_time_rules();

-- Какая версия тарифа действует для клиента в момент p_at.
-- NULL — у клиента в этот момент нет плана (событие отклоняется).
CREATE FUNCTION tariff_version_at(p_client_id uuid, p_at timestamptz) RETURNS uuid
LANGUAGE sql STABLE AS $$
    SELECT v.id
    FROM (
        SELECT a.plan_id
        FROM client_plan_assignments a
        WHERE a.client_id = p_client_id AND a.valid_from <= p_at
        ORDER BY a.valid_from DESC
        LIMIT 1
    ) cur
    JOIN tariff_plan_versions v ON v.plan_id = cur.plan_id AND v.valid_from <= p_at
    ORDER BY v.valid_from DESC
    LIMIT 1;
$$;

-- ---------------------------------------------------------------------
-- Сырые события вызовов
-- Ключ дедупликации: (function_id, invocation_id).
-- payload_hash отличает честный повтор (тот же хэш) от конфликта
-- (тот же ключ, другие данные).
-- ---------------------------------------------------------------------

CREATE TABLE usage_events (
    id                  bigint      GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    client_id           uuid        NOT NULL REFERENCES clients (id),
    function_id         uuid        NOT NULL,
    invocation_id       text        NOT NULL CHECK (length(invocation_id) BETWEEN 1 AND 128),

    started_at          timestamptz NOT NULL,                  -- время старта, точность до мс
    duration_ms         integer     NOT NULL CHECK (duration_ms >= 0),
    cold_start          boolean     NOT NULL,
    init_duration_ms    integer     NOT NULL DEFAULT 0 CHECK (init_duration_ms >= 0),
    memory_mb           integer     NOT NULL CHECK (memory_mb BETWEEN 64 AND 16384),  -- выделенная память
    max_memory_used_mb  integer              CHECK (max_memory_used_mb >= 0),       -- справочно
    cpu_time_ms         integer     NOT NULL DEFAULT 0 CHECK (cpu_time_ms >= 0),
    status              text        NOT NULL CHECK (status IN ('success', 'error', 'timeout')),

    payload_hash        bytea       NOT NULL CHECK (octet_length(payload_hash) = 32),
    api_key_id          uuid        NOT NULL,                  -- кто прислал
    received_at         timestamptz NOT NULL DEFAULT clock_timestamp(),

    CONSTRAINT uq_usage_events_dedup UNIQUE (function_id, invocation_id),
    UNIQUE (id, client_id),                                    -- цель составного FK из charges
    FOREIGN KEY (function_id, client_id) REFERENCES functions (id, client_id),
    FOREIGN KEY (api_key_id, client_id)  REFERENCES api_keys (id, client_id),
    CHECK (cold_start OR init_duration_ms = 0)
);

CREATE INDEX ix_usage_events_function_time ON usage_events (function_id, started_at);
CREATE INDEX ix_usage_events_client_time   ON usage_events (client_id, started_at);

-- События не принимаются от отозванного ключа, архивной функции или клиента.
CREATE FUNCTION usage_events_check_sources() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF EXISTS (SELECT 1 FROM api_keys WHERE id = NEW.api_key_id AND revoked_at IS NOT NULL) THEN
        RAISE EXCEPTION 'Ключ % отозван', NEW.api_key_id USING ERRCODE = 'check_violation';
    END IF;
    IF EXISTS (SELECT 1 FROM functions WHERE id = NEW.function_id AND archived_at IS NOT NULL) THEN
        RAISE EXCEPTION 'Функция % в архиве', NEW.function_id USING ERRCODE = 'check_violation';
    END IF;
    IF EXISTS (SELECT 1 FROM clients WHERE id = NEW.client_id AND archived_at IS NOT NULL) THEN
        RAISE EXCEPTION 'Клиент % в архиве', NEW.client_id USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER trg_usage_events_sources BEFORE INSERT ON usage_events
    FOR EACH ROW EXECUTE FUNCTION usage_events_check_sources();

-- У каждого принятого события ровно одно действующее начисление
-- (начисление, у которого нет сторно). Проверяется при COMMIT:
--   * новое событие без начисления не сохранится;
--   * сторно без нового начисления (ревизии) в той же транзакции не сохранится.
-- Проверка отложена, чтобы событие, начисление, сторно и новая ревизия
-- вставлялись обычными INSERT в одной транзакции.
CREATE FUNCTION require_one_current_charge() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    -- у usage_events ключ события в поле id, у charges — в event_id
    v_event_id bigint := COALESCE(to_jsonb(NEW) ->> 'event_id', to_jsonb(NEW) ->> 'id')::bigint;
    v_current  integer;
BEGIN
    SELECT count(*) INTO v_current
    FROM charges c
    WHERE c.event_id = v_event_id AND c.kind = 'charge'
      AND NOT EXISTS (SELECT 1 FROM charges r WHERE r.reverses_charge_id = c.id);
    IF v_current <> 1 THEN
        RAISE EXCEPTION 'У события % должно быть ровно одно действующее начисление, сейчас %', v_event_id, v_current
            USING ERRCODE = 'integrity_constraint_violation';
    END IF;
    RETURN NULL;
END;
$$;

-- Счётчик отброшенных повторов. Сами повторы не хранятся,
-- usage_events остаётся неизменной. Обновлять только через
-- INSERT ... ON CONFLICT (event_id) DO UPDATE SET duplicate_count = duplicate_count + 1.
CREATE TABLE event_duplicates (
    event_id        bigint      PRIMARY KEY REFERENCES usage_events (id),
    duplicate_count integer     NOT NULL CHECK (duplicate_count > 0),
    first_seen_at   timestamptz NOT NULL,
    last_seen_at    timestamptz NOT NULL
);

-- События, которые прошли аутентификацию, но не были приняты.
-- Нужны, чтобы ответить клиенту, почему вызов не попал в счёт.
-- Пишутся в отдельной транзакции, чтобы не откатиться вместе с отказом.
CREATE TABLE event_rejections (
    id                bigint      GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    client_id         uuid        NOT NULL REFERENCES clients (id),
    api_key_id        uuid        NOT NULL,
    received_at       timestamptz NOT NULL DEFAULT clock_timestamp(),
    reason_code       text        NOT NULL CHECK (reason_code IN (
                          'validation_error',     -- поля не прошли проверку
                          'unknown_function',     -- функции нет, она чужая или в архиве
                          'out_of_time_window',   -- started_at слишком старый или из будущего
                          'no_tariff',            -- у клиента нет плана на момент вызова
                          'idempotency_conflict'  -- тот же invocation_id, другие данные
                      )),
    details           text,
    payload           jsonb       NOT NULL,
    payload_hash      bytea,
    existing_event_id bigint      REFERENCES usage_events (id),  -- для idempotency_conflict
    FOREIGN KEY (api_key_id, client_id) REFERENCES api_keys (id, client_id),
    CHECK ((reason_code = 'idempotency_conflict') = (existing_event_id IS NOT NULL))
);

CREATE INDEX ix_event_rejections_client_time ON event_rejections (client_id, received_at);
CREATE INDEX ix_event_rejections_existing    ON event_rejections (existing_event_id)
    WHERE existing_event_id IS NOT NULL;

-- ---------------------------------------------------------------------
-- Счета (расчётные периоды)
-- Открытый счёт копит начисления. Закрывается одной командой
--   UPDATE invoices SET status = 'finalized' WHERE id = ...
-- остальное (итоги, хэши, время) заполняет триггер.
-- ---------------------------------------------------------------------

CREATE TABLE invoices (
    id               uuid          PRIMARY KEY DEFAULT gen_random_uuid(),
    client_id        uuid          NOT NULL REFERENCES clients (id),
    period_start     date          NOT NULL,      -- первое число месяца (UTC)
    period_end       date          NOT NULL,      -- первое число следующего месяца, не включительно
    status           text          NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'finalized')),
    currency         char(3)       NOT NULL DEFAULT 'RUB',

    -- заполняются при финализации
    subtotal         numeric,                     -- точная сумма начислений
    total            numeric(20,2) CHECK (total >= 0),  -- округление один раз, на итоге
    content_hash     bytea,                       -- sha256 содержимого, см. invoice_content()
    audit_head_hash  bytea,                       -- вершина журнала аудита на момент закрытия
    finalized_at     timestamptz,

    created_at       timestamptz   NOT NULL DEFAULT now(),
    UNIQUE (client_id, period_start),
    UNIQUE (id, client_id),                       -- цель составного FK из charges
    CHECK (period_start = date_trunc('month', period_start)::date),
    CHECK (period_end = (period_start + interval '1 month')::date),
    CHECK ((status = 'finalized') = (total IS NOT NULL AND subtotal IS NOT NULL AND content_hash IS NOT NULL
                                     AND audit_head_hash IS NOT NULL AND finalized_at IS NOT NULL))
);

-- ---------------------------------------------------------------------
-- Пересчёты и начисления
-- ---------------------------------------------------------------------

-- Пересчёт начислений. Причина обязательна.
CREATE TABLE recalculations (
    id                  uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
    reason              text        NOT NULL CHECK (length(reason) > 0),
    scope               jsonb       NOT NULL,          -- какие события пересчитываются
    rating_algo_version smallint    NOT NULL,
    requested_by        text        NOT NULL,
    created_at          timestamptz NOT NULL DEFAULT now()
);

-- Начисление за один вызов.
-- revision 1 — первичный расчёт. Пересчёт = сторно действующей ревизии
-- (kind = 'reversal', все количества и суммы с минусом — их заполняет
-- триггер) + новое начисление revision + 1.
-- Количества — целые, суммы — numeric без ограничения масштаба.
CREATE TABLE charges (
    id                  bigint      GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    event_id            bigint      NOT NULL,
    client_id           uuid        NOT NULL REFERENCES clients (id),
    invoice_id          uuid        NOT NULL,
    tariff_version_id   uuid        NOT NULL REFERENCES tariff_plan_versions (id),

    revision            integer     NOT NULL CHECK (revision > 0),
    kind                text        NOT NULL CHECK (kind IN ('charge', 'reversal')),
    reverses_charge_id  bigint      UNIQUE,
    recalculation_id    uuid        REFERENCES recalculations (id),

    -- количества (для сторно — со знаком минус)
    invocations         integer     NOT NULL CHECK (invocations IN (-1, 1)),
    cold_starts         integer     NOT NULL CHECK (cold_starts IN (-1, 0, 1)),
    billed_ms           bigint      NOT NULL,              -- после округления по правилам тарифа
    mb_ms               bigint      NOT NULL,              -- memory_mb * billed_ms, точное целое
    cpu_ms              bigint      NOT NULL,

    -- суммы
    amount_invocation   numeric     NOT NULL,
    amount_memory       numeric     NOT NULL,
    amount_cpu          numeric     NOT NULL,
    amount_cold_start   numeric     NOT NULL,
    amount_total        numeric     NOT NULL,

    rating_algo_version smallint    NOT NULL,              -- версия формулы расчёта в коде
    created_at          timestamptz NOT NULL DEFAULT clock_timestamp(),

    UNIQUE (id, event_id),                                 -- цель FK сторно
    FOREIGN KEY (event_id, client_id)           REFERENCES usage_events (id, client_id),
    FOREIGN KEY (invoice_id, client_id)         REFERENCES invoices (id, client_id),
    FOREIGN KEY (reverses_charge_id, event_id)  REFERENCES charges (id, event_id),  -- сторно только своего события
    UNIQUE (event_id, revision, kind),
    CHECK ((kind = 'reversal') = (reverses_charge_id IS NOT NULL)),
    CHECK ((revision = 1 AND kind = 'charge') = (recalculation_id IS NULL)),
    CHECK (amount_total = amount_invocation + amount_memory + amount_cpu + amount_cold_start),
    CHECK (CASE kind
               WHEN 'charge'   THEN invocations = 1  AND billed_ms >= 0 AND mb_ms >= 0 AND cpu_ms >= 0
                                    AND amount_invocation >= 0 AND amount_memory >= 0
                                    AND amount_cpu >= 0 AND amount_cold_start >= 0
               WHEN 'reversal' THEN invocations = -1 AND billed_ms <= 0 AND mb_ms <= 0 AND cpu_ms <= 0
                                    AND amount_total <= 0
           END)
);

CREATE INDEX ix_charges_invoice ON charges (invoice_id);
CREATE INDEX ix_charges_event   ON charges (event_id);

-- Правила начисления:
--   1. сторно копирует сторнируемое начисление с минусом (поля заполняет триггер);
--      сторнировать можно только начисление (не сторно) того же события;
--   2. новая ревизия (revision > 1) — только после сторно предыдущей;
--   3. счёт открыт и это счёт того же клиента за период вызова;
--   4. версия тарифа — та, что действовала в момент вызова, валюта совпадает со счётом.
-- FOR SHARE на счёте конфликтует с блокировкой строки при финализации:
-- начисление либо успевает в счёт до закрытия, либо получает ошибку.
CREATE FUNCTION charges_rules() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    t            charges%ROWTYPE;
    v_started    timestamptz;
    v_inv        invoices%ROWTYPE;
    v_currency   char(3);
BEGIN
    IF NEW.kind = 'reversal' THEN
        SELECT * INTO t FROM charges WHERE id = NEW.reverses_charge_id;
        IF NOT FOUND OR t.kind <> 'charge' OR t.event_id <> NEW.event_id THEN
            RAISE EXCEPTION 'Сторно должно ссылаться на начисление (не сторно) того же события'
                USING ERRCODE = 'check_violation';
        END IF;
        NEW.client_id         := t.client_id;
        NEW.invoice_id        := t.invoice_id;
        NEW.tariff_version_id := t.tariff_version_id;
        NEW.revision          := t.revision;
        NEW.invocations       := -t.invocations;
        NEW.cold_starts       := -t.cold_starts;
        NEW.billed_ms         := -t.billed_ms;
        NEW.mb_ms             := -t.mb_ms;
        NEW.cpu_ms            := -t.cpu_ms;
        NEW.amount_invocation := -t.amount_invocation;
        NEW.amount_memory     := -t.amount_memory;
        NEW.amount_cpu        := -t.amount_cpu;
        NEW.amount_cold_start := -t.amount_cold_start;
        NEW.amount_total      := -t.amount_total;
    ELSIF NEW.revision > 1 THEN
        IF NOT EXISTS (
            SELECT 1 FROM charges c
            JOIN charges r ON r.reverses_charge_id = c.id
            WHERE c.event_id = NEW.event_id AND c.kind = 'charge' AND c.revision = NEW.revision - 1
        ) THEN
            RAISE EXCEPTION 'Ревизия % возможна только после сторно ревизии %', NEW.revision, NEW.revision - 1
                USING ERRCODE = 'check_violation';
        END IF;
    END IF;

    SELECT * INTO v_inv FROM invoices WHERE id = NEW.invoice_id FOR SHARE;
    IF v_inv.status IS DISTINCT FROM 'open' THEN
        RAISE EXCEPTION 'Счёт % не открыт (статус %), начисление в него добавить нельзя',
            NEW.invoice_id, v_inv.status
            USING ERRCODE = 'object_not_in_prerequisite_state';
    END IF;

    SELECT started_at INTO v_started FROM usage_events WHERE id = NEW.event_id;
    IF billing_period_start(v_started) <> v_inv.period_start THEN
        RAISE EXCEPTION 'Вызов от % относится к периоду %, а счёт — к %',
            v_started, billing_period_start(v_started), v_inv.period_start
            USING ERRCODE = 'check_violation';
    END IF;

    IF NEW.tariff_version_id IS DISTINCT FROM tariff_version_at(NEW.client_id, v_started) THEN
        RAISE EXCEPTION 'Начисление должно идти по версии тарифа, действовавшей в момент вызова (%)',
            tariff_version_at(NEW.client_id, v_started)
            USING ERRCODE = 'check_violation';
    END IF;

    SELECT currency INTO v_currency FROM tariff_plan_versions WHERE id = NEW.tariff_version_id;
    IF v_currency <> v_inv.currency THEN
        RAISE EXCEPTION 'Валюта тарифа % не совпадает с валютой счёта %', v_currency, v_inv.currency
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER trg_charges_rules BEFORE INSERT ON charges
    FOR EACH ROW EXECUTE FUNCTION charges_rules();

CREATE CONSTRAINT TRIGGER trg_usage_events_require_charge
    AFTER INSERT ON usage_events
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION require_one_current_charge();

CREATE CONSTRAINT TRIGGER trg_charges_one_current
    AFTER INSERT ON charges
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION require_one_current_charge();

-- Действующие начисления: начисления, у которых нет сторно.
CREATE VIEW current_charges AS
SELECT c.*
FROM charges c
WHERE c.kind = 'charge'
  AND NOT EXISTS (SELECT 1 FROM charges r WHERE r.reverses_charge_id = c.id);

-- Строки счёта: агрегаты по функции и версии тарифа.
-- Начисления неизменяемы, поэтому для закрытого счёта результат не меняется.
CREATE VIEW invoice_lines AS
SELECT c.invoice_id,
       e.function_id,
       c.tariff_version_id,
       sum(c.invocations)  AS invocations,
       sum(c.cold_starts)  AS cold_starts,
       sum(c.billed_ms)    AS billed_ms,
       sum(c.mb_ms)        AS mb_ms,
       sum(c.cpu_ms)       AS cpu_ms,
       sum(c.amount_total) AS amount
FROM charges c
JOIN usage_events e ON e.id = c.event_id
GROUP BY c.invoice_id, e.function_id, c.tariff_version_id;

-- Хэш детализации счёта: все поля каждого начисления и его исходного события
-- (длительность, память, cold start, CPU, версия тарифа, компоненты суммы и т.д.)
-- по порядку id начисления. Изменение любого поля любого вызова меняет хэш,
-- даже если итоги строк счёта остались прежними.
CREATE FUNCTION invoice_events_hash(p_invoice_id uuid) RETURNS text
LANGUAGE sql STABLE AS $$
    SELECT encode(sha256(convert_to(COALESCE(
        string_agg(jsonb_build_array(to_jsonb(c), to_jsonb(e))::text, E'
' ORDER BY c.id),
        ''), 'UTF8')), 'hex')
    FROM charges c
    JOIN usage_events e ON e.id = c.event_id
    WHERE c.invoice_id = p_invoice_id
$$;

-- Содержимое счёта, от которого считается content_hash.
-- content_hash = sha256(invoice_content(...)::text в UTF-8).
-- Включает строки (агрегаты) и events_hash (детализация до вызовов).
CREATE FUNCTION invoice_content(p_invoice_id uuid, p_subtotal numeric, p_total numeric) RETURNS jsonb
LANGUAGE sql STABLE AS $$
    SELECT jsonb_build_object(
        'invoice_id',   i.id,
        'client_id',    i.client_id,
        'period_start', i.period_start,
        'period_end',   i.period_end,
        'currency',     i.currency,
        'lines', COALESCE((
            SELECT jsonb_agg(jsonb_build_object(
                       'function_id',       l.function_id,
                       'tariff_version_id', l.tariff_version_id,
                       'invocations',       l.invocations,
                       'cold_starts',       l.cold_starts,
                       'billed_ms',         l.billed_ms,
                       'mb_ms',             l.mb_ms,
                       'cpu_ms',            l.cpu_ms,
                       'amount',            l.amount::text)
                   ORDER BY l.function_id, l.tariff_version_id)
            FROM invoice_lines l WHERE l.invoice_id = i.id), '[]'::jsonb),
        'events_hash', invoice_events_hash(i.id),
        'subtotal', p_subtotal::text,
        'total',    p_total::text)
    FROM invoices i WHERE i.id = p_invoice_id
$$;

-- Совпадает ли закрытый счёт со своим хэшем.
CREATE FUNCTION invoice_verify(p_invoice_id uuid) RETURNS boolean
LANGUAGE sql STABLE AS $$
    SELECT i.content_hash = sha256(convert_to(invoice_content(i.id, i.subtotal, i.total)::text, 'UTF8'))
    FROM invoices i WHERE i.id = p_invoice_id AND i.status = 'finalized'
$$;

-- Счёт меняется ровно один раз — при финализации. Итоги и хэши считает база.
CREATE FUNCTION invoices_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    v_subtotal numeric;
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'Удалять счета запрещено' USING ERRCODE = 'restrict_violation';
    END IF;
    IF OLD.status = 'finalized' THEN
        RAISE EXCEPTION 'Счёт % уже финализирован и не может меняться', OLD.id
            USING ERRCODE = 'restrict_violation';
    END IF;
    IF NEW.status <> 'finalized'
       OR (NEW.client_id, NEW.period_start, NEW.period_end, NEW.currency)
          IS DISTINCT FROM (OLD.client_id, OLD.period_start, OLD.period_end, OLD.currency) THEN
        RAISE EXCEPTION 'Открытый счёт можно только финализировать: UPDATE invoices SET status = ''finalized'''
            USING ERRCODE = 'restrict_violation';
    END IF;
    IF clock_timestamp() < (OLD.period_end::timestamp AT TIME ZONE 'UTC') + billing_finalize_grace() THEN
        RAISE EXCEPTION 'Период % ещё принимает опоздавшие события, закрыть можно после %',
            OLD.period_start, (OLD.period_end::timestamp AT TIME ZONE 'UTC') + billing_finalize_grace()
            USING ERRCODE = 'object_not_in_prerequisite_state';
    END IF;

    SELECT COALESCE(sum(amount_total), 0) INTO v_subtotal FROM charges WHERE invoice_id = OLD.id;
    NEW.subtotal        := v_subtotal;
    NEW.total           := round(v_subtotal, 2);
    NEW.content_hash    := sha256(convert_to(invoice_content(OLD.id, NEW.subtotal, NEW.total)::text, 'UTF8'));
    NEW.audit_head_hash := COALESCE((SELECT row_hash FROM audit_log ORDER BY seq DESC LIMIT 1), '\x'::bytea);
    NEW.finalized_at    := clock_timestamp();
    RETURN NEW;
END;
$$;

CREATE TRIGGER trg_invoices_guard BEFORE UPDATE OR DELETE ON invoices
    FOR EACH ROW EXECUTE FUNCTION invoices_guard();
CREATE TRIGGER trg_invoices_no_truncate BEFORE TRUNCATE ON invoices
    FOR EACH STATEMENT EXECUTE FUNCTION forbid_modification();

-- ---------------------------------------------------------------------
-- Журнал аудита
-- Цепочка хэшей: row_hash = sha256(prev_hash || канонический JSON строки).
-- seq, prev_hash, row_hash и occurred_at проставляет триггер,
-- приложение их не задаёт.
-- ---------------------------------------------------------------------

CREATE TABLE audit_log (
    id           bigint      GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    seq          bigint      NOT NULL UNIQUE,              -- порядок в цепочке, без пропусков
    occurred_at  timestamptz NOT NULL,
    actor_type   text        NOT NULL CHECK (actor_type IN ('admin', 'api_key', 'system')),
    actor_id     text        NOT NULL,                     -- имя админа / id ключа / имя задания
    action       text        NOT NULL,                     -- 'tariff_version.created', ...
    entity_type  text        NOT NULL,
    entity_id    text        NOT NULL,
    client_id    uuid        REFERENCES clients (id),
    request_id   text,                                     -- X-Request-Id, связывает с логами приложения
    reason       text,
    before_state jsonb,
    after_state  jsonb,
    prev_hash    bytea       NOT NULL,                     -- для первой записи — пустой bytea
    row_hash     bytea       NOT NULL UNIQUE
);

CREATE INDEX ix_audit_entity      ON audit_log (entity_type, entity_id);
CREATE INDEX ix_audit_client_time ON audit_log (client_id, occurred_at);
CREATE INDEX ix_audit_action_time ON audit_log (action, occurred_at);

CREATE FUNCTION audit_row_hash(
    p_prev_hash bytea, p_seq bigint, p_occurred_at timestamptz,
    p_actor_type text, p_actor_id text, p_action text,
    p_entity_type text, p_entity_id text, p_client_id uuid,
    p_request_id text, p_reason text, p_before jsonb, p_after jsonb
) RETURNS bytea
LANGUAGE sql IMMUTABLE AS $$
    SELECT sha256(p_prev_hash || convert_to(
        jsonb_build_array(
            p_seq,
            (extract(epoch FROM p_occurred_at) * 1000000)::bigint,  -- микросекунды UTC
            p_actor_type, p_actor_id, p_action,
            p_entity_type, p_entity_id, p_client_id,
            p_request_id, p_reason, p_before, p_after
        )::text, 'UTF8'));
$$;

CREATE FUNCTION audit_log_chain() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    v_last_seq  bigint;
    v_last_hash bytea;
BEGIN
    -- Записи в журнал идут строго по одной: иначе две транзакции
    -- возьмут один и тот же prev_hash. Журнал пишется редко
    -- (действия админа, конфликты, финализация), поэтому блокировка не мешает.
    PERFORM pg_advisory_xact_lock(hashtext('audit_log_chain'));

    SELECT seq, row_hash INTO v_last_seq, v_last_hash
    FROM audit_log ORDER BY seq DESC LIMIT 1;

    NEW.seq         := COALESCE(v_last_seq, 0) + 1;
    NEW.prev_hash   := COALESCE(v_last_hash, '\x'::bytea);
    NEW.occurred_at := date_trunc('microseconds', clock_timestamp());
    NEW.row_hash    := audit_row_hash(
        NEW.prev_hash, NEW.seq, NEW.occurred_at,
        NEW.actor_type, NEW.actor_id, NEW.action,
        NEW.entity_type, NEW.entity_id, NEW.client_id,
        NEW.request_id, NEW.reason, NEW.before_state, NEW.after_state);
    RETURN NEW;
END;
$$;

CREATE TRIGGER trg_audit_log_chain BEFORE INSERT ON audit_log
    FOR EACH ROW EXECUTE FUNCTION audit_log_chain();

-- Проверка целостности журнала. Пустой результат — цепочка цела.
CREATE FUNCTION audit_verify()
RETURNS TABLE (seq bigint, problem text)
LANGUAGE sql STABLE AS $$
    WITH chain AS (
        SELECT a.*,
               lag(a.seq)      OVER (ORDER BY a.seq) AS prev_seq,
               lag(a.row_hash) OVER (ORDER BY a.seq) AS expected_prev_hash
        FROM audit_log a
    )
    SELECT c.seq,
           CASE
               WHEN c.seq <> COALESCE(c.prev_seq, 0) + 1
                   THEN 'пропуск в seq: после ' || COALESCE(c.prev_seq, 0) || ' идёт ' || c.seq
               WHEN c.prev_hash <> COALESCE(c.expected_prev_hash, '\x'::bytea)
                   THEN 'prev_hash не совпадает с row_hash предыдущей записи'
               ELSE 'row_hash не совпадает с содержимым записи'
           END
    FROM chain c
    WHERE c.seq <> COALESCE(c.prev_seq, 0) + 1
       OR c.prev_hash <> COALESCE(c.expected_prev_hash, '\x'::bytea)
       OR c.row_hash <> audit_row_hash(
              c.prev_hash, c.seq, c.occurred_at,
              c.actor_type, c.actor_id, c.action,
              c.entity_type, c.entity_id, c.client_id,
              c.request_id, c.reason, c.before_state, c.after_state)
    ORDER BY c.seq;
$$;

-- ---------------------------------------------------------------------
-- Автоматическая запись в журнал
-- Кто делает изменение, приложение сообщает в начале транзакции:
--   SET LOCAL app.actor_type = 'admin';      -- admin | api_key | system
--   SET LOCAL app.actor_id   = 'farid';
--   SET LOCAL app.request_id = '...';        -- необязательно
--   SET LOCAL app.reason     = '...';        -- обязательно для части действий
-- Без автора изменение отклоняется.
-- ---------------------------------------------------------------------

CREATE FUNCTION audit_capture() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    v_entity     text  := TG_ARGV[0];
    v_before     jsonb;
    v_after      jsonb := to_jsonb(NEW) - 'key_hash';   -- хэш ключа в журнал не пишем
    v_action     text;
    v_actor_type text  := NULLIF(current_setting('app.actor_type', true), '');
    v_actor_id   text  := NULLIF(current_setting('app.actor_id',   true), '');
    v_request_id text  := NULLIF(current_setting('app.request_id', true), '');
    v_reason     text;
BEGIN
    IF TG_OP = 'INSERT' THEN
        v_action := v_entity || '.created';
    ELSE
        v_before := to_jsonb(OLD) - 'key_hash';
        IF v_before = v_after THEN
            RETURN NULL;
        END IF;
        v_action := CASE
            WHEN v_entity = 'invoice' THEN 'invoice.finalized'
            WHEN v_before ->> 'revoked_at'  IS NULL AND v_after ->> 'revoked_at'  IS NOT NULL THEN v_entity || '.revoked'
            WHEN v_before ->> 'archived_at' IS NULL AND v_after ->> 'archived_at' IS NOT NULL THEN v_entity || '.archived'
            ELSE v_entity || '.updated'
        END;
    END IF;

    IF v_actor_type IS NULL OR v_actor_id IS NULL THEN
        RAISE EXCEPTION 'Действие % без автора: задайте SET LOCAL app.actor_type и app.actor_id', v_action
            USING ERRCODE = 'insufficient_privilege';
    END IF;

    v_reason := COALESCE(v_after ->> 'reason', NULLIF(current_setting('app.reason', true), ''));
    IF v_reason IS NULL AND v_action IN (
        'tariff_version.created', 'plan_assignment.created', 'tariff_plan.archived',
        'client.archived', 'api_key.revoked') THEN
        RAISE EXCEPTION 'Для действия % нужна причина: SET LOCAL app.reason', v_action
            USING ERRCODE = 'check_violation';
    END IF;

    INSERT INTO audit_log (actor_type, actor_id, action, entity_type, entity_id, client_id,
                           request_id, reason, before_state, after_state)
    VALUES (v_actor_type, v_actor_id, v_action, v_entity, v_after ->> 'id',
            (v_after ->> 'client_id')::uuid, v_request_id, v_reason, v_before, v_after);
    RETURN NULL;
END;
$$;

CREATE TRIGGER trg_audit AFTER INSERT OR UPDATE ON clients
    FOR EACH ROW EXECUTE FUNCTION audit_capture('client');
CREATE TRIGGER trg_audit AFTER INSERT OR UPDATE ON api_keys
    FOR EACH ROW EXECUTE FUNCTION audit_capture('api_key');
CREATE TRIGGER trg_audit AFTER INSERT OR UPDATE ON functions
    FOR EACH ROW EXECUTE FUNCTION audit_capture('function');
CREATE TRIGGER trg_audit AFTER INSERT OR UPDATE ON tariff_plans
    FOR EACH ROW EXECUTE FUNCTION audit_capture('tariff_plan');
CREATE TRIGGER trg_audit AFTER INSERT ON tariff_plan_versions
    FOR EACH ROW EXECUTE FUNCTION audit_capture('tariff_version');
CREATE TRIGGER trg_audit AFTER INSERT ON client_plan_assignments
    FOR EACH ROW EXECUTE FUNCTION audit_capture('plan_assignment');
CREATE TRIGGER trg_audit AFTER INSERT ON recalculations
    FOR EACH ROW EXECUTE FUNCTION audit_capture('recalculation');
CREATE TRIGGER trg_audit AFTER UPDATE ON invoices
    FOR EACH ROW EXECUTE FUNCTION audit_capture('invoice');

-- Конфликт идемпотентности: в журнал пишется только первый по событию,
-- чтобы сломанная интеграция не забила журнал одинаковыми записями.
CREATE FUNCTION audit_idempotency_conflict() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.reason_code = 'idempotency_conflict' AND NOT EXISTS (
        SELECT 1 FROM event_rejections r
        WHERE r.existing_event_id = NEW.existing_event_id AND r.id < NEW.id
    ) THEN
        INSERT INTO audit_log (actor_type, actor_id, action, entity_type, entity_id, client_id,
                               request_id, before_state, after_state)
        VALUES ('api_key', NEW.api_key_id::text, 'event.idempotency_conflict', 'usage_event',
                NEW.existing_event_id::text, NEW.client_id,
                NULLIF(current_setting('app.request_id', true), ''),
                (SELECT to_jsonb(e) FROM usage_events e WHERE e.id = NEW.existing_event_id),
                NEW.payload);
    END IF;
    RETURN NULL;
END;
$$;

CREATE TRIGGER trg_audit_conflict AFTER INSERT ON event_rejections
    FOR EACH ROW EXECUTE FUNCTION audit_idempotency_conflict();

-- ---------------------------------------------------------------------
-- Append-only таблицы
-- ---------------------------------------------------------------------

DO $$
DECLARE
    t text;
BEGIN
    FOREACH t IN ARRAY ARRAY[
        'tariff_plan_versions', 'client_plan_assignments', 'usage_events',
        'event_rejections', 'recalculations', 'charges', 'audit_log'
    ] LOOP
        PERFORM make_append_only(t::regclass);
    END LOOP;
END;
$$;

COMMIT;
