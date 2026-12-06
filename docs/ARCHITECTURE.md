# Архитектура бэкенда: биллинг FaaS

Документ описывает бэкенд MVP целиком: сервисы, данные, API, гарантии, деплой.
Стек: Python 3.12, FastAPI, PostgreSQL, NATS JetStream.

## 1. Границы и допущения

| Вопрос | Решение |
| --- | --- |
| Источник событий | Настоящей FaaS-платформы нет. События шлёт свой генератор нагрузки (`loadgen`) или любой клиент по HTTP |
| Пользователи | Регистрации нет. Арендатор = `project` с API-ключом, создаётся админ-запросом или сидом |
| Доставка | At-least-once от источника до БД. Точность обеспечивает идемпотентная запись |
| Деньги | `NUMERIC` в БД, `decimal.Decimal` в коде. Округление до копеек только в счёте |
| Время | Всё в UTC, точность 1 мс. Тарифицируется по `started_at`, а не по времени прихода |
| Порядок событий | Не важен. Ни один расчёт не зависит от порядка прихода |

Не делаем в MVP: оплату, уведомления, квоты и лимиты, мультивалютность, закрытие периодов с корректировками.

## 2. Стек

| Слой | Выбор | Зачем |
| --- | --- | --- |
| HTTP | FastAPI + uvicorn | Валидация и OpenAPI из типов, async |
| Схемы | Pydantic v2 | DTO запросов и ответов, разбор событий |
| БД | PostgreSQL 16 | |
| Доступ к БД | SQLAlchemy 2.0 (async, Core) + asyncpg | Явный SQL через конструктор, `ON CONFLICT` из коробки |
| Миграции | Alembic | |
| Очередь | NATS JetStream, клиент `nats-py` | Дедуп по `Nats-Msg-Id`, pull-потребитель |
| Деньги | `decimal.Decimal` из стандартной библиотеки | |
| Конфиг | pydantic-settings | Чтение env с типами |
| Логи и метрики | structlog, prometheus-client | |
| Тесты | pytest, pytest-asyncio, httpx, testcontainers | |
| Качество | ruff (линтер и форматтер), mypy | |
| Зависимости | uv, `pyproject.toml`, lock-файл в репозитории | |

SQLAlchemy используется как Core (таблицы и запросы), без ORM-сессий с ленивой загрузкой. В биллинге важно видеть каждый запрос.

## 3. Компоненты

```mermaid
flowchart TD
    LG[loadgen / SDK клиента] -->|POST /v1/events| API
    subgraph api [процесс api]
        API[Ingest API]
        BAPI[Billing API]
    end
    API -->|publish, Msg-Id = event_id| Q[(NATS JetStream<br/>stream EVENTS)]
    Q -->|pull, batch| W[процесс worker<br/>rater]
    W -->|одна транзакция| DB[(PostgreSQL)]
    W -->|невалидные| DLQ[(events.dlq)]
    BAPI --> DB
    UI[UI] --> BAPI
```

| Процесс | Запуск | Отвечает за | Не делает |
| --- | --- | --- | --- |
| api | `uvicorn faas_billing.api.main:app` | Приём событий, чтение usage и счетов, управление тарифами, проектами, функциями | Не считает стоимость событий |
| worker | `python -m faas_billing.worker` | Дедупликация, выбор версии тарифа, расчёт, запись, агрегаты | Не принимает бизнес-запросы по HTTP |
| loadgen | `python -m faas_billing.loadgen` | Эмуляция вызовов: cold start, дубли, опоздания, всплески | Не часть прод-контура |
| migrate | `alembic upgrade head` | Применение миграций | |

Ingest API и Billing API живут в одном приложении FastAPI, но в разных роутерах и сервисах. Разнести на два сервиса можно без изменения кода пакетов.

Все процессы асинхронные (asyncio). Тяжёлых вычислений нет, узкое место везде ввод-вывод, поэтому одного цикла событий на процесс достаточно. Масштабирование идёт числом процессов.

## 4. Структура репозитория

```
src/faas_billing/
  domain/         сущности и ошибки: Event, TariffVersion, RatedUsage (dataclass)
  pricing/        формула тарификации, чистые функции
  ingest/         валидация событий, публикация в очередь
  rating/         сценарий воркера: дедуп, расчёт, запись
  reports/        usage за период, счёт, сверка
  catalog/        тарифы, проекты, функции
  api/
    main.py       сборка приложения, lifespan
    deps.py       зависимости: сессия БД, текущий проект, админ
    routers/      events.py, functions.py, usage.py, tariffs.py, admin.py
    schemas.py    Pydantic-модели запросов и ответов
  storage/
    tables.py     описание таблиц (SQLAlchemy Core)
    repos.py      запросы
  queue/          publisher, consumer, настройка стрима
  worker/         __main__.py: цикл потребителя
  loadgen/        __main__.py: генератор нагрузки
  config.py       Settings (pydantic-settings)
  obs.py          логгер, метрики
migrations/       Alembic
tests/            unit/, integration/, e2e/
deploy/           docker-compose.prod.yml, .env.example
docs/             этот файл
pyproject.toml
uv.lock
Dockerfile
```

Правило зависимостей: `domain` и `pricing` не импортируют ничего из проекта и ничего из FastAPI, SQLAlchemy и NATS. `ingest`, `rating`, `reports`, `catalog` зависят от `domain`, `pricing` и интерфейсов (`typing.Protocol`), которые объявляют сами. `storage` и `queue` реализуют эти интерфейсы. `api` и точки входа собирают всё вместе.

Pydantic-модели из `api/schemas.py` не выходят за пределы слоя `api`. В сервисы передаются доменные dataclass.

## 5. Модель данных

### 5.1. Таблицы

Таблицы описаны в `storage/tables.py`, миграции генерирует Alembic. Ниже итоговая схема.

```sql
CREATE TABLE tariff_plans (
    id          UUID PRIMARY KEY,
    name        TEXT NOT NULL UNIQUE,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Версии неизменяемы: только INSERT.
CREATE TABLE tariff_versions (
    id               UUID PRIMARY KEY,
    plan_id          UUID NOT NULL REFERENCES tariff_plans(id),
    version          INT  NOT NULL,
    valid_from       TIMESTAMPTZ NOT NULL,
    price_call       NUMERIC(20,10) NOT NULL CHECK (price_call >= 0),
    price_ms         NUMERIC(20,10) NOT NULL CHECK (price_ms >= 0),
    price_gb_sec     NUMERIC(20,10) NOT NULL CHECK (price_gb_sec >= 0),
    price_vcpu_sec   NUMERIC(20,10) NOT NULL CHECK (price_vcpu_sec >= 0),
    cold_start_coef  NUMERIC(4,3)   NOT NULL CHECK (cold_start_coef BETWEEN 0 AND 1),
    min_billable_ms  INT NOT NULL CHECK (min_billable_ms >= 0),
    granularity_ms   INT NOT NULL CHECK (granularity_ms >= 1),
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (plan_id, version),
    UNIQUE (plan_id, valid_from)
);

CREATE TABLE projects (
    id              UUID PRIMARY KEY,
    name            TEXT NOT NULL,
    api_key_hash    BYTEA NOT NULL UNIQUE,      -- sha256 от ключа
    tariff_plan_id  UUID NOT NULL REFERENCES tariff_plans(id),
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE functions (
    id          UUID PRIMARY KEY,
    project_id  UUID NOT NULL REFERENCES projects(id),
    name        TEXT NOT NULL,
    memory_mb   INT NOT NULL CHECK (memory_mb > 0),      -- значения по умолчанию
    vcpu        NUMERIC(6,3) NOT NULL CHECK (vcpu > 0),
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (project_id, name)
);

-- Сырые события. Только INSERT. PK по event_id = дедупликация.
CREATE TABLE usage_events (
    event_id       UUID PRIMARY KEY,
    project_id     UUID NOT NULL,
    function_id    UUID NOT NULL REFERENCES functions(id),
    started_at     TIMESTAMPTZ NOT NULL,
    duration_ms    INT NOT NULL CHECK (duration_ms >= 0),
    cold_start_ms  INT NOT NULL DEFAULT 0 CHECK (cold_start_ms >= 0),
    memory_mb      INT NOT NULL,
    vcpu           NUMERIC(6,3) NOT NULL,
    status         TEXT NOT NULL CHECK (status IN ('ok','error')),
    payload_hash   BYTEA NOT NULL,              -- sha256 канонической формы
    received_at    TIMESTAMPTZ NOT NULL,        -- время приёма в Ingest
    processed_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX ON usage_events (function_id, started_at);

-- Результат расчёта, 1:1 с событием. Хранит разбивку и версию тарифа.
CREATE TABLE rated_usage (
    event_id           UUID PRIMARY KEY REFERENCES usage_events(event_id),
    tariff_version_id  UUID NOT NULL REFERENCES tariff_versions(id),
    billable_ms        INT NOT NULL,
    cost_call          NUMERIC(20,10) NOT NULL,
    cost_time          NUMERIC(20,10) NOT NULL,
    cost_memory        NUMERIC(20,10) NOT NULL,
    cost_cpu           NUMERIC(20,10) NOT NULL,
    cost_total         NUMERIC(20,10) NOT NULL
);

-- Агрегат для дашборда и счёта. Обновляется в той же транзакции.
CREATE TABLE usage_hourly (
    project_id         UUID NOT NULL,
    function_id        UUID NOT NULL,
    tariff_version_id  UUID NOT NULL,
    bucket             TIMESTAMPTZ NOT NULL,    -- date_trunc('hour', started_at)
    invocations        BIGINT NOT NULL,
    cold_starts        BIGINT NOT NULL,
    errors             BIGINT NOT NULL,
    billable_ms        BIGINT NOT NULL,
    cost_call          NUMERIC(24,10) NOT NULL,
    cost_time          NUMERIC(24,10) NOT NULL,
    cost_memory        NUMERIC(24,10) NOT NULL,
    cost_cpu           NUMERIC(24,10) NOT NULL,
    cost_total         NUMERIC(24,10) NOT NULL,
    PRIMARY KEY (project_id, function_id, tariff_version_id, bucket)
);
CREATE INDEX ON usage_hourly (project_id, bucket);

-- События, которые не удалось тарифицировать.
CREATE TABLE rejected_events (
    id           BIGSERIAL PRIMARY KEY,
    event_id     UUID,
    reason       TEXT NOT NULL,     -- conflict | unknown_function | no_tariff | invalid
    payload      JSONB NOT NULL,
    rejected_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Журнал административных действий.
CREATE TABLE audit_log (
    id         BIGSERIAL PRIMARY KEY,
    at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    actor      TEXT NOT NULL,       -- admin | project:<id>
    action     TEXT NOT NULL,       -- tariff_version.create, function.create ...
    entity_id  UUID,
    details    JSONB NOT NULL
);
```

### 5.2. Решения по данным

- **Сырое событие и расчёт лежат в разных таблицах.** `usage_events` хранит факт, `rated_usage` хранит интерпретацию. По паре таблиц можно пересчитать любую строку и сверить с сохранённой.
- **Версии тарифа без `valid_to`.** Действующая версия на момент `t` = строка с максимальным `valid_from <= t`. Версия никогда не обновляется, поэтому расчёт прошлых событий воспроизводим.
- **`valid_from` новой версии должен быть не раньше `now() + 5 минут`.** Задним числом цены менять нельзя. Запас в 5 минут нужен, чтобы кэш воркера успел увидеть версию до начала её действия.
- **Проект привязан к одному тарифному плану.** Изменение цен = новая версия плана. Смена плана у проекта в MVP не поддерживается.
- **Партиционирования нет.** Уникальный индекс в партиционированной таблице обязан включать ключ партиции, а дедупликация требует уникальности одного `event_id`. При росте: партиции по месяцу на `usage_events` плюс отдельная непартиционированная таблица ключей дедупликации.
- **`memory_mb` и `vcpu` в событии необязательны.** Если их нет, Ingest подставляет значения из `functions`.

## 6. Событие

```json
{
  "event_id": "0f3c6d5e-8a1b-4c2d-9e7f-2b1a4c6d8e90",
  "function_id": "7b1e...",
  "started_at": "2026-11-16T10:15:30.123Z",
  "duration_ms": 230,
  "cold_start_ms": 800,
  "memory_mb": 512,
  "vcpu": 0.5,
  "status": "ok"
}
```

| Поле | Правило |
| --- | --- |
| `event_id` | UUID, генерирует источник один раз на вызов. Повтор отправки использует тот же id |
| `duration_ms` | Чистое время исполнения без инициализации. 0…900 000 |
| `cold_start_ms` | Время инициализации. 0 при тёплом старте. 0…60 000 |
| `started_at` | Не позже `now + 5 мин` и не старше 30 дней |
| `status` | `ok` или `error`. Оба тарифицируются одинаково |

Схема события в коде:

```python
class EventIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event_id: UUID
    function_id: UUID
    started_at: AwareDatetime
    duration_ms: int = Field(ge=0, le=900_000)
    cold_start_ms: int = Field(default=0, ge=0, le=60_000)
    memory_mb: int | None = Field(default=None, gt=0)
    vcpu: Decimal | None = Field(default=None, gt=0, max_digits=6, decimal_places=3)
    status: Literal["ok", "error"]
```

`payload_hash` = sha256 от строки `function_id|started_at(ms)|duration_ms|cold_start_ms|memory_mb|vcpu|status`. Считается в Ingest после подстановки значений по умолчанию. `vcpu` в строку попадает в нормализованном виде с тремя знаками.

## 7. Путь события

```mermaid
sequenceDiagram
    participant C as Клиент
    participant I as Ingest API
    participant Q as JetStream
    participant W as Worker
    participant D as PostgreSQL
    C->>I: POST /v1/events (до 500 событий)
    I->>I: аутентификация, валидация, значения по умолчанию
    I->>Q: publish, Nats-Msg-Id = event_id
    Q-->>I: ack публикации
    I-->>C: 202 Accepted
    W->>Q: fetch (до 200 сообщений)
    W->>D: BEGIN
    W->>D: INSERT usage_events ON CONFLICT DO NOTHING RETURNING
    W->>W: расчёт для вставленных
    W->>D: INSERT rated_usage, UPSERT usage_hourly
    W->>D: COMMIT
    W->>Q: ack
```

### 7.1. Ingest API

1. Зависимость `current_project` проверяет API-ключ и возвращает проект.
2. Тело запроса принимается как список сырых объектов и валидируется поштучно (`EventIn.model_validate`). Так одно плохое событие не отклоняет всю пачку с кодом 422.
3. Функция должна принадлежать проекту. Кэш функций в памяти процесса, TTL 30 с.
4. Валидные события публикуются в `events.usage`. Публикации пачки идут параллельно через `asyncio.gather`, сервис ждёт подтверждения каждой.
5. Ответ 202 уходит только после подтверждений. Если NATS недоступен, ответ 503, клиент повторяет с теми же `event_id`.

Ответ содержит результат по каждому событию: `accepted` или `rejected` с причиной.

Соединения с PostgreSQL и NATS создаются один раз в `lifespan` приложения и закрываются при остановке.

### 7.2. Очередь

| Параметр | Значение |
| --- | --- |
| Stream | `EVENTS`, subjects `events.usage`, `events.dlq` |
| Storage | file |
| Retention | limits, `MaxAge` 7 дней |
| Duplicate window | 2 минуты |
| Consumer | durable `rater`, pull, `AckExplicit` |
| `AckWait` | 30 с |
| `MaxDeliver` | 5 |
| `MaxAckPending` | 1000 |

Стрим и потребитель создаёт воркер при старте, операция идемпотентна.

### 7.3. Worker

Один процесс, один цикл: `await sub.fetch(200, timeout=0.5)`, затем одна транзакция на пачку.

1. Разобрать сообщения. Нечитаемые: в `rejected_events` с `invalid`, ack.
2. Вставить события одним запросом:

```python
stmt = (
    pg_insert(usage_events)
    .values(rows)
    .on_conflict_do_nothing(index_elements=["event_id"])
    .returning(usage_events.c.event_id)
)
inserted = set((await conn.execute(stmt)).scalars())
```

3. Для невставленных: сравнить `payload_hash` с сохранённым. Совпал: обычный дубль, счётчик `duplicates_total`. Не совпал: запись в `rejected_events` с `conflict`. В обоих случаях первое событие остаётся в силе. Дубли внутри одной пачки убираются до вставки по тому же правилу.
4. Для вставленных: найти версию тарифа на `started_at`, вызвать `pricing.rate`, вставить `rated_usage`.
5. Сложить вставленные события по ключу агрегата в памяти и сделать один upsert на ключ: `on_conflict_do_update` с `invocations = usage_hourly.invocations + excluded.invocations` и так далее.
6. `COMMIT`, затем ack всей пачки.

Ошибки:

| Ошибка | Действие |
| --- | --- |
| БД недоступна, дедлок, таймаут | `ROLLBACK`, `nak` с задержкой 1 с, 5 с, 30 с. Сообщения придут снова |
| Нет версии тарифа на `started_at` | `rejected_events` с `no_tariff`, ack |
| Функция удалена или не найдена | `rejected_events` с `unknown_function`, ack |
| Исчерпан `MaxDeliver` | Копия в `events.dlq`, запись в `rejected_events` |

Кэш тарифов: версии всех планов в памяти, фоновая задача обновляет раз в 30 с. Версии неизменяемы, поэтому кэш не может устареть по содержимому, только не знать о новой версии. Правило «`valid_from` не раньше чем через 5 минут» закрывает это окно.

Остановка: обработчик SIGTERM выставляет флаг, цикл заканчивает текущую пачку, закрывает соединения и выходит.

## 8. Тарификация

Модуль `faas_billing/pricing`, без ввода-вывода и без сторонних зависимостей.

```python
@dataclass(frozen=True, slots=True)
class Tariff:
    price_call: Decimal
    price_ms: Decimal
    price_gb_sec: Decimal
    price_vcpu_sec: Decimal
    cold_start_coef: Decimal
    min_billable_ms: int
    granularity_ms: int

@dataclass(frozen=True, slots=True)
class Usage:
    duration_ms: int
    cold_start_ms: int
    memory_mb: int
    vcpu: Decimal

@dataclass(frozen=True, slots=True)
class Cost:
    billable_ms: int
    call: Decimal
    time: Decimal
    memory: Decimal
    cpu: Decimal
    total: Decimal

def rate(tariff: Tariff, usage: Usage) -> Cost: ...
```

Алгоритм:

```
raw        = duration_ms + cold_start_coef · cold_start_ms
billable   = max(min_billable_ms, ceil(raw / granularity_ms) · granularity_ms)
cost_call  = price_call
cost_time  = billable · price_ms
cost_mem   = (billable / 1000) · (memory_mb / 1024) · price_gb_sec
cost_cpu   = (billable / 1000) · vcpu · price_vcpu_sec
cost_total = cost_call + cost_time + cost_mem + cost_cpu
```

Правила работы с `Decimal`:

- `float` в расчётах не появляется нигде. `Decimal` создаётся только из `str` или `int`. Pydantic разбирает число из JSON в `Decimal` по его текстовой записи, asyncpg отдаёт `NUMERIC` как `Decimal`.
- Округление вверх делается через `to_integral_value(rounding=ROUND_CEILING)`, а не через `math.ceil`.
- Компоненты приводятся к 10 знакам (`quantize`) перед записью. Промежуточного округления нет.
- Точность контекста по умолчанию (28 значащих цифр) достаточна, менять её не нужно.
- В JSON-ответах суммы отдаются строками, чтобы клиент не превратил их во `float`.

Контрольные значения для тестов (тариф v1: 0,0002 / 0,000001 / 0,004 / 0,012, α = 0,5, min 10 мс, шаг 1 мс; функция 512 МБ, 0,5 vCPU):

| Случай | billable_ms | cost_total |
| --- | --- | --- |
| 230 мс, тёплый | 230 | 0,00227 |
| 230 мс, cold start 800 мс | 630 | 0,00587 |
| 3 мс, тёплый | 10 | 0,00029 |
| 230 мс, cold start 801 мс | 631 | 0,005879 |

## 9. Счёт и usage за период

Чтение идёт только из `usage_hourly`. Период задаётся полуинтервалом `[from, to)` в UTC, границы кратны часу.

Счёт за период:

1. Сгруппировать `usage_hourly` по `function_id` и `tariff_version_id`.
2. Каждая группа даёт строку счёта: число вызовов, cold start, `billable_ms`, четыре компонента стоимости.
3. Сумма строки округляется до копеек (`ROUND_HALF_UP`). Итог счёта = сумма округлённых строк.

Счёт считается на лету и не сохраняется. Опоздавшее событие попадает в свой час и появляется при следующем запросе счёта за тот же период. Закрытие периода со снимком счёта и корректировками в следующем периоде в MVP не входит.

Проверка целостности (`GET /v1/admin/reconcile`): `SUM(rated_usage.cost_total)` за период должна совпадать с `SUM(usage_hourly.cost_total)`. Расхождение означает ошибку в воркере.

## 10. HTTP API

Базовый путь `/v1`. Формат JSON. Аутентификация реализована зависимостями FastAPI:

- проектные методы: `Authorization: Bearer <api_key>`, зависимость `current_project`;
- административные: `X-Admin-Token: <токен из env>`, зависимость `require_admin`.

| Метод | Путь | Доступ | Назначение |
| --- | --- | --- | --- |
| POST | `/events` | проект | Приём пачки событий, до 500 штук. Ответ 202 |
| POST | `/functions` | проект | Регистрация функции (онбординг) |
| GET | `/functions` | проект | Список функций проекта |
| GET | `/usage?from&to&function_id&group_by=hour\|day` | проект | Ряд потребления и стоимости |
| GET | `/invoice?from&to` | проект | Счёт за период с разбивкой по функциям и версиям тарифа |
| GET | `/events/{event_id}` | проект | Событие, его расчёт и версия тарифа. Для аудита |
| POST | `/pricing/estimate` | проект | Расчёт стоимости по параметрам без записи. Калькулятор |
| GET | `/tariff` | проект | Действующая версия тарифа и история версий |
| POST | `/admin/projects` | админ | Создать проект, вернуть API-ключ один раз |
| POST | `/admin/tariff-plans` | админ | Создать план с первой версией |
| POST | `/admin/tariff-plans/{id}/versions` | админ | Добавить версию |
| GET | `/admin/rejected-events` | админ | Отклонённые события |
| GET | `/admin/reconcile?from&to` | админ | Сверка агрегатов с построчными данными |
| GET | `/healthz`, `/readyz`, `/metrics` | открыт | Служебные |

Онбординг новой функции: один `POST /functions`, после него можно слать события с её `function_id`.

Формат ошибки единый, включая ошибки валидации FastAPI (переопределён обработчик `RequestValidationError`):

```json
{ "error": { "code": "validation_failed", "message": "duration_ms must be >= 0", "field": "events[3].duration_ms" } }
```

Коды: 400 невалидный запрос, 401 нет или неверный ключ, 404 не найдено, 409 конфликт (имя функции, `valid_from`), 413 пачка больше лимита, 422 бизнес-правило (`valid_from` в прошлом), 503 очередь или БД недоступны.

Документация API генерируется FastAPI из типов: Swagger UI по `/docs`, спецификация по `/openapi.json`. Отдельный файл спецификации вручную не ведётся.

## 11. Гарантии

### 11.1. Дедупликация

| Уровень | Механизм | Что ловит |
| --- | --- | --- |
| 1 | JetStream, `Nats-Msg-Id = event_id`, окно 2 мин | Быстрые повторы клиента и ретраи Ingest |
| 2 | `PRIMARY KEY (event_id)` + `ON CONFLICT DO NOTHING` | Всё остальное: повтор через час, повторная доставка после падения воркера |

Уровень 2 достаточен сам по себе. Уровень 1 только снижает нагрузку на БД.

Итог: доставка at-least-once плюс идемпотентная запись дают ровно один учёт каждого `event_id`.

### 11.2. Сценарии отказов

| Сценарий | Что происходит | Результат |
| --- | --- | --- |
| Клиент не получил 202 и повторил | Тот же `event_id`, отсекается на уровне 1 или 2 | Учтено один раз |
| Ingest упал после publish, до ответа | Клиент повторяет | Учтено один раз |
| Worker упал до `COMMIT` | Транзакция откатилась, сообщения придут повторно через `AckWait` | Учтено один раз |
| Worker упал после `COMMIT`, до ack | Повторная доставка, все строки уже есть, `ON CONFLICT` | Учтено один раз |
| PostgreSQL недоступен | Worker делает `nak`, события копятся в стриме до 7 дней | Задержка, потерь нет |
| NATS недоступен | Ingest отвечает 503 | Клиент повторяет позже |
| Событие пришло после смены тарифа | Версия выбирается по `started_at` | Посчитано по старой цене |

### 11.3. Аудит

Для любой суммы в счёте можно пройти цепочку: строка счёта, затем `usage_hourly`, затем `rated_usage` с разбивкой и `tariff_version_id`, затем `usage_events` с исходными значениями. `GET /events/{event_id}` отдаёт последние три звена одним ответом.

Все административные изменения пишутся в `audit_log` в той же транзакции, что и само изменение.

## 12. Конфигурация

Класс `Settings` (pydantic-settings) читает env один раз при старте. Неверное или отсутствующее значение роняет процесс сразу с понятной ошибкой.

| Переменная | Пример | Назначение |
| --- | --- | --- |
| `DATABASE_URL` | `postgresql+asyncpg://billing:***@postgres:5432/billing` | Подключение к БД |
| `NATS_URL` | `nats://nats:4222` | Подключение к очереди |
| `ADMIN_TOKEN` | секрет | Доступ к `/admin/*` |
| `INGEST_MAX_BATCH` | `500` | Лимит событий в запросе |
| `WORKER_BATCH_SIZE` | `200` | Размер пачки воркера |
| `WORKER_FETCH_WAIT` | `0.5` | Ожидание пачки, секунды |
| `TARIFF_CACHE_TTL` | `30` | Период обновления кэша тарифов, секунды |
| `DB_POOL_SIZE` | `10` | Размер пула соединений на процесс |
| `LOG_LEVEL` | `info` | Уровень логов |

Секреты только через env, в репозитории лежит `.env.example`.

## 13. Наблюдаемость

Логи: structlog, JSON, поля `request_id`, `project_id`, `event_id` где применимо. `request_id` проставляет middleware и кладёт в `contextvars`.

Метрики Prometheus:

| Метрика | Тип | Где |
| --- | --- | --- |
| `ingest_events_total{result}` | counter | api |
| `http_request_duration_seconds{route,code}` | histogram | api |
| `rater_events_total{result}` (rated, duplicate, conflict, rejected) | counter | worker |
| `rater_batch_duration_seconds` | histogram | worker |
| `rater_lag_seconds` (now − `received_at` последнего события) | gauge | worker |
| `queue_pending_messages` | gauge | worker |

Воркер отдаёт `/metrics` и `/healthz` на отдельном порту через встроенный сервер `prometheus_client`.

`/readyz` проверяет соединение с PostgreSQL и NATS.

## 14. Тесты

| Уровень | Что проверяет | Инструмент |
| --- | --- | --- |
| Unit | `pricing.rate` на таблице из раздела 8, валидация событий, выбор версии тарифа | pytest, `parametrize` |
| API | Роутеры, коды ответов, формат ошибок, аутентификация | httpx `AsyncClient` поверх приложения |
| Интеграционные | Запросы, дедупликация, upsert агрегата, конфликт хэша | testcontainers (PostgreSQL, NATS) |
| Сквозной | `loadgen` шлёт N событий с 10% дублей. Проверка: `count(usage_events) = N`, сумма счёта равна эталону, reconcile без расхождений | docker-compose + скрипт |
| Нагрузочный | Пропускная способность и отставание воркера | `loadgen --rps` |

Режимы `loadgen`: `--rps`, `--cold-ratio`, `--dup-ratio`, `--late-ratio`, `--seed`. С фиксированным `--seed` поток воспроизводим, эталонная сумма считается тем же модулем `pricing`.

## 15. Деплой

Один VPS, `docker-compose`:

| Сервис | Образ | Заметки |
| --- | --- | --- |
| `postgres` | postgres:16 | volume, healthcheck |
| `nats` | nats:2 с флагом `-js` | volume для стрима |
| `migrate` | свой | `alembic upgrade head`, один раз перед `api` и `worker` |
| `api` | свой | `uvicorn ... --workers 2`, порт 8000 только во внутренней сети |
| `worker` | свой | `python -m faas_billing.worker`, можно `--scale worker=2` |
| `ui` | nginx | собранный фронтенд из репозитория faas-billing-frontend |
| `traefik` | traefik:v3 | TLS Let's Encrypt, `/` на ui, `/v1`, `/docs`, `/openapi.json` на api; маршруты в labels |

Образ бэкенда один на все процессы, команда задаётся в compose. Сборка в два этапа на `python:3.12-slim`: первый ставит зависимости через `uv sync --frozen` в виртуальное окружение, второй копирует окружение и код. Процесс запускается не от root.

CI в Сфера.Код: `ruff check`, `ruff format --check`, `mypy`, `pytest`, сборка образа. Деплой: `docker compose pull && docker compose up -d` по SSH из pipeline на ветке `main`.

## 16. Масштабирование

MVP рассчитан на один узел. Один процесс Python использует одно ядро, поэтому рост идёт числом процессов.

| Узкое место | Решение |
| --- | --- |
| API не успевает принимать | Больше процессов uvicorn. Состояния в процессе нет, кроме кэша функций |
| Один воркер не успевает | Несколько воркеров на одном durable consumer. Корректность сохраняется, так как запись идемпотентна |
| Конкуренция за строки `usage_hourly` | Upsert уже идёт по одному разу на ключ в пачке. Дальше: ключ партиционирования в subject по `project_id` |
| Пул соединений | `DB_POOL_SIZE` × число процессов не должно превышать `max_connections`. При росте: pgbouncer |
| Рост `usage_events` | Партиции по месяцу и отдельная таблица ключей дедупликации |
| Тяжёлые отчёты | Дневной агрегат поверх часового или колоночное хранилище для аналитики |

Python на этом пути медленнее компилируемых языков. Пакетная обработка в воркере (одна транзакция и три запроса на пачку) убирает большую часть разницы, потому что время уходит в БД, а не в интерпретатор. Реальный предел стоит измерить `loadgen` к показу 3.

## 17. Привязка к показам

| Показ | Что готово в бэкенде |
| --- | --- |
| 1, неделя 3 | Этот документ, схема БД, каркас приложения с `/docs` |
| 2, неделя 6 | `POST /events` с валидацией, `pricing` с тестами, `POST /pricing/estimate`, `loadgen`. Допустимо писать из Ingest прямо в БД |
| 3, неделя 9 | Очередь и воркер, все таблицы, версии тарифов, `/usage`, `/invoice`, интеграционные тесты |
| 4, неделя 12 | Деплой, дедупликация на демо через `loadgen --dup-ratio`, `/events/{id}`, reconcile, метрики, документация API |

## 18. Открытые вопросы

- Нужна ли мультиарендность. В условии кейса пункт «Упрощение» запрещает регистрацию пользователей. Здесь принято: проекты с API-ключами без регистрации. Уточнить у преподавателя.
- Тарифицировать ли вызовы со `status = error`. Принято: да, как обычные.
- Нужен ли сохранённый счёт с закрытием периода. Принято: нет, счёт считается на лету.
