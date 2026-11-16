-- Проверки схемы на живой базе.
-- Запуск на пустой базе после db/schema.sql (от имени владельца схемы):
--   psql -v ON_ERROR_STOP=1 -f db/schema.sql -f db/tests/schema_test.sql
-- Каждая проверка либо печатает «ok: ...», либо останавливает скрипт с «ПРОВАЛ: ...».

\set QUIET on
\pset tuples_only on
\pset format unaligned
SET client_min_messages = warning;

-- Утверждение «эта команда должна упасть с таким SQLSTATE».
CREATE FUNCTION pg_temp.expect_error(p_sql text, p_sqlstate text, p_what text) RETURNS void
LANGUAGE plpgsql AS $$
BEGIN
    EXECUTE p_sql;
    RAISE EXCEPTION 'ПРОВАЛ: %: команда прошла, а должна была упасть', p_what;
EXCEPTION
    WHEN OTHERS THEN
        IF SQLERRM LIKE 'ПРОВАЛ:%' THEN RAISE; END IF;
        IF SQLSTATE <> p_sqlstate THEN
            RAISE EXCEPTION 'ПРОВАЛ: %: ждали %, получили % (%)', p_what, p_sqlstate, SQLSTATE, SQLERRM;
        END IF;
        RAISE NOTICE 'ok: %', p_what;
END;
$$;

CREATE FUNCTION pg_temp.expect(p_ok boolean, p_what text) RETURNS void
LANGUAGE plpgsql AS $$
BEGIN
    IF p_ok IS NOT TRUE THEN
        RAISE EXCEPTION 'ПРОВАЛ: %', p_what;
    END IF;
    RAISE NOTICE 'ok: %', p_what;
END;
$$;

SET client_min_messages = notice;
SET TIME ZONE 'UTC';

-- Автор изменений для журнала аудита (в приложении — SET LOCAL в каждой транзакции).
SET app.actor_type = 'admin';
SET app.actor_id   = 'test';
SET app.reason     = 'начальные данные теста';

-- Старый период: позапрошлый месяц, его уже можно закрывать.
SELECT billing_period_start(now() - interval '2 months') AS old_period,
       billing_period_start(now())                       AS cur_period
\gset

-- ---------------------------------------------------------------------
-- Данные
-- ---------------------------------------------------------------------

INSERT INTO clients (id, name) VALUES
    ('00000000-0000-0000-0000-00000000c001', 'acme'),
    ('00000000-0000-0000-0000-00000000c002', 'globex');

INSERT INTO api_keys (id, client_id, key_prefix, key_hash) VALUES
    ('00000000-0000-0000-0000-00000000a001', '00000000-0000-0000-0000-00000000c001', 'fb_ac', sha256('acme-secret')),
    ('00000000-0000-0000-0000-00000000a002', '00000000-0000-0000-0000-00000000c002', 'fb_gl', sha256('globex-secret')),
    ('00000000-0000-0000-0000-00000000a003', '00000000-0000-0000-0000-00000000c001', 'fb_ac2', sha256('acme-old'));

INSERT INTO functions (id, client_id, name, runtime, memory_mb) VALUES
    ('00000000-0000-0000-0000-00000000f001', '00000000-0000-0000-0000-00000000c001', 'resize-image', 'python3.12', 512),
    ('00000000-0000-0000-0000-00000000f002', '00000000-0000-0000-0000-00000000c002', 'send-mail',    'nodejs20',   128);

INSERT INTO tariff_plans (id, code, name) VALUES
    ('00000000-0000-0000-0000-0000000000b1', 'basic', 'Базовый'),
    ('00000000-0000-0000-0000-0000000000b2', 'legacy', 'Старый');

-- Тариф с 2020 года — задним числом, поэтому как при seed: владелец схемы
-- временно выключает правила времени.
ALTER TABLE tariff_plan_versions    DISABLE TRIGGER trg_tpv_time_rules;
ALTER TABLE client_plan_assignments DISABLE TRIGGER trg_cpa_time_rules;

INSERT INTO tariff_plan_versions (id, plan_id, version, valid_from,
        price_per_invocation, price_per_gb_second, price_per_cpu_second, price_per_cold_start,
        params_hash, created_by)
VALUES ('00000000-0000-0000-0000-0000000000e1', '00000000-0000-0000-0000-0000000000b1', 1, '2020-01-01Z',
        0.0000020000, 0.0000166667, 0.0000100000, 0.0001000000, '\x', 'admin');

INSERT INTO client_plan_assignments (client_id, plan_id, valid_from, created_by) VALUES
    ('00000000-0000-0000-0000-00000000c001', '00000000-0000-0000-0000-0000000000b1', '2020-01-01Z', 'admin'),
    ('00000000-0000-0000-0000-00000000c002', '00000000-0000-0000-0000-0000000000b1', '2020-01-01Z', 'admin');

ALTER TABLE tariff_plan_versions    ENABLE TRIGGER trg_tpv_time_rules;
ALTER TABLE client_plan_assignments ENABLE TRIGGER trg_cpa_time_rules;

INSERT INTO invoices (id, client_id, period_start, period_end) VALUES
    ('00000000-0000-0000-0000-0000000001a1', '00000000-0000-0000-0000-00000000c001',
     :'old_period', (:'old_period'::date + interval '1 month')::date),
    ('00000000-0000-0000-0000-0000000001a2', '00000000-0000-0000-0000-00000000c001',
     :'cur_period', (:'cur_period'::date + interval '1 month')::date);

RESET app.reason;

-- Событие + начисление в одной транзакции, как это делает приложение.
-- 512 МБ, 120 + 340 мс (cold start тарифицируется) = 460 мс.
BEGIN;
INSERT INTO usage_events (client_id, function_id, invocation_id, started_at, duration_ms,
        cold_start, init_duration_ms, memory_mb, cpu_time_ms, status, payload_hash, api_key_id)
VALUES ('00000000-0000-0000-0000-00000000c001', '00000000-0000-0000-0000-00000000f001', 'inv-1',
        :'old_period'::timestamptz + interval '3 days', 120, true, 340, 512, 95, 'success', sha256('p1'),
        '00000000-0000-0000-0000-00000000a001')
RETURNING id AS ev1 \gset
INSERT INTO charges (event_id, client_id, invoice_id, tariff_version_id, revision, kind,
        invocations, cold_starts, billed_ms, mb_ms, cpu_ms,
        amount_invocation, amount_memory, amount_cpu, amount_cold_start, amount_total,
        rating_algo_version)
VALUES (:ev1, '00000000-0000-0000-0000-00000000c001', '00000000-0000-0000-0000-0000000001a1',
        '00000000-0000-0000-0000-0000000000e1', 1, 'charge', 1, 1, 460, 512 * 460, 95,
        0.000002, 0.0001, 0.00001, 0.0001, 0.000212, 1);
COMMIT;

BEGIN;
INSERT INTO usage_events (client_id, function_id, invocation_id, started_at, duration_ms,
        cold_start, memory_mb, cpu_time_ms, status, payload_hash, api_key_id)
VALUES ('00000000-0000-0000-0000-00000000c001', '00000000-0000-0000-0000-00000000f001', 'inv-2',
        :'old_period'::timestamptz + interval '4 days', 50, false, 512, 20, 'success', sha256('p2'),
        '00000000-0000-0000-0000-00000000a001')
RETURNING id AS ev2 \gset
INSERT INTO charges (event_id, client_id, invoice_id, tariff_version_id, revision, kind,
        invocations, cold_starts, billed_ms, mb_ms, cpu_ms,
        amount_invocation, amount_memory, amount_cpu, amount_cold_start, amount_total,
        rating_algo_version)
VALUES (:ev2, '00000000-0000-0000-0000-00000000c001', '00000000-0000-0000-0000-0000000001a1',
        '00000000-0000-0000-0000-0000000000e1', 1, 'charge', 1, 0, 50, 512 * 50, 20,
        0.000002, 0.00001, 0.000002, 0, 0.000014, 1);
COMMIT;

SELECT id AS ch1 FROM charges WHERE event_id = :ev1 AND revision = 1 AND kind = 'charge' \gset
SELECT id AS ch2 FROM charges WHERE event_id = :ev2 AND revision = 1 AND kind = 'charge' \gset

-- ---------------------------------------------------------------------
-- 1. Дедупликация и приём событий
-- ---------------------------------------------------------------------

WITH ins AS (
    INSERT INTO usage_events (client_id, function_id, invocation_id, started_at, duration_ms,
            cold_start, init_duration_ms, memory_mb, cpu_time_ms, status, payload_hash, api_key_id)
    VALUES ('00000000-0000-0000-0000-00000000c001', '00000000-0000-0000-0000-00000000f001', 'inv-1',
            :'old_period'::timestamptz + interval '3 days', 120, true, 340, 512, 95, 'success', sha256('p1'),
            '00000000-0000-0000-0000-00000000a001')
    ON CONFLICT ON CONSTRAINT uq_usage_events_dedup DO NOTHING
    RETURNING id
)
SELECT pg_temp.expect((SELECT count(*) FROM ins) = 0, 'повтор события не создаёт вторую строку');

SELECT pg_temp.expect_error($$
    INSERT INTO usage_events (client_id, function_id, invocation_id, started_at, duration_ms,
            cold_start, memory_mb, status, payload_hash, api_key_id)
    VALUES ('00000000-0000-0000-0000-00000000c001', '00000000-0000-0000-0000-00000000f001', 'inv-1',
            now(), 999, false, 512, 'success', sha256('другие данные'),
            '00000000-0000-0000-0000-00000000a001')
$$, '23505', 'тот же invocation_id без ON CONFLICT — нарушение уникальности');

SELECT pg_temp.expect_error($$
    INSERT INTO usage_events (client_id, function_id, invocation_id, started_at, duration_ms,
            cold_start, memory_mb, status, payload_hash, api_key_id)
    VALUES ('00000000-0000-0000-0000-00000000c001', '00000000-0000-0000-0000-00000000f002', 'inv-x',
            now(), 10, false, 128, 'success', sha256('x'), '00000000-0000-0000-0000-00000000a001')
$$, '23503', 'нельзя прислать событие по чужой функции');

SELECT pg_temp.expect_error($$
    INSERT INTO usage_events (client_id, function_id, invocation_id, started_at, duration_ms,
            cold_start, memory_mb, status, payload_hash, api_key_id)
    VALUES ('00000000-0000-0000-0000-00000000c001', '00000000-0000-0000-0000-00000000f001', 'inv-y',
            now(), 10, false, 512, 'success', sha256('y'), '00000000-0000-0000-0000-00000000a002')
$$, '23503', 'нельзя прислать событие чужим ключом');

SELECT pg_temp.expect_error($$
    INSERT INTO usage_events (client_id, function_id, invocation_id, started_at, duration_ms,
            cold_start, init_duration_ms, memory_mb, status, payload_hash, api_key_id)
    VALUES ('00000000-0000-0000-0000-00000000c001', '00000000-0000-0000-0000-00000000f001', 'inv-z',
            now(), 10, false, 50, 512, 'success', sha256('z'), '00000000-0000-0000-0000-00000000a001')
$$, '23514', 'init_duration_ms без cold_start запрещён');

BEGIN;
SET CONSTRAINTS ALL IMMEDIATE;
SELECT pg_temp.expect_error($$
    INSERT INTO usage_events (client_id, function_id, invocation_id, started_at, duration_ms,
            cold_start, memory_mb, status, payload_hash, api_key_id)
    VALUES ('00000000-0000-0000-0000-00000000c001', '00000000-0000-0000-0000-00000000f001', 'inv-free',
            now(), 10, false, 512, 'success', sha256('free'), '00000000-0000-0000-0000-00000000a001')
$$, '23000', 'событие без начисления не сохраняется');
ROLLBACK;

SET app.reason = 'ключ утёк';
UPDATE api_keys SET revoked_at = now() WHERE id = '00000000-0000-0000-0000-00000000a003';
RESET app.reason;

SELECT pg_temp.expect_error($$
    INSERT INTO usage_events (client_id, function_id, invocation_id, started_at, duration_ms,
            cold_start, memory_mb, status, payload_hash, api_key_id)
    VALUES ('00000000-0000-0000-0000-00000000c001', '00000000-0000-0000-0000-00000000f001', 'inv-r',
            now(), 10, false, 512, 'success', sha256('r'), '00000000-0000-0000-0000-00000000a003')
$$, '23514', 'событие с отозванного ключа не принимается');

-- ---------------------------------------------------------------------
-- 2. Неизменяемость
-- ---------------------------------------------------------------------

SELECT pg_temp.expect_error($$ UPDATE usage_events SET duration_ms = 1 $$,
    '23001', 'UPDATE событий запрещён');
SELECT pg_temp.expect_error($$ DELETE FROM usage_events $$,
    '23001', 'DELETE событий запрещён');
SELECT pg_temp.expect_error($$ TRUNCATE usage_events CASCADE $$,
    '23001', 'TRUNCATE событий запрещён');
SELECT pg_temp.expect_error($$ UPDATE charges SET amount_total = 0 $$,
    '23001', 'UPDATE начислений запрещён');
SELECT pg_temp.expect_error($$ UPDATE tariff_plan_versions SET price_per_invocation = 0 $$,
    '23001', 'UPDATE версии тарифа запрещён');

-- ---------------------------------------------------------------------
-- 3. Версии тарифа и назначение плана
-- ---------------------------------------------------------------------

SET app.reason = 'новые цены';

SELECT pg_temp.expect_error($$
    INSERT INTO tariff_plan_versions (plan_id, version, valid_from,
            price_per_invocation, price_per_gb_second, price_per_cpu_second, params_hash, created_by)
    VALUES ('00000000-0000-0000-0000-0000000000b1', 2, now() - interval '1 day', 0, 0, 0, '\x', 'admin')
$$, '23514', 'версия тарифа задним числом запрещена');

SELECT pg_temp.expect_error($$
    INSERT INTO tariff_plan_versions (plan_id, version, valid_from,
            price_per_invocation, price_per_gb_second, price_per_cpu_second, params_hash, created_by)
    VALUES ('00000000-0000-0000-0000-0000000000b1', 2, now() + interval '1 minute', 0, 0, 0, '\x', 'admin')
$$, '23514', 'версия через минуту запрещена: меньше окна приёма будущих событий');

SELECT pg_temp.expect_error($$
    INSERT INTO tariff_plan_versions (plan_id, version, valid_from,
            price_per_invocation, price_per_gb_second, price_per_cpu_second, params_hash, created_by)
    VALUES ('00000000-0000-0000-0000-0000000000b1', 3, now() + interval '1 hour', 0, 0, 0, '\x', 'admin')
$$, '23514', 'номер версии нельзя пропустить');

INSERT INTO tariff_plan_versions (id, plan_id, version, valid_from,
        price_per_invocation, price_per_gb_second, price_per_cpu_second, params_hash, created_by)
VALUES ('00000000-0000-0000-0000-0000000000e2', '00000000-0000-0000-0000-0000000000b1', 2,
        now() + interval '10 days', 0.0000030000, 0.0000200000, 0.0000100000, '\x', 'admin');

SELECT pg_temp.expect_error($$
    INSERT INTO tariff_plan_versions (plan_id, version, valid_from,
            price_per_invocation, price_per_gb_second, price_per_cpu_second, params_hash, created_by)
    VALUES ('00000000-0000-0000-0000-0000000000b1', 3, now() + interval '1 day', 0, 0, 0, '\x', 'admin')
$$, '23514', 'новая версия не может начаться раньше предыдущей');

SELECT pg_temp.expect(
    (SELECT bool_and(params_hash = sha256(convert_to(tariff_params(v)::text, 'UTF8')))
     FROM tariff_plan_versions v),
    'params_hash считает база, переданное значение игнорируется');

SELECT pg_temp.expect(
    tariff_version_at('00000000-0000-0000-0000-00000000c001', now() + interval '1 day')
        = '00000000-0000-0000-0000-0000000000e1',
    'до начала v2 действует v1');
SELECT pg_temp.expect(
    tariff_version_at('00000000-0000-0000-0000-00000000c001', now() + interval '11 days')
        = '00000000-0000-0000-0000-0000000000e2',
    'после начала v2 действует v2');
SELECT pg_temp.expect(
    tariff_version_at('00000000-0000-0000-0000-00000000c001', '2019-06-01Z') IS NULL,
    'до назначения плана тарифа нет');

SET app.reason = 'план больше не продаём';
UPDATE tariff_plans SET archived_at = now() WHERE id = '00000000-0000-0000-0000-0000000000b2';
SELECT pg_temp.expect_error($$
    INSERT INTO client_plan_assignments (client_id, plan_id, valid_from, created_by)
    VALUES ('00000000-0000-0000-0000-00000000c002', '00000000-0000-0000-0000-0000000000b2',
            now() + interval '1 day', 'admin')
$$, '23514', 'архивный план назначить нельзя');

RESET app.reason;
SELECT pg_temp.expect_error($$
    INSERT INTO client_plan_assignments (client_id, plan_id, valid_from, created_by)
    VALUES ('00000000-0000-0000-0000-00000000c002', '00000000-0000-0000-0000-0000000000b1',
            now() + interval '1 day', 'admin')
$$, '23514', 'смена плана без причины не проходит');

-- ---------------------------------------------------------------------
-- 4. Начисления, сторно, пересчёт
-- ---------------------------------------------------------------------

SELECT pg_temp.expect_error(format($$
    INSERT INTO charges (event_id, client_id, invoice_id, tariff_version_id, revision, kind,
            invocations, cold_starts, billed_ms, mb_ms, cpu_ms,
            amount_invocation, amount_memory, amount_cpu, amount_cold_start, amount_total,
            rating_algo_version)
    VALUES (%s, '00000000-0000-0000-0000-00000000c001', '00000000-0000-0000-0000-0000000001a1',
            '00000000-0000-0000-0000-0000000000e1', 1, 'charge', 1, 0, 1, 1, 0, 1, 0, 0, 0, 1, 1)
$$, :ev1), '23505', 'второе первичное начисление на то же событие запрещено');

SELECT pg_temp.expect_error(format($$
    INSERT INTO charges (event_id, client_id, invoice_id, tariff_version_id, revision, kind,
            invocations, cold_starts, billed_ms, mb_ms, cpu_ms,
            amount_invocation, amount_memory, amount_cpu, amount_cold_start, amount_total,
            rating_algo_version)
    VALUES (%s, '00000000-0000-0000-0000-00000000c001', '00000000-0000-0000-0000-0000000001a1',
            '00000000-0000-0000-0000-0000000000e1', 1, 'charge', 1, 0, 1, 1, 0, 1, 1, 0, 0, 5, 1)
$$, :ev1), '23514', 'итог не равен сумме составляющих');

INSERT INTO recalculations (id, reason, scope, rating_algo_version, requested_by) VALUES
    ('00000000-0000-0000-0000-0000000000d1', 'Ошибка округления в формуле v1',
     '{"invocation_ids": ["inv-1"]}', 2, 'admin');

SELECT pg_temp.expect_error(format($$
    INSERT INTO charges (event_id, client_id, invoice_id, tariff_version_id, revision, kind,
            recalculation_id, invocations, cold_starts, billed_ms, mb_ms, cpu_ms,
            amount_invocation, amount_memory, amount_cpu, amount_cold_start, amount_total,
            rating_algo_version)
    VALUES (%s, '00000000-0000-0000-0000-00000000c001', '00000000-0000-0000-0000-0000000001a1',
            '00000000-0000-0000-0000-0000000000e1', 2, 'charge', '00000000-0000-0000-0000-0000000000d1',
            1, 0, 1, 1, 0, 1, 0, 0, 0, 1, 2)
$$, :ev1), '23514', 'вторая ревизия без сторно первой запрещена (двойное начисление)');

SELECT pg_temp.expect_error(format($$
    INSERT INTO charges (event_id, kind, reverses_charge_id, recalculation_id, rating_algo_version)
    VALUES (%s, 'reversal', %s, '00000000-0000-0000-0000-0000000000d1', 2)
$$, :ev2, :ch1), '23514', 'сторно чужого начисления запрещено');

SELECT pg_temp.expect_error(format($$
    INSERT INTO charges (event_id, client_id, invoice_id, tariff_version_id, revision, kind,
            invocations, cold_starts, billed_ms, mb_ms, cpu_ms,
            amount_invocation, amount_memory, amount_cpu, amount_cold_start, amount_total,
            rating_algo_version)
    VALUES (%s, '00000000-0000-0000-0000-00000000c001', '00000000-0000-0000-0000-0000000001a2',
            '00000000-0000-0000-0000-0000000000e1', 1, 'charge', 1, 0, 1, 1, 0, 1, 0, 0, 0, 1, 1)
$$, :ev1), '23514', 'дубль начисления в счёт другого периода тоже не проходит');

BEGIN;
SET CONSTRAINTS ALL IMMEDIATE;
SELECT pg_temp.expect_error(format($$
    INSERT INTO charges (event_id, kind, reverses_charge_id, recalculation_id, rating_algo_version)
    VALUES (%s, 'reversal', %s, '00000000-0000-0000-0000-0000000000d1', 2)
$$, :ev1, :ch1), '23000', 'сторно без нового начисления не сохраняется: у события не осталось бы действующего начисления');
ROLLBACK;

-- Пересчёт = одна транзакция: сторно + новая ревизия.
BEGIN;
-- Сторно: приложение передаёт только ссылку, суммы с минусом заполняет база.
INSERT INTO charges (event_id, kind, reverses_charge_id, recalculation_id, rating_algo_version)
VALUES (:ev1, 'reversal', :ch1, '00000000-0000-0000-0000-0000000000d1', 2);

SELECT pg_temp.expect(
    (SELECT r.amount_total = -c.amount_total AND r.mb_ms = -c.mb_ms AND r.revision = c.revision
            AND r.invoice_id = c.invoice_id
     FROM charges r JOIN charges c ON c.id = r.reverses_charge_id
     WHERE r.event_id = :ev1),
    'сторно — точная зеркальная копия');

SELECT pg_temp.expect_error(format($$
    INSERT INTO charges (event_id, kind, reverses_charge_id, recalculation_id, rating_algo_version)
    VALUES (%s, 'reversal', %s, '00000000-0000-0000-0000-0000000000d1', 2)
$$, :ev1, :ch1), '23505', 'одно начисление нельзя сторнировать дважды');

SELECT pg_temp.expect_error(format($$
    INSERT INTO charges (event_id, kind, reverses_charge_id, recalculation_id, rating_algo_version)
    SELECT %s, 'reversal', id, '00000000-0000-0000-0000-0000000000d1', 2
    FROM charges WHERE event_id = %s AND kind = 'reversal'
$$, :ev1, :ev1), '23514', 'сторно сторно запрещено');

INSERT INTO charges (event_id, client_id, invoice_id, tariff_version_id, revision, kind,
        recalculation_id, invocations, cold_starts, billed_ms, mb_ms, cpu_ms,
        amount_invocation, amount_memory, amount_cpu, amount_cold_start, amount_total,
        rating_algo_version)
VALUES (:ev1, '00000000-0000-0000-0000-00000000c001', '00000000-0000-0000-0000-0000000001a1',
        '00000000-0000-0000-0000-0000000000e1', 2, 'charge', '00000000-0000-0000-0000-0000000000d1',
        1, 1, 460, 512 * 460, 95, 0.000002, 0.0001, 0.00001, 0.0001, 0.000212, 2);
COMMIT;

SELECT pg_temp.expect(
    (SELECT count(*) = 1 AND min(revision) = 2 FROM current_charges WHERE event_id = :ev1),
    'в current_charges только последняя ревизия');
SELECT pg_temp.expect(
    (SELECT sum(amount_total) = 0.000212 FROM charges WHERE event_id = :ev1),
    'сумма строк события (с учётом сторно) равна действующему начислению');

SELECT pg_temp.expect_error(format($$
    INSERT INTO charges (event_id, client_id, invoice_id, tariff_version_id, revision, kind,
            recalculation_id, invocations, cold_starts, billed_ms, mb_ms, cpu_ms,
            amount_invocation, amount_memory, amount_cpu, amount_cold_start, amount_total,
            rating_algo_version)
    VALUES (%s, '00000000-0000-0000-0000-00000000c001', '00000000-0000-0000-0000-0000000001a1',
            '00000000-0000-0000-0000-0000000000e2', 3, 'charge', '00000000-0000-0000-0000-0000000000d1',
            1, 0, 1, 1, 0, 1, 0, 0, 0, 1, 2)
$$, :ev2), '23514', 'начисление по чужой версии тарифа запрещено');

-- Проверки периода и тарифа на новом событии (в транзакции, которая откатывается).
BEGIN;
INSERT INTO usage_events (client_id, function_id, invocation_id, started_at, duration_ms,
        cold_start, memory_mb, status, payload_hash, api_key_id)
VALUES ('00000000-0000-0000-0000-00000000c001', '00000000-0000-0000-0000-00000000f001', 'inv-3',
        :'old_period'::timestamptz + interval '5 days', 10, false, 512, 'success', sha256('p3'),
        '00000000-0000-0000-0000-00000000a001')
RETURNING id AS ev3 \gset
SELECT pg_temp.expect_error(format($$
    INSERT INTO charges (event_id, client_id, invoice_id, tariff_version_id, revision, kind,
            invocations, cold_starts, billed_ms, mb_ms, cpu_ms,
            amount_invocation, amount_memory, amount_cpu, amount_cold_start, amount_total,
            rating_algo_version)
    VALUES (%s, '00000000-0000-0000-0000-00000000c001', '00000000-0000-0000-0000-0000000001a2',
            '00000000-0000-0000-0000-0000000000e1', 1, 'charge', 1, 0, 10, 5120, 0, 1, 0, 0, 0, 1, 1)
$$, :ev3), '23514', 'начисление в счёт чужого периода запрещено');
SELECT pg_temp.expect_error(format($$
    INSERT INTO charges (event_id, client_id, invoice_id, tariff_version_id, revision, kind,
            invocations, cold_starts, billed_ms, mb_ms, cpu_ms,
            amount_invocation, amount_memory, amount_cpu, amount_cold_start, amount_total,
            rating_algo_version)
    VALUES (%s, '00000000-0000-0000-0000-00000000c002', '00000000-0000-0000-0000-0000000001a1',
            '00000000-0000-0000-0000-0000000000e1', 1, 'charge', 1, 0, 10, 5120, 0, 1, 0, 0, 0, 1, 1)
$$, :ev3), '23503', 'начисление на чужого клиента запрещено');
ROLLBACK;

-- ---------------------------------------------------------------------
-- 5. Счета
-- ---------------------------------------------------------------------

SET app.actor_type = 'system';
SET app.actor_id   = 'invoice-finalizer';

SELECT pg_temp.expect_error($$
    UPDATE invoices SET total = 100 WHERE id = '00000000-0000-0000-0000-0000000001a1'
$$, '23001', 'итог открытого счёта руками не задаётся');

SELECT pg_temp.expect_error($$
    UPDATE invoices SET status = 'finalized' WHERE id = '00000000-0000-0000-0000-0000000001a2'
$$, '55000', 'текущий месяц закрыть нельзя: ещё идут опоздавшие события');

UPDATE invoices SET status = 'finalized' WHERE id = '00000000-0000-0000-0000-0000000001a1';

SELECT pg_temp.expect(
    (SELECT subtotal = 0.000226 AND total = 0.00 FROM invoices WHERE id = '00000000-0000-0000-0000-0000000001a1'),
    'итог посчитан базой и округлён один раз');
SELECT pg_temp.expect(invoice_verify('00000000-0000-0000-0000-0000000001a1'),
    'хэш содержимого счёта сходится');
SELECT pg_temp.expect(
    (SELECT audit_head_hash IS NOT NULL FROM invoices WHERE id = '00000000-0000-0000-0000-0000000001a1'),
    'в счёте записан якорь журнала аудита');

SELECT pg_temp.expect_error($$
    UPDATE invoices SET status = 'finalized', total = 100 WHERE id = '00000000-0000-0000-0000-0000000001a1'
$$, '23001', 'закрытый счёт не меняется');

SELECT pg_temp.expect_error(format($$
    INSERT INTO charges (event_id, kind, reverses_charge_id, recalculation_id, rating_algo_version)
    VALUES (%s, 'reversal', %s, '00000000-0000-0000-0000-0000000000d1', 2)
$$, :ev2, :ch2), '55000', 'пересчёт в закрытом счёте запрещён');

-- ---------------------------------------------------------------------
-- 6. Журнал аудита
-- ---------------------------------------------------------------------

SELECT pg_temp.expect(
    (SELECT count(*) = 1 FROM audit_log WHERE action = 'tariff_version.created' AND reason = 'новые цены'),
    'новая версия тарифа попала в журнал с причиной');
SELECT pg_temp.expect(
    (SELECT count(*) = 1 FROM audit_log WHERE action = 'api_key.revoked' AND reason = 'ключ утёк'),
    'отзыв ключа попал в журнал');
SELECT pg_temp.expect(
    NOT EXISTS (SELECT 1 FROM audit_log WHERE action LIKE 'api_key.%' AND after_state ? 'key_hash'),
    'хэш ключа в журнал не попадает');
SELECT pg_temp.expect(
    (SELECT actor_type = 'system' AND after_state ->> 'status' = 'finalized'
     FROM audit_log WHERE action = 'invoice.finalized'),
    'закрытие счёта записано автоматически');
SELECT pg_temp.expect(
    (SELECT count(*) = 1 FROM audit_log WHERE action = 'recalculation.created'
       AND reason = 'Ошибка округления в формуле v1'),
    'пересчёт записан с причиной из самой записи');

RESET app.actor_type;
SELECT pg_temp.expect_error($$
    INSERT INTO clients (name) VALUES ('без автора')
$$, '42501', 'изменение без автора отклоняется');
SET app.actor_type = 'admin';

-- Конфликт идемпотентности: в журнал только первый.
INSERT INTO event_rejections (client_id, api_key_id, reason_code, payload, existing_event_id)
SELECT '00000000-0000-0000-0000-00000000c001', '00000000-0000-0000-0000-00000000a001',
       'idempotency_conflict', '{"invocation_id": "inv-2", "duration_ms": 9999}', :ev2
FROM generate_series(1, 3);
SELECT pg_temp.expect(
    (SELECT count(*) = 1 FROM audit_log WHERE action = 'event.idempotency_conflict'),
    'три конфликта по одному событию — одна запись в журнале');

SELECT pg_temp.expect(
    (SELECT array_agg(seq ORDER BY seq) = array(SELECT generate_series(1, count(*)) FROM audit_log)
     FROM audit_log),
    'seq идёт без пропусков');
SELECT pg_temp.expect((SELECT prev_hash = '\x'::bytea FROM audit_log WHERE seq = 1),
    'первая запись начинает цепочку');
SELECT pg_temp.expect(NOT EXISTS (SELECT 1 FROM audit_verify()), 'цепочка хэшей цела');

SELECT pg_temp.expect_error($$ UPDATE audit_log SET reason = 'x' $$, '23001', 'UPDATE журнала запрещён');
SELECT pg_temp.expect_error($$ DELETE FROM audit_log WHERE seq = 3 $$, '23001', 'DELETE из журнала запрещён');

-- Имитация взлома: владелец БД выключает триггер и правит запись.
ALTER TABLE audit_log DISABLE TRIGGER trg_append_only_row;
UPDATE audit_log SET reason = 'Плановый пересчёт' WHERE action = 'recalculation.created';
ALTER TABLE audit_log ENABLE TRIGGER trg_append_only_row;

SELECT pg_temp.expect(
    (SELECT array_agg(v.seq) = array_agg(a.seq)
     FROM audit_verify() v JOIN audit_log a ON a.seq = v.seq AND a.action = 'recalculation.created'),
    'подмена записи обнаружена');

-- Имитация взлома детализации: итоги строк счёта и payload_hash не меняются,
-- меняется только длительность исходного вызова.
ALTER TABLE usage_events DISABLE TRIGGER trg_append_only_row;
UPDATE usage_events SET duration_ms = duration_ms + 1 WHERE invocation_id = 'inv-2';
ALTER TABLE usage_events ENABLE TRIGGER trg_append_only_row;

SELECT pg_temp.expect(
    NOT invoice_verify('00000000-0000-0000-0000-0000000001a1'),
    'подмена длительности вызова в закрытом счёте обнаружена, хотя итоги и payload_hash не изменились');

\echo 'Все проверки пройдены'
