# Хранение метрик: схема базы данных

СУБД: PostgreSQL 15+. Полный DDL: [`db/schema.sql`](../db/schema.sql), проверки: [`db/tests/schema_test.sql`](../db/tests/schema_test.sql). Как устроен аудит, описано в [`audit.md`](audit.md).

## Что храним

| Группа | Таблицы | Что там лежит |
|---|---|---|
| Клиенты | `clients`, `api_keys` | кто платит и чем аутентифицируется |
| Функции | `functions` | зарегистрированные FaaS-функции клиента |
| Тарифы | `tariff_plans`, `tariff_plan_versions`, `client_plan_assignments` | планы, их неизменяемые версии, какой план у клиента с какого момента |
| Сырые события | `usage_events`, `event_duplicates`, `event_rejections` | каждый вызов функции; счётчик отброшенных повторов; отклонённые события с причиной |
| Начисления | `charges`, `recalculations` | стоимость каждого вызова; пересчёты |
| Счета | `invoices`, представление `invoice_lines` | расчётный месяц клиента; итоги по функциям |
| Аудит | `audit_log` | журнал действий с цепочкой хэшей |

Регистрации пользователей нет (так сказано в условиях кейса). Клиентов, ключи и тарифы создаёт администратор через API с админским токеном.

## Что гарантирует сама база

Эти правила проверяет PostgreSQL (ограничения и триггеры), а не только код приложения: запись, нарушающая их, не сохранится. Каждое правило покрыто проверкой в `schema_test.sql`.

База **не** проверяет правильность самой формулы. Она знает, что итог равен сумме составляющих и что ставка взята из нужной версии тарифа, но не пересчитывает составляющие. Формулу проверяют тесты модуля тарификации, а любую сумму можно воспроизвести вручную: всё, что нужно для расчёта (событие, версия тарифа, версия формулы), хранится рядом с начислением. Ещё база не может обнаружить событие, которое до неё не дошло, или неверную длительность, присланную платформой.

1. Повтор события не создаст второе начисление.
2. У принятого события всегда есть начисление, и оно посчитано по версии тарифа, действовавшей в момент вызова.
3. У события ровно одно действующее начисление. Исправить можно только через сторно и новую ревизию.
4. События, начисления, версии тарифов и журнал не меняются и не удаляются.
5. Тариф и назначение плана нельзя поменять задним числом.
6. Закрытый счёт не меняется, а его итог и хэши считает база.
7. В журнал аудита сами попадают пересчёты, закрытие счёта и изменения тарифов и справочников (клиенты, функции, ключи). Автор указывается всегда.

## ER-диаграмма

```mermaid
erDiagram
    clients ||--o{ api_keys : "имеет"
    clients ||--o{ functions : "владеет"
    clients ||--o{ client_plan_assignments : "получает план"
    tariff_plans ||--o{ client_plan_assignments : "назначается"
    tariff_plans ||--|{ tariff_plan_versions : "версии"

    clients ||--o{ usage_events : "вызовы клиента"
    functions ||--o{ usage_events : "вызовы"
    api_keys ||--o{ usage_events : "прислал"
    usage_events ||--o| event_duplicates : "повторы"
    clients ||--o{ event_rejections : "отказы"
    usage_events |o--o{ event_rejections : "конфликт с"

    usage_events ||--|{ charges : "начисления"
    tariff_plan_versions ||--o{ charges : "по тарифу"
    invoices ||--o{ charges : "входит в счёт"
    recalculations |o--o{ charges : "пересчёт"
    charges |o--o| charges : "сторнирует"
    clients ||--o{ invoices : "счета"

    clients |o--o{ audit_log : "история"

    clients {
        uuid id PK
        text name UK
        timestamptz archived_at
    }
    api_keys {
        uuid id PK
        uuid client_id FK
        text key_prefix
        bytea key_hash UK "sha256 ключа"
        timestamptz revoked_at
    }
    functions {
        uuid id PK
        uuid client_id FK
        text name "уникально у клиента"
        text runtime
        int memory_mb
        timestamptz archived_at
    }
    tariff_plans {
        uuid id PK
        text code UK
        text name
        timestamptz archived_at
    }
    tariff_plan_versions {
        uuid id PK
        uuid plan_id FK
        int version "1, 2, 3 подряд"
        timestamptz valid_from "до valid_from следующей"
        numeric price_per_invocation
        numeric price_per_gb_second
        numeric price_per_cpu_second
        numeric price_per_cold_start
        bool bill_init_duration
        int billing_granularity_ms
        int min_billed_ms
        bytea params_hash "считает база"
        text created_by
    }
    client_plan_assignments {
        uuid id PK
        uuid client_id FK
        uuid plan_id FK
        timestamptz valid_from
        text created_by
    }
    usage_events {
        bigint id PK
        uuid client_id FK
        uuid function_id FK
        text invocation_id "UK вместе с function_id"
        timestamptz started_at
        int duration_ms
        bool cold_start
        int init_duration_ms
        int memory_mb
        int cpu_time_ms
        text status
        bytea payload_hash
        uuid api_key_id FK
        timestamptz received_at
    }
    event_duplicates {
        bigint event_id PK,FK
        int duplicate_count
        timestamptz last_seen_at
    }
    event_rejections {
        bigint id PK
        uuid client_id FK
        uuid api_key_id FK
        text reason_code
        jsonb payload
        bigint existing_event_id FK
    }
    charges {
        bigint id PK
        bigint event_id FK
        uuid client_id FK
        uuid invoice_id FK
        uuid tariff_version_id FK
        int revision
        text kind "charge или reversal"
        bigint reverses_charge_id FK,UK
        uuid recalculation_id FK
        bigint billed_ms
        bigint mb_ms
        bigint cpu_ms
        numeric amount_total
        smallint rating_algo_version
    }
    recalculations {
        uuid id PK
        text reason
        jsonb scope
        text requested_by
    }
    invoices {
        uuid id PK
        uuid client_id FK
        date period_start "UK вместе с client_id"
        date period_end
        text status "open или finalized"
        numeric subtotal
        numeric total
        bytea content_hash
        bytea audit_head_hash
    }
    audit_log {
        bigint id PK
        bigint seq UK
        timestamptz occurred_at
        text actor_type
        text actor_id
        text action
        text entity_type
        text entity_id
        uuid client_id FK
        jsonb before_state
        jsonb after_state
        bytea prev_hash
        bytea row_hash UK
    }
```

Диаграмма сокращена: показаны ключи и главные поля, полный список колонок есть в `schema.sql`. Представления `invoice_lines` (строки счёта) и `current_charges` (действующие начисления) на диаграмме не показаны: они считаются из `charges`. GitHub и большинство Markdown-просмотрщиков рисуют Mermaid сами, а картинку для слайдов можно получить на [mermaid.live](https://mermaid.live).

## Ключевые решения

### 1. Дедупликация по `(function_id, invocation_id)`

Платформа присваивает каждому вызову `invocation_id`, и при повторной отправке (ретрай после таймаута, повтор из очереди) он не меняется. Поэтому ключом идемпотентности служит пара «функция + ID вызова». На эту пару стоит `UNIQUE`, так что дубль не пройдёт даже при двух одновременных запросах. Защиту даёт база, а не проверка `SELECT ... IF NOT EXISTS` в коде, которая при гонке пропускает оба запроса.

Вместе с событием хранится `payload_hash`: SHA-256 от полей события, влияющих на цену. Он различает два случая:

- Тот же ключ и тот же хэш означают честный повтор. Отвечаем `200 duplicate` с тем же `event_id`, увеличиваем счётчик в `event_duplicates`, второй раз не тарифицируем.
- Ключ тот же, а хэш другой: это конфликт, кто-то прислал под старым ID другое содержимое. Отвечаем `409`, пишем в `event_rejections`; первый конфликт по событию попадает и в журнал аудита. Сохранённое событие не трогаем.

Второе начисление на то же событие база тоже не пропустит: `UNIQUE (event_id, revision, kind)`.

### 2. Тариф не редактируется, а версионируется

`tariff_plan_versions` только дописывается. Чтобы поменять цену, создаётся новая версия. Колонки `valid_to` нет: версия действует до `valid_from` следующей, поэтому старую версию не нужно закрывать через `UPDATE`. Действующую версию на момент вызова возвращает `tariff_version_at(client_id, started_at)`.

Задним числом менять нельзя, за этим следит триггер:

- новая версия начинает действовать не раньше чем через 10 минут. Запас больше, чем окно приёма событий «из будущего» (5 минут на рассинхрон часов). Иначе событие, уже посчитанное по старой цене, оказалось бы в сроке действия новой;
- номера версий идут подряд (1, 2, 3…), и каждая следующая начинается позже предыдущей;
- в архивный план новые версии не добавляются.

`created_at` и `params_hash` ставит база, переданные приложением значения игнорируются. Время берётся из `clock_timestamp()`, а не `now()`, поэтому долгая транзакция не сдвинет проверку в прошлое.

План назначается клиенту через `client_plan_assignments` по тем же правилам: новая строка вместо изменения старой, не раньше чем через 10 минут, архивный план назначить нельзя.

Тариф берётся на момент начала вызова (`started_at`), а не на момент получения события: опоздавшее событие считается по цене, которая действовала, когда функция работала. Начисление по любой другой версии база не примет.

### 3. Точность

- Длительности хранятся в целых миллисекундах (`duration_ms`, `init_duration_ms`, `cpu_time_ms`), а моменты времени в `timestamptz` (до микросекунд).
- Потребление памяти хранится целым числом `mb_ms = memory_mb × billed_ms`, а не дробными ГБ·с. ГБ·с = `mb_ms / 1 024 000`, это считается при выводе.
- Цены хранятся в `numeric(20,10)`, потому что цена вызова бывает порядка 0,000002 ₽.
- Для сумм начислений взят `numeric` без фиксированного масштаба. Деление в формуле (на 1 024 000 и на 1000) округляет результат примерно до 20 значащих цифр, то есть погрешность меньше 10⁻¹⁵ ₽ на вызов.
- До копеек округляется **один раз**, и только итог счёта: `round(subtotal, 2)`, половина округляется вверх. Если округлять каждый вызов, на миллионе вызовов набегает ошибка в рубли.
- База проверяет `amount_total = сумма составляющих`.

### 4. Событие и начисление — одна транзакция

Событие и его начисление вставляются в одной транзакции. Отложенный до `COMMIT` триггер проверяет, что у каждого нового события есть начисление. Без начисления транзакция не закоммитится. В `charges` сохраняются ссылка на версию тарифа и `rating_algo_version` (версия формулы в коде), поэтому по любой строке можно восстановить, как получилась сумма.

### 5. Исправления — только через сторно

Начисление не редактируется. Если сумма посчитана неверно, создаётся запись в `recalculations` с обязательной причиной, а затем:

1. сторно: приложение передаёт `kind = 'reversal'`, `event_id`, `reverses_charge_id`, `recalculation_id` и `rating_algo_version`, а количества и суммы с минусом база копирует из исходного начисления сама. Сторнировать можно только начисление того же события и только один раз; сторно сторно запрещено;
2. новое начисление с `revision + 1`. База примет его, только если предыдущая ревизия уже сторнирована.

Сторно и новая ревизия вставляются в одной транзакции: при `COMMIT` база проверяет, что у каждого затронутого события ровно одно действующее начисление. Поэтому сторно без замены не сохранится, а сумма всех строк события всегда равна действующей цене. Отмену начисления целиком (например, тестового вызова) MVP не поддерживает. Представление `current_charges` показывает только действующие начисления.

### 6. Счета

Строка в `invoices` соответствует расчётному периоду клиента, то есть календарному месяцу по UTC. Начисление попадает только в счёт своего клиента за месяц вызова, и только пока счёт открыт.

Счёт закрывается одной командой:

```sql
UPDATE invoices SET status = 'finalized' WHERE id = $1;
```

Всё остальное делает триггер:

- сверяет время: закрыть можно не раньше чем через 73 часа после конца месяца. Окно приёма опоздавших событий 72 часа, плюс час запаса;
- считает `subtotal` (точную сумму начислений) и `total` (округлённую до копеек);
- считает `content_hash`;
- записывает в `audit_head_hash` текущую вершину журнала аудита;
- ставит `finalized_at`.

Если менять в открытом счёте что-то другое, база откажет. Закрытый счёт не меняется вовсе.

Опоздавших событий после закрытия не бывает: событие старше 72 часов отклоняется на входе (`out_of_time_window`), а к моменту закрытия окно уже прошло. Гонку «закрытие против последнего начисления» закрывает блокировка. Триггер начисления берёт `FOR SHARE` на строку счёта, а `UPDATE` при закрытии ждёт его. Начисление либо успевает в счёт до закрытия, либо получает ошибку `55000`, и приложение отвечает `out_of_time_window`.

Пересчёт закрытого периода в MVP не делается. В реальной системе для этого выпускают корректировочный счёт (кредит-ноту), см. раздел «Что не входит в MVP».

### 7. `client_id` в событиях и начислениях

`client_id` дублируется в `usage_events`, `charges` и `event_rejections` ради быстрых выборок по клиенту. Чтобы копия не разошлась с оригиналом, внешние ключи составные:

- функция события принадлежит этому клиенту: `(function_id, client_id) → functions`;
- ключ, которым прислали событие или отказ, принадлежит этому клиенту: `(api_key_id, client_id) → api_keys`;
- начисление относится к тому же клиенту, что и событие и счёт: `(event_id, client_id)` и `(invoice_id, client_id)`.

От отозванного ключа, архивной функции или архивного клиента события тоже не принимаются.

## Как событие проходит через базу

```text
POST /v1/events   Authorization: Bearer <api key>
```

1. Аутентификация. `sha256(ключ)` → `api_keys` (`revoked_at IS NULL`) → `client_id`. Неаутентифицированные запросы никуда не пишутся, только `401`, чтобы мусор не забивал базу.
2. Проверка формата. Схема полей, функция принадлежит клиенту и не в архиве. Ошибка → `422`.
3. Проверка повтора. Ищем событие по `(function_id, invocation_id)`. Если нашлось, это повтор, и дальше не идём: тот же `payload_hash` → `200 duplicate` (и счётчик в `event_duplicates`), другой → `409`. Эта проверка стоит **до** окна приёма, поэтому повтор старого события тоже получит `200`, а не `422`.
4. Окно приёма. `started_at` не старше 72 часов и не дальше 5 минут в будущее. Иначе `422 out_of_time_window`. Ограничение: если доставка событий от платформы стояла дольше 72 часов, эти вызовы не попадут в счёт автоматически. Восстановление после долгого сбоя в MVP не входит; это задача сверки с источником (см. «Что не входит в MVP»).
5. Тариф. `tariff_version_at(client_id, started_at)`; если `NULL` → `422 no_tariff`.
6. Счёт. Счёт клиента за месяц `started_at`; если его нет, он создаётся (`INSERT ... ON CONFLICT DO NOTHING`).
7. Запись (одна транзакция). Два одновременных запроса с одним ключом могут оба пройти шаг 3, поэтому окончательно дубль ловит ограничение `UNIQUE`:

   ```sql
   INSERT INTO usage_events (...) VALUES (...)
   ON CONFLICT ON CONSTRAINT uq_usage_events_dedup DO NOTHING
   RETURNING id;
   ```

   - вернулся `id` → считаем стоимость, вставляем строку в `charges`, `COMMIT`, ответ `201` с `event_id` и суммой;
   - ничего не вернулось → это повтор. Сравниваем `payload_hash` с сохранённым. Если совпадает, обновляем счётчик повторов и отвечаем `200`:

     ```sql
     INSERT INTO event_duplicates (event_id, duplicate_count, first_seen_at, last_seen_at)
     VALUES ($1, 1, now(), now())
     ON CONFLICT (event_id) DO UPDATE
         SET duplicate_count = event_duplicates.duplicate_count + 1, last_seen_at = now();
     ```

     Если не совпадает, отвечаем `409`.
8. Если вставка начисления упала с `55000` (счёт закрыли между шагами 6 и 7), отвечаем `422 out_of_time_window`.

Все отказы (шаги 2, 3 при конфликте, 4, 5, 7, 8) записываются в `event_rejections` **отдельной** транзакцией, уже после отката основной. Иначе запись об отказе откатилась бы вместе с ним.

## Формула (для справки)

Расчёт делает модуль тарификации, база хранит его результат. Колонки версии тарифа рассчитаны под такие правила:

```text
billable_ms = duration_ms + (bill_init_duration ? init_duration_ms : 0)
billed_ms   = max(min_billed_ms, ceil(billable_ms / granularity) × granularity)
mb_ms       = memory_mb × billed_ms

amount_invocation = price_per_invocation
amount_memory     = mb_ms × price_per_gb_second / 1 024 000
amount_cpu        = cpu_time_ms × price_per_cpu_second / 1000
amount_cold_start = cold_start ? price_per_cold_start : 0
amount_total      = сумма четырёх составляющих
```

Cold start учитывается двумя способами, оба настраиваются в тарифе: время инициализации можно включить в оплачиваемое время (`bill_init_duration`) и можно брать фиксированную плату за каждый холодный старт (`price_per_cold_start`).

## Типовые запросы

Почему клиенту выставлена такая сумма за вызов:

```sql
SELECT e.invocation_id, e.started_at, e.duration_ms, e.init_duration_ms, e.memory_mb,
       c.revision, c.kind, c.billed_ms, c.amount_total, c.rating_algo_version,
       v.version AS tariff_version, p.code AS plan, r.reason AS recalculation_reason
FROM usage_events e
JOIN charges c              ON c.event_id = e.id
JOIN tariff_plan_versions v ON v.id = c.tariff_version_id
JOIN tariff_plans p         ON p.id = v.plan_id
LEFT JOIN recalculations r  ON r.id = c.recalculation_id
WHERE e.function_id = $1 AND e.invocation_id = $2
ORDER BY c.id;
```

Потребление функции по часам (для графика в UI):

```sql
SELECT date_trunc('hour', e.started_at)     AS hour,
       count(*)                             AS invocations,
       count(*) FILTER (WHERE e.cold_start) AS cold_starts,
       sum(c.mb_ms) / 1024000.0             AS gb_seconds,
       sum(c.amount_total)                  AS amount
FROM usage_events e
JOIN current_charges c ON c.event_id = e.id
WHERE e.function_id = $1 AND e.started_at >= $2 AND e.started_at < $3
GROUP BY 1 ORDER BY 1;
```

## Начальные данные (seed)

Для демо нужна история за прошлые месяцы, а тариф задним числом база не пропустит. Поэтому seed-скрипт запускается от владельца схемы и на время загрузки выключает только правила времени. Пересчёт `params_hash` и запись в журнал при этом продолжают работать.

```sql
SET app.actor_type = 'system'; SET app.actor_id = 'seed'; SET app.reason = 'начальные данные';
ALTER TABLE tariff_plan_versions    DISABLE TRIGGER trg_tpv_time_rules;
ALTER TABLE client_plan_assignments DISABLE TRIGGER trg_cpa_time_rules;
-- INSERT тарифов и назначений с прошлыми датами
ALTER TABLE tariff_plan_versions    ENABLE TRIGGER trg_tpv_time_rules;
ALTER TABLE client_plan_assignments ENABLE TRIGGER trg_cpa_time_rules;
```

Роль приложения не владеет таблицами и не является суперпользователем, поэтому выключить триггеры не может (см. [audit.md](audit.md#защита-на-уровне-прав)).

## Что не входит в MVP, но предусмотрено

- Бесплатный лимит (N вызовов и M ГБ·с в месяц бесплатно). В требованиях кейса его нет, а при применении к каждому вызову результат зависит от порядка прихода событий. Если понадобится, его правильно применять к счёту при закрытии: отдельной строкой скидки по итоговым количествам за месяц.
- Корректировка закрытого периода (кредит-нота): отдельный документ со сторно и новыми начислениями, который ссылается на закрытый счёт.
- Партиционирование `usage_events` и `charges` по месяцам. В PostgreSQL индекс `UNIQUE` на партиционированной таблице обязан включать ключ партиционирования, а `(function_id, invocation_id)` его не содержит. Поэтому при переходе на партиции ключ дедупликации уедет в отдельную небольшую таблицу `event_keys (function_id, invocation_id) PRIMARY KEY`. Для объёмов MVP партиции не нужны.
- Предагрегаты (почасовые суммы по функции) для быстрых графиков: материализованное представление или таблица, которую обновляет фоновое задание.
- Очередь перед записью (Kafka, RabbitMQ) при большой нагрузке. Дедупликация от этого не меняется, она остаётся в базе.

## Проверки

`db/tests/schema_test.sql` прогоняет 57 проверок на живой базе: дедупликацию, чужие ключи и функции, отозванный ключ, событие без начисления, запрет `UPDATE`/`DELETE`/`TRUNCATE`, все правила версий тарифа, выбор версии по времени, двойное начисление, сторно чужого и повторное сторно, сторно без новой ревизии, закрытие счёта, автоматическую запись в журнал, цепочку хэшей, обнаружение подмены записи журнала и подмены вызова в закрытом счёте.

```bash
createdb faas_billing_test
psql -d faas_billing_test -v ON_ERROR_STOP=1 -f db/schema.sql -f db/tests/schema_test.sql
```

При успехе последней строкой вывода будет `Все проверки пройдены`.
