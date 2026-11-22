# FaaS-биллинг: контракт API (версия бэкенда)

Ответ бэкенда на документ «FaaS-биллинг: контракт API для фронтенда» от 16.11.2026.
Все 16 эндпоинтов приняты. Состав данных сохранён, изменены несколько полей и путей.
Изменения собраны в разделе 2, ответы на открытые вопросы в разделе 3.

Статус: предложение бэкенда, ждёт подтверждения фронта.

## 1. Общие правила

| Правило | Значение |
| --- | --- |
| Базовый путь | `/v1`, запросы и ответы в JSON, UTF-8 |
| Время | UTC, ISO 8601 с миллисекундами и `Z`: `2026-10-28T13:30:01.114Z` |
| Период | `from` включительно, `to` не включая |
| Идентификаторы | Непрозрачные строки (UUID). Фронт их не разбирает и не строит сам |
| Деньги | Строка с десятичной точкой. Валюта одна, RUB |
| Клиент | Один. Поля клиента (tenant) нет |

**Точность денег.** Ставки: до 10 знаков после точки. Стоимость одного события: 10 знаков. Суммы в агрегатах (сводка, ряд, топ, счёт): 4 знака, округление half-up. Там, где есть разбивка, каждая часть округляется отдельно, а итог равен сумме округлённых частей. Поэтому части всегда сходятся с итогом, но итог за месяц может отличаться от суммы точек ряда на единицы последнего знака.

**Границы периода в агрегатах.** Эндпоинты потребления читают часовые агрегаты. `from` округляется вниз до часа, `to` вверх. Фактический период возвращается в ответе.

**Сутки.** При `granularity=day` сутки считаются по UTC.

**Пагинация** курсорная: `limit` (по умолчанию 50, максимум 200) и `cursor`. Ответ `{ "items": [...], "next_cursor": "..." }`, в конце списка `next_cursor` равен `null`. Курсор непрозрачный, живёт вместе с набором фильтров: при смене фильтра курсор сбрасывается.

**Авторизация.** Эндпоинты интерфейса открыты. `POST /v1/events` требует ключ функции: `Authorization: Bearer <api_key>`. Запросы, которые что-то создают, могут передать заголовок `X-Actor` (до 64 символов), он попадёт в журнал аудита. Без заголовка пишется `operator`.

**CORS** разрешён для адресов из настройки сервера `CORS_ORIGINS`: адрес фронта на деплое и `http://localhost:5173`.

**Опрос.** Дашборд можно опрашивать раз в 3–5 секунд. SSE и WebSocket не будет. Данные отстают от приёма события на время обработки, обычно секунды.

**Документация.** Swagger UI по `/docs`, спецификация по `/openapi.json`. При расхождении с этим файлом верна спецификация.

### Ошибки

```json
{
  "error": {
    "code": "validation_error",
    "message": "valid_from должен быть не раньше чем через 60 секунд",
    "field": "valid_from",
    "details": [
      { "field": "valid_from", "message": "valid_from должен быть не раньше чем через 60 секунд" }
    ]
  }
}
```

`field` и `message` описывают первую ошибку. `details` есть только у `validation_error` и содержит все ошибки, чтобы подсветить несколько полей формы сразу. Для вложенных полей путь через точку: `rates.price_per_call`, `events[3].duration_ms`.

| HTTP | `code` | Когда |
| --- | --- | --- |
| 400 | `bad_request` | Тело не разбирается как JSON |
| 401 | `unauthorized` | Нет или неверный ключ функции. Только `POST /v1/events` |
| 404 | `not_found` | Нет объекта с таким id |
| 409 | `conflict` | Повтор имени функции или плана |
| 413 | `payload_too_large` | Больше 500 событий в запросе |
| 422 | `validation_error` | Ошибка в поле тела или в параметре запроса |
| 503 | `unavailable` | Очередь или БД недоступны. Запрос можно повторить |

## 2. Что изменено относительно предложения фронта

| № | Было | Стало | Почему |
| --- | --- | --- | --- |
| 1 | Три ставки: за вызов, за ГБ·с, за vCPU·с | Четыре: добавлена `price_per_ms`, ставка за миллисекунду исполнения | В кейсе три составляющие цены: вызов, время, ресурсы. В W3 поля «время исполнения» и «память» теперь разные ставки, дубль ГБ·с исчезает. При `price_per_ms = "0"` получается исходная модель фронта |
| 2 | Разбивка `calls`, `duration`, `resources`, `cold_start`, `free_tier` | `calls`, `duration`, `memory`, `cpu`, `cold_start` | Следствие п. 1. `duration` теперь плата за время, ресурсы разделены на память и CPU. `free_tier` убран до реализации free tier |
| 3 | `GET /v1/invoices/current?period=2026-10` | `GET /v1/invoices/{period}`, где `period` это `YYYY-MM` или `current` | Идентификатор счёта равен периоду. Путь `/v1/invoices/current` продолжает работать и отдаёт текущий месяц |
| 4 | Строки счёта по типам | Строки по типам внутри каждой версии тарифа, в строке есть `plan` | Планов может быть несколько, версия может смениться в середине месяца |
| 5 | В тексте ошибки упоминается `end_ts` | У события есть только `start_ts`, `duration_ms`, `init_ms` | Одно представление длительности, нечему противоречить |
| 6 | `POST /v1/plans` возвращает объект версии | Возвращает план с вложенной версией | Фронту нужен `id` созданного плана |
| 7 | Нет | У версии есть `status` и `created_by`, у плана `scheduled_version` | Новая версия начинает действовать в будущем, это надо показать в W3 |
| 8 | Нет | В калькуляторе необязательные `cold_calls` и `init_ms` | Чтобы посчитать вклад cold start |
| 9 | Нет | В журнале событий `reason_code` рядом с `reason` | Машинный код для фильтра и иконки, текст для показа |
| 10 | Нет | `details` в ошибке валидации | Подсветка нескольких полей формы |

Не изменено: общие правила, пагинация, формат времени, состав эндпоинтов и их номера.

## 3. Ответы на открытые вопросы

1. **Cold start в разбивке.** Отдельная часть, складывается с остальными. Одинаково на дашборде и в счёте. Формулировку «в том числе» в W5 нужно убрать. Как считается, описано в разделе 4.
2. **Обновление дашборда.** Опрос раз в 3–5 секунд. SSE и WebSocket не делаем.
3. **Поле `actor`.** Строка из заголовка `X-Actor`, по умолчанию `operator`.
4. **Отклонённые события и дубли.** Хранятся. Журнал показывает каждое пришедшее событие со статусом `accepted`, `duplicate` или `rejected`.
5. **`valid_from` в прошлом.** Для новой версии существующего плана нельзя: не раньше чем через 60 секунд от момента запроса и позже `valid_from` предыдущей версии. Если поле не передано, сервер ставит «сейчас + 60 секунд». Для первой версии нового плана можно любую дату, по умолчанию «сейчас».
6. **Один клиент или несколько.** Один. Поля клиента не будет.

## 4. Модель расчёта

Нужна фронту для подписей и для блока аудита. Считает всегда бэкенд.

```
exec_ms  = max(min_duration_ms, round_up(duration_ms, rounding_ms))
init_bms = round_up(init_ms, rounding_ms)
gb       = memory_mb / 1024

calls    = price_per_call
duration = exec_ms · price_per_ms
memory   = exec_ms / 1000 · gb   · price_per_gb_second
cpu      = exec_ms / 1000 · vcpu · price_per_vcpu_second

cold_start при cold_start_policy:
  free           0
  as_duration    init_bms · price_per_ms
                 + init_bms / 1000 · (gb · price_per_gb_second + vcpu · price_per_vcpu_second)
  separate_rate  init_bms / 1000 · cold_start_rate_per_second

cost = calls + duration + memory + cpu + cold_start
```

`duration_ms` это чистое время исполнения, `init_ms` это время инициализации при холодном старте. Они не пересекаются. Событие считается по версии тарифа, действовавшей на `start_ts`. Вызовы со статусом `error` тарифицируются как обычные.

Числа в примерах ниже посчитаны по версии 3 плана Standard: `price_per_call` 0.0000002, `price_per_ms` 0.000000001, `price_per_gb_second` 0.0000166, `price_per_vcpu_second` 0.000018, политика `as_duration`, функции с 512 МБ и 0,5 vCPU.

## 5. Сводка эндпоинтов

Сроки в таблице взяты из запроса фронта.

| № | Метод и путь | Экран | Срок | Источник данных |
| --- | --- | --- | --- | --- |
| 0 | `POST /v1/events` | пример curl в W4 | Показ 2 | очередь |
| 1 | `GET /v1/usage/summary` | W1 | Показ 2 | часовые агрегаты |
| 2 | `GET /v1/usage/timeseries` | W1, W2 | Показ 2 | часовые агрегаты |
| 3 | `GET /v1/usage/top-functions` | W1 | Показ 2 | часовые агрегаты |
| 4 | `GET /v1/functions` | фильтры, W4 | Показ 2 | |
| 5 | `POST /v1/functions` | W4 | Показ 2 | |
| 6 | `GET /v1/functions/{id}/events` | W2, W4 | Показ 2 | события |
| 7 | `GET /v1/plans` | W3, W4 | Показ 2 | |
| 8 | `POST /v1/plans` | W3 | Показ 2 | |
| 9 | `GET /v1/plans/{id}/versions` | W3 | Показ 2 | |
| 10 | `POST /v1/plans/{id}/versions` | W3 | Показ 2 | |
| 11 | `GET /v1/functions/{id}` | W2 | до 04.12 | события |
| 12 | `POST /v1/plans/calculate` | W3 | до 04.12 | |
| 13 | `GET /v1/invoices/{period}` | W5 | до 04.12 | часовые агрегаты |
| 14 | `GET /v1/invoices/{period}/lines/{line_id}/audit` | W5 | до 04.12 | события |
| 15 | `GET /v1/events` | W6 | до 04.12 | журнал |
| 16 | `GET /v1/audit-log` | W6 | до 04.12 | |

Эндпоинты 1–3 и 13 можно опрашивать часто. Эндпоинты 11 и 14 читают сырые события, их не нужно опрашивать чаще раза в 30 секунд.

## 6. Приём событий

### 0. POST /v1/events

Вызывает платформа, не фронт. Функция определяется по ключу, поэтому `function_id` в теле нет. До 500 событий в запросе.

Запрос:

```json
{
  "events": [
    {
      "invocation_id": "b02c7e10",
      "start_ts": "2026-10-28T13:30:01.540Z",
      "duration_ms": 455,
      "init_ms": 320,
      "memory_mb": 512,
      "vcpu": 0.5,
      "status": "ok"
    }
  ]
}
```

| Поле | Тип | Обязательное | Правило |
| --- | --- | --- | --- |
| `invocation_id` | string | да | 1–64 символа, `A-Z a-z 0-9 _ -`. Ключ дедупликации в пределах функции. Повторная отправка использует тот же id |
| `start_ts` | datetime | да | Не позже «сейчас + 5 минут», не старше 30 дней |
| `duration_ms` | int | да | 0…900000 |
| `init_ms` | int | нет, по умолчанию 0 | 0…60000. Больше нуля означает холодный старт |
| `memory_mb` | int | да | Больше 0 |
| `vcpu` | number | да | Больше 0, до 3 знаков |
| `status` | string | нет, по умолчанию `ok` | `ok` или `error` |

Ответ 202:

```json
{
  "accepted": 1,
  "rejected": 0,
  "results": [
    { "invocation_id": "b02c7e10", "status": "accepted", "reason_code": null, "reason": null }
  ]
}
```

`accepted` значит «принято в очередь». Одно невалидное событие не отклоняет всю пачку: у него будет `status: "rejected"` и причина. Дубликат на этом шаге не определяется, его статус виден в журнале (эндпоинт 15). Ответ 202 приходит и в том случае, когда отклонены все события пачки.

Ошибки: 400, 401, 413, 503.

Пример для экрана онбординга:

```bash
curl -X POST https://<host>/v1/events \
  -H "Authorization: Bearer fb_live_8f3a...c1" \
  -H "Content-Type: application/json" \
  -d '{"events":[{"invocation_id":"test-1","start_ts":"2026-10-28T13:30:01.540Z","duration_ms":120,"memory_mb":256,"vcpu":0.25}]}'
```

## 7. Дашборд (W1)

Общие параметры эндпоинтов 1–3:

| Параметр | Тип | Обязательный | Описание |
| --- | --- | --- | --- |
| `from` | datetime | да | Начало периода |
| `to` | datetime | да | Конец периода, позже `from` |
| `function_id` | string | нет | Только одна функция |

### 1. GET /v1/usage/summary

```json
{
  "period": { "from": "2026-10-01T00:00:00.000Z", "to": "2026-11-01T00:00:00.000Z" },
  "calls": 1284500,
  "calls_change_pct": 12.0,
  "cold_calls": 41200,
  "duration_ms_sum": 96120400,
  "duration_ms_avg": 74.8,
  "gb_seconds": "48060.200",
  "vcpu_seconds": "48060.200",
  "cost_total": "2.2572",
  "cost_breakdown": {
    "calls": "0.2569",
    "duration": "0.0961",
    "memory": "0.7978",
    "cpu": "0.8651",
    "cold_start": "0.2413"
  },
  "updated_at": "2026-10-28T13:30:04.000Z"
}
```

| Поле | Описание |
| --- | --- |
| `calls_change_pct` | Изменение к предыдущему периоду той же длины, один знак. `null`, если в предыдущем периоде вызовов не было |
| `duration_ms_sum`, `duration_ms_avg` | По исходному `duration_ms`, без округления тарифа и без `init_ms` |
| `gb_seconds`, `vcpu_seconds` | По тарифицируемому времени исполнения, 3 знака |
| `cost_breakdown` | Части в сумме дают `cost_total` |
| `updated_at` | Время обработки последнего события. `null`, если событий ещё не было |

Ошибки: 404 (нет функции), 422.

### 2. GET /v1/usage/timeseries

Дополнительный параметр `granularity`: `hour` или `day`, обязательный. Пустые интервалы возвращаются с нулями. Точки идут от старых к новым. Не больше 1000 точек на запрос, иначе 422 с `field: "granularity"`.

```json
{
  "granularity": "day",
  "points": [
    {
      "bucket_ts": "2026-10-27T00:00:00.000Z",
      "calls": 43100,
      "cold_calls": 1380,
      "duration_ms_sum": 3225000,
      "gb_seconds": "1612.500",
      "vcpu_seconds": "1612.500",
      "cost": "0.0757"
    }
  ]
}
```

### 3. GET /v1/usage/top-functions

Параметр `limit`: по умолчанию 10, максимум 50. Сортировка по убыванию `cost`. Без пагинации. Параметр `function_id` не принимается.

```json
{
  "items": [
    {
      "function_id": "5b0e1a52-3c1d-4f5e-9a70-1d2c3b4a5f60",
      "name": "resize-image",
      "calls": 640100,
      "cold_start_pct": 2.1,
      "cost": "1.1438"
    }
  ]
}
```

## 8. Функции (W2, W4)

Объект `plan` во всех ответах: `{ "id", "name", "version" }`, где `version` это номер версии, действующей сейчас.

### 4. GET /v1/functions

С пагинацией. Сортировка от новых к старым по `created_at`.

```json
{
  "items": [
    {
      "id": "5b0e1a52-3c1d-4f5e-9a70-1d2c3b4a5f60",
      "name": "resize-image",
      "mode": "production",
      "plan": { "id": "0c9d7e11-6a2b-4c3d-8e4f-5a6b7c8d9e0f", "name": "Standard", "version": 3 },
      "created_at": "2026-10-01T09:00:00.000Z"
    }
  ],
  "next_cursor": null
}
```

### 5. POST /v1/functions

Запрос:

```json
{ "name": "resize-image", "plan_id": "0c9d7e11-6a2b-4c3d-8e4f-5a6b7c8d9e0f" }
```

| Поле | Правило |
| --- | --- |
| `name` | 1–63 символа, строчные латинские буквы, цифры и дефис, начинается с буквы или цифры. Уникально |
| `plan_id` | Существующий план |
| `mode` | Необязательное. В MVP принимается только `production`. Режим `sandbox` отложен, в ответах поле всегда `production` |

Ответ 201:

```json
{
  "id": "5b0e1a52-3c1d-4f5e-9a70-1d2c3b4a5f60",
  "name": "resize-image",
  "mode": "production",
  "plan": { "id": "0c9d7e11-6a2b-4c3d-8e4f-5a6b7c8d9e0f", "name": "Standard", "version": 3 },
  "api_key": "fb_live_8f3a52c07d1e4b9a8c6f0e2d4b6a80c1",
  "created_at": "2026-10-28T13:29:40.000Z"
}
```

`api_key` приходит целиком только в этом ответе. Бэкенд хранит хэш, получить ключ повторно нельзя.

Ошибки: 409 (имя занято, `field: "name"`), 422 (в том числе неизвестный `plan_id`, `field: "plan_id"`).

### 6. GET /v1/functions/{id}/events

Принятые и тарифицированные события функции. С пагинацией, сортировка по `start_ts` от новых к старым. Необязательные `from` и `to` фильтруют по `start_ts`.

Для статуса «событие получено» в W4: запрос с `limit=1`, непустой `items` означает, что первое событие обработано.

```json
{
  "items": [
    {
      "invocation_id": "b02c7e10",
      "start_ts": "2026-10-28T13:30:01.540Z",
      "duration_ms": 455,
      "init_ms": 320,
      "memory_mb": 512,
      "vcpu": 0.5,
      "cold_start": true,
      "status": "ok",
      "plan_version": 3,
      "cost": "0.0000143825"
    }
  ],
  "next_cursor": "eyJ0cyI6..."
}
```

`cold_start` равно `init_ms > 0`. Дубли и отклонённые события здесь не показываются, они есть в журнале (эндпоинт 15).

Ошибки: 404, 422.

### 11. GET /v1/functions/{id}

Параметры `from` и `to` обязательные, период не длиннее 31 дня.

```json
{
  "id": "5b0e1a52-3c1d-4f5e-9a70-1d2c3b4a5f60",
  "name": "resize-image",
  "mode": "production",
  "plan": { "id": "0c9d7e11-6a2b-4c3d-8e4f-5a6b7c8d9e0f", "name": "Standard", "version": 3 },
  "created_at": "2026-10-01T09:00:00.000Z",
  "stats": {
    "calls": 640100,
    "duration_ms_sum": 51208000,
    "duration_ms": { "p50": 58, "p95": 140, "p99": 410 },
    "cold_start": {
      "calls": 13442,
      "calls_pct": 2.1,
      "init_ms_avg": 320,
      "cost": "0.0787",
      "cost_pct": 6.9
    },
    "cost_total": "1.1438"
  }
}
```

Если событий за период нет, счётчики равны нулю, суммы `"0.0000"`, а перцентили, `init_ms_avg`, `calls_pct` и `cost_pct` равны `null`.

Ошибки: 404, 422.

## 9. Тарифы (W3)

Версии неизменяемы. Методов `PUT`, `PATCH` и `DELETE` нет.

Объект версии:

```json
{
  "version": 3,
  "status": "active",
  "valid_from": "2026-10-01T00:00:00.000Z",
  "price_per_call": "0.0000002",
  "price_per_ms": "0.000000001",
  "price_per_gb_second": "0.0000166",
  "price_per_vcpu_second": "0.000018",
  "rounding_ms": 1,
  "min_duration_ms": 1,
  "cold_start_policy": "as_duration",
  "cold_start_rate_per_second": null,
  "created_at": "2026-09-30T09:12:00.000Z",
  "created_by": "ops-anna"
}
```

| Поле | Правило |
| --- | --- |
| `status` | `scheduled` (ещё не действует), `active` (действует сейчас), `archived` (заменена следующей). Вычисляется, в запросах не передаётся |
| `price_per_*` | Строка, не меньше 0, до 10 знаков после точки |
| `rounding_ms` | Целое 1…1000. Время округляется вверх до кратного |
| `min_duration_ms` | Целое 0…60000 |
| `cold_start_policy` | `free`, `as_duration`, `separate_rate` |
| `cold_start_rate_per_second` | Обязательно при `separate_rate`, иначе `null` |
| `valid_from` | См. ответ 5 в разделе 3 |

Ставки возвращаются в том виде, в каком были введены, без дополнения нулями.

### 7. GET /v1/plans

Без пагинации.

```json
{
  "items": [
    {
      "id": "0c9d7e11-6a2b-4c3d-8e4f-5a6b7c8d9e0f",
      "name": "Standard",
      "current_version": { "version": 3, "valid_from": "2026-10-01T00:00:00.000Z" },
      "scheduled_version": null,
      "created_at": "2026-08-01T10:00:00.000Z"
    }
  ]
}
```

`scheduled_version` имеет ту же форму, что `current_version`, и заполнено, если есть версия с `valid_from` в будущем. `current_version` равно `null`, пока первая версия плана ещё не начала действовать.

### 8. POST /v1/plans

Тело: `name` (1–64 символа, уникально) и поля версии без `version`, `status`, `created_at`, `created_by`. `valid_from` необязательное.

```json
{
  "name": "Standard",
  "price_per_call": "0.0000002",
  "price_per_ms": "0.000000001",
  "price_per_gb_second": "0.0000166",
  "price_per_vcpu_second": "0.000018",
  "rounding_ms": 1,
  "min_duration_ms": 1,
  "cold_start_policy": "as_duration",
  "cold_start_rate_per_second": null
}
```

Ответ 201:

```json
{
  "id": "0c9d7e11-6a2b-4c3d-8e4f-5a6b7c8d9e0f",
  "name": "Standard",
  "version": { "version": 1, "status": "active", "valid_from": "2026-10-28T13:40:00.000Z", "...": "остальные поля версии" }
}
```

Ошибки: 409 (имя занято, `field: "name"`), 422.

### 9. GET /v1/plans/{id}/versions

Все версии от новой к старой. Без пагинации.

```json
{ "items": [ { "version": 3, "status": "active", "...": "объект версии" } ] }
```

Ошибки: 404.

### 10. POST /v1/plans/{id}/versions

Тело: поля версии без `version`, `status`, `created_at`, `created_by`. Номер назначает бэкенд. Ответ 201 с объектом версии, `status` будет `scheduled`.

```json
{
  "valid_from": "2026-12-01T00:00:00.000Z",
  "price_per_call": "0.0000002",
  "price_per_ms": "0.000000001",
  "price_per_gb_second": "0.0000166",
  "price_per_vcpu_second": "0.000018",
  "rounding_ms": 100,
  "min_duration_ms": 100,
  "cold_start_policy": "free",
  "cold_start_rate_per_second": null
}
```

Ошибки: 404, 422. Если у плана уже есть запланированная версия, новая должна иметь `valid_from` позже неё.

### 12. POST /v1/plans/calculate

Считает той же функцией, что и биллинг. Ничего не сохраняет. `rates` содержит поля версии без `valid_from`.

Запрос:

```json
{
  "rates": {
    "price_per_call": "0.0000002",
    "price_per_ms": "0.000000001",
    "price_per_gb_second": "0.0000166",
    "price_per_vcpu_second": "0.000018",
    "rounding_ms": 1,
    "min_duration_ms": 1,
    "cold_start_policy": "as_duration",
    "cold_start_rate_per_second": null
  },
  "calls": 1000000,
  "duration_ms": 100,
  "memory_mb": 256,
  "vcpu": 0.25,
  "cold_calls": 0,
  "init_ms": 0
}
```

| Поле | Правило |
| --- | --- |
| `calls` | Целое 1…10^12 |
| `duration_ms`, `memory_mb`, `vcpu` | Как у события |
| `cold_calls` | Необязательное, по умолчанию 0, не больше `calls` |
| `init_ms` | Необязательное, по умолчанию 0 |

Ответ 200:

```json
{
  "cost_total": "1.1650",
  "cost_per_call": "0.0000011650",
  "cost_breakdown": {
    "calls": "0.2000",
    "duration": "0.1000",
    "memory": "0.4150",
    "cpu": "0.4500",
    "cold_start": "0.0000"
  }
}
```

`cost_per_call` это стоимость одного тёплого вызова, 10 знаков.

Ошибки: 422, поля с префиксом `rates.` для ставок.

## 10. Счёт (W5)

Счёт не хранится, а считается при запросе. Событие, пришедшее с опозданием (до 30 дней), попадает в месяц своего `start_ts`, поэтому счёт за закрытый месяц может измениться.

### 13. GET /v1/invoices/{period}

`period`: месяц в формате `2026-10` или слово `current` для текущего месяца. Месяц считается по UTC.

```json
{
  "id": "2026-10",
  "period": "2026-10",
  "status": "open",
  "currency": "RUB",
  "lines": [
    {
      "id": "0c9d7e11-v3-calls",
      "type": "calls",
      "plan": { "id": "0c9d7e11-6a2b-4c3d-8e4f-5a6b7c8d9e0f", "name": "Standard" },
      "plan_version": 3,
      "quantity": "1284500",
      "unit": "call",
      "rate": "0.0000002",
      "amount": "0.2569"
    },
    {
      "id": "0c9d7e11-v3-duration",
      "type": "duration",
      "plan": { "id": "0c9d7e11-6a2b-4c3d-8e4f-5a6b7c8d9e0f", "name": "Standard" },
      "plan_version": 3,
      "quantity": "96120400",
      "unit": "ms",
      "rate": "0.000000001",
      "amount": "0.0961"
    },
    {
      "id": "0c9d7e11-v3-memory",
      "type": "memory",
      "plan": { "id": "0c9d7e11-6a2b-4c3d-8e4f-5a6b7c8d9e0f", "name": "Standard" },
      "plan_version": 3,
      "quantity": "48060.200",
      "unit": "gb_second",
      "rate": "0.0000166",
      "amount": "0.7978"
    },
    {
      "id": "0c9d7e11-v3-cpu",
      "type": "cpu",
      "plan": { "id": "0c9d7e11-6a2b-4c3d-8e4f-5a6b7c8d9e0f", "name": "Standard" },
      "plan_version": 3,
      "quantity": "48060.200",
      "unit": "vcpu_second",
      "rate": "0.000018",
      "amount": "0.8651"
    },
    {
      "id": "0c9d7e11-v3-cold_start",
      "type": "cold_start",
      "plan": { "id": "0c9d7e11-6a2b-4c3d-8e4f-5a6b7c8d9e0f", "name": "Standard" },
      "plan_version": 3,
      "quantity": "41200",
      "unit": "cold_call",
      "rate": null,
      "amount": "0.2413"
    }
  ],
  "total": "2.2572",
  "updated_at": "2026-10-28T13:30:04.000Z"
}
```

| Поле | Описание |
| --- | --- |
| `status` | `open`, пока месяц не закончился, затем `closed` |
| `lines` | Пять строк на каждую версию тарифа, по которой в месяце были события. Порядок: план, версия, тип |
| `lines[].id` | Непрозрачная строка, стабильна между запросами |
| `lines[].rate` | У `cold_start` равно `null` при политиках `free` и `as_duration`. При `separate_rate` там ставка за секунду, а `unit` равно `init_second` и `quantity` содержит секунды инициализации |
| `total` | Сумма `amount` всех строк |

Месяц без событий: `lines` пустой, `total` равно `"0.0000"`.

Ошибки: 422 (неверный формат периода, месяц в будущем).

### 14. GET /v1/invoices/{period}/lines/{line_id}/audit

```json
{
  "line_id": "0c9d7e11-v3-memory",
  "type": "memory",
  "formula": "sum(max(min_duration_ms, round_up(duration_ms, rounding_ms)) / 1000 * memory_mb / 1024) * price_per_gb_second",
  "plan": { "id": "0c9d7e11-6a2b-4c3d-8e4f-5a6b7c8d9e0f", "name": "Standard", "version": 3 },
  "rate": "0.0000166",
  "params": { "rounding_ms": 1, "min_duration_ms": 1, "cold_start_policy": "as_duration" },
  "events_count": 1284500,
  "duplicates_dropped": 3112,
  "events_hash": "7d2e41c09f3b5a6688d0c1e2f3a4b5c6d7e8f90112233445566778899aabbcc",
  "intermediate": {
    "billable_ms_sum": 96120400,
    "gb_seconds": "48060.200"
  },
  "amount": "0.7978"
}
```

| Поле | Описание |
| --- | --- |
| `formula` | Текст формулы для показа, зависит от `type` |
| `params` | Параметры версии, которые участвуют в формуле |
| `events_count` | Число событий, вошедших в строку |
| `duplicates_dropped` | Число отброшенных дублей за тот же период по функциям этого плана |
| `events_hash` | SHA-256 по набору событий строки. Одинаковый набор событий даёт одинаковый хэш |
| `intermediate` | Промежуточные суммы. Состав зависит от `type`: у `calls` это `calls`, у `duration` это `billable_ms_sum`, у `memory` и `cpu` добавляются `gb_seconds` или `vcpu_seconds`, у `cold_start` это `cold_calls` и `init_billable_ms_sum` |

Ответ считается по сырым событиям и на большом месяце может занять несколько секунд. Фронту нужен индикатор загрузки.

Ошибки: 404 (нет строки), 422.

## 11. Журнал (W6)

### 15. GET /v1/events

Каждое пришедшее событие и его судьба. С пагинацией, от новых к старым по `received_at`.

| Параметр | Описание |
| --- | --- |
| `function_id` | Необязательный |
| `status` | Необязательный: `accepted`, `duplicate`, `rejected` |
| `from`, `to` | Необязательные, по `received_at` |
| `invocation_id` | Необязательный, точное совпадение |

```json
{
  "items": [
    {
      "received_at": "2026-10-28T13:30:02.310Z",
      "invocation_id": "c7d04b22",
      "function_id": "9a8b7c6d-5e4f-4a3b-8c2d-1e0f9a8b7c6d",
      "function_name": "send-email",
      "start_ts": null,
      "status": "rejected",
      "reason_code": "invalid_field",
      "reason": "duration_ms должен быть не меньше 0"
    },
    {
      "received_at": "2026-10-28T13:30:01.900Z",
      "invocation_id": "a91f3c05",
      "function_id": "5b0e1a52-3c1d-4f5e-9a70-1d2c3b4a5f60",
      "function_name": "resize-image",
      "start_ts": "2026-10-28T13:29:58.120Z",
      "status": "duplicate",
      "reason_code": "duplicate",
      "reason": "повтор invocation_id"
    }
  ],
  "next_cursor": null
}
```

| `reason_code` | `status` | Когда |
| --- | --- | --- |
| `null` | `accepted` | Событие учтено |
| `duplicate` | `duplicate` | Тот же `invocation_id` с теми же данными |
| `conflict` | `duplicate` | Тот же `invocation_id` с другими данными. Учтено первое событие |
| `invalid_field` | `rejected` | Поле не прошло проверку |
| `too_old` | `rejected` | `start_ts` старше 30 дней |
| `in_future` | `rejected` | `start_ts` позже «сейчас + 5 минут» |
| `no_plan_version` | `rejected` | На `start_ts` у плана не было действующей версии |

`invocation_id` и `start_ts` равны `null`, если их не удалось прочитать из события. Запросы с неверным ключом в журнал не попадают.

### 16. GET /v1/audit-log

С пагинацией, от новых к старым. Необязательные `from` и `to`.

```json
{
  "items": [
    {
      "ts": "2026-09-30T09:12:00.000Z",
      "actor": "ops-anna",
      "action": "plan_version_created",
      "plan": { "id": "0c9d7e11-6a2b-4c3d-8e4f-5a6b7c8d9e0f", "name": "Standard" },
      "from_version": 2,
      "to_version": 3
    }
  ],
  "next_cursor": null
}
```

В MVP один тип записи: `plan_version_created`. У первой версии плана `from_version` равно `null`. Позже могут появиться другие значения `action`, неизвестные фронт должен пропускать.

## 12. Совместимость

- Новые поля в ответах могут добавляться без смены версии API. Фронт не должен падать на неизвестном поле или неизвестном значении `action` и `reason_code`.
- Удаление и переименование полей, смена типа, смена пути: только по согласованию и с записью в этом файле.
- Запланировано, но не входит в MVP: free tier (вернёт часть `free_tier` в разбивку и строку в счёт), режим `sandbox`.

## 13. Расхождения с ARCHITECTURE.md

Контракт меняет несколько решений из документа по архитектуре. Его нужно обновить.

| Было в архитектуре | Стало по контракту |
| --- | --- |
| Проекты с API-ключами, админ-токен | Один клиент. Ключ и тарифный план у функции. Таблицы `projects` нет |
| Поля `event_id`, `started_at`, `cold_start_ms` | `invocation_id`, `start_ts`, `init_ms`. Ключ дедупликации `(function_id, invocation_id)` |
| Коэффициент cold start α | `cold_start_policy` с тремя вариантами. Cold start хранится отдельной частью стоимости |
| Дедупликация в очереди и в БД | Только в БД. Очередь дубли не отбрасывает, иначе журнал их не увидит |
| Таблица `rejected_events` | Журнал приёма: дубли и отклонённые события с кодом причины |
| Агрегат `usage_hourly` | Добавляются суммы `duration_ms`, `init_ms`, ГБ·с, vCPU·с и стоимость cold start |
| Новая версия тарифа не раньше чем через 5 минут | Через 60 секунд, кэш тарифов обновляется раз в 10 секунд |
| Счёт по функциям и версиям, округление до копеек | Строки по версии и типу, 4 знака |
