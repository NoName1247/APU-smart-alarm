# Протокол взаимодействия телефона и сервера (ChronoSentinel Edge API)

Документ описывает точный HTTP/JSON/крипто-контракт между мобильным клиентом (Nothing Phone (1) / Wear OS bridge) и сервером ChronoSentinel.

> **Важно:** Swagger/OpenAPI отключены в продакшене (`docs_url=None`, `redoc_url=None`, `openapi_url=None`), поэтому этот документ — основной источник контракта API.

---

## 1. Архитектура связи (общая схема)

1. **Регулярный опрос (Duty-Cycle Windows):**
   - Сервер пересчитывает расписание и манифест в **`04:58`**, **`12:58`** и **`20:58` MYT (`Asia/Kuala_Lumpur`, UTC+8)**.
   - Телефон должен опрашивать сервер сразу после окон пересчёта: в **`05:00`**, **`13:00`**, **`21:00` MYT** (через `AlarmManager` / `WorkManager` с `If-None-Match` для экономии трафика и батареи).
2. **Экстренное обновление (Push Server -> Phone):**
   - При изменении будильника вручную в Telegram (или критическом сдвиге) сервер отправляет High-Priority Data Push через Firebase Cloud Messaging (FCM v1) на топик **`chronosentinel_phone_wake`**.
   - Телефон просыпается по FCM и внепланово запрашивает `GET /api/v1/sync/manifest?target_date=...`.
3. **Связь с часами (TicWatch Pro 5):**
   - Часы **не ходят напрямую на сервер** — телефон скачивает подписанный манифест, проверяет `hmac_sha256`, настраивает локальные будильники, пересылает план на часы по Bluetooth / Wear Data Layer и затем отправляет `/api/v1/sync/ack` и утреннюю телеметрию `/api/v1/sync/telemetry`.

---

## 2. Базовый URL и проверка доступности

- **Базовый URL сервера (Production):**
  - `https://referencekk.online` (порт 443, SSL/TLS Let's Encrypt)
- **Healthcheck (без авторизации):**
  - `GET /healthz` -> `200 OK` `{"status": "healthy"}`
- **Защищённые эндпоинты (требуют подпись HMAC-SHA256):**
  - `GET  /api/v1/sync/manifest`
  - `POST /api/v1/sync/ack`
  - `POST /api/v1/sync/telemetry`
  - `POST /api/v1/auth/vault-update`

---

## 3. Авторизация и защита от Replay-атак

Все запросы к `/api/v1/sync/*` и `/api/v1/auth/*` проверяются middleware [`verify_edge_device_signature`](app/api/middleware.py) и [`verify_device_request_headers`](app/core/security.py).

### 3.1. Cloudflare Zero-Trust (ОТКЛЮЧЕН / НЕ ТРЕБУЕТСЯ)

> **Изменение:** Cloudflare Tunnel и Cloudflare Zero-Trust полностью отключены. Сервер доступен напрямую по домену `https://referencekk.online`.
>
> Заголовки `CF-Access-Client-Id` и `CF-Access-Client-Secret` **больше не требуются** и не должны передаваться клиентом.

### 3.2. Подпись запроса HMAC-SHA256 (обязательна всегда)

Каждый запрос обязан содержать три заголовка:

| Заголовок | Формат и требования |
|---|---|
| `X-CS-Timestamp` | Unix-время в секундах (целое или дробное число строкой, напр. `"1794412000"` или `"1794412000.123"`). Максимальное расхождение с часами сервера — **`±60` секунд**. |
| `X-CS-Nonce` | Случайная уникальная строка на каждый запрос длиной **от 8 символов** (напр. `UUID.randomUUID().toString()`). Повтор того же nonce в течение 120 секунд блокируется как Replay-атака (`401 Unauthorized`). |
| `X-CS-Signature` | Hex-строка `HMAC-SHA256` (64 hex-символа, регистр не важен) от канонической строки, подписанной ключом `CS_HMAC_SHARED_SECRET`. |

**Точная формула канонической строки подписи:**

```text
{HTTP_METHOD}:{URI_PATH}:{X-CS-Timestamp}:{X-CS-Nonce}:{SHA256_HEX(RAW_BODY_BYTES)}
```

**Критические нюансы (частые ошибки):**
1. `{HTTP_METHOD}` всегда в верхнем регистре (`GET`, `POST`).
2. `{URI_PATH}` — **ТОЛЬКО путь без query-параметров**. Для `GET /api/v1/sync/manifest?target_date=2026-11-12` в строку подписи идёт `/api/v1/sync/manifest` (без `?target_date=...`).
3. Для `GET`-запросов тело пустое (`b""`), поэтому `{SHA256_HEX(b"")}` всегда равно:
   `e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855`.
4. Для `POST`-запросов SHA-256 считается **ровно по тем UTF-8 байтам**, которые отправляются в HTTP-теле (не переформатируйте JSON после подсчёта хэша).

#### Ошибки авторизации

При любой ошибке проверки сервер возвращает `401 Unauthorized`:
```json
{"detail": "HMAC-SHA256 signature mismatch"}
```
Возможные причины `401`: неверный секрет, рассинхронизация часов > 60 с, длина `Nonce < 8`, повторный `Nonce`, query-string случайно попал в `URI_PATH`, несовпадение байтов тела.

---

## 4. Эндпоинты REST API

### 4.1. Получение манифеста будильника — `GET /api/v1/sync/manifest`

Запрашивает расчёт будильника на выбранную (или ближайшую актуальную) дату.

- **Query-параметры:**
  - `target_date` *(опционально)* — дата в формате `YYYY-MM-DD` (например `2026-11-12`).
  - Если `target_date` не передан: до `08:30 MYT` сервер отдаёт **сегодняшний** день, с `08:30 MYT` и позже — **завтрашний**.
  - *Примечание:* если манифеста на запрошенную дату ещё нет в БД, сервер автоматически рассчитывает и сохраняет его на лету.
- **Опциональный заголовок кэширования:**
  - `If-None-Match: W/"2026-11-12-23a07b2c312e729b"` (значение `ETag` из предыдущего ответа).

- **Заголовки ответа (приходят и при `200`, и при `304`):**
  - `ETag`: слабый тег версии, напр. `W/"2026-11-12-23a07b2c312e729b"`.
  - `X-CS-Manifest-Version`: строка с номером версии, напр. `"1"`, `"2"`.
  - `X-CS-PATA-Refresh`: `"true"` или `"false"`.
    - Если `"true"`, у сервера нет валидного токена `ms_entra` (или он истекает меньше чем через 60 минут) — телефон должен обновить токен и отправить его на `POST /api/v1/auth/vault-update`.

- **Ответы:**
  - **`304 Not Modified`**: изменений нет, тело ответа пустое (`0` байт). Перенастраивать будильник не нужно.
  - **`200 OK`**: JSON-объект `AlarmScheduleManifest`:

```json
{
  "manifest_id": "c44b6a09-9494-5913-84ba-85c68bd40731",
  "version": 2,
  "target_date": "2026-11-13",
  "timezone": "Asia/Kuala_Lumpur",
  "status": "ACTIVE_ALARM",
  "event_context": {
    "source": "APSPACE_TIMETABLE",
    "title": "BM012-4-0-EAP-T-39 English For Academic Purposes",
    "location_name": "APU Campus (B-06-02)",
    "destination_coords": {
      "lat": 3.0554,
      "lon": 101.7005
    },
    "event_start_iso": "2026-11-13T08:30:00+08:00"
  },
  "transit_plan": {
    "mode": "QUANTIZED_SHUTTLE",
    "selected_shuttle_departure_iso": "2026-11-13T07:45:00+08:00",
    "next_fallback_shuttle_iso": "2026-11-13T08:00:00+08:00",
    "transit_duration_sec": 1500,
    "traffic_buffer_sec": 300,
    "walk_to_stop_sec": 120,
    "morning_routine_sec": 1380
  },
  "escalation_timeline": {
    "t0_watchdog_ble_ping_iso": "2026-11-13T06:55:00+08:00",
    "t1_watch_haptic_soft_start_iso": "2026-11-13T07:00:00+08:00",
    "t2_watch_haptic_hard_max_iso": "2026-11-13T07:20:00+08:00",
    "t3_phone_root_siren_override_iso": "2026-11-13T07:25:00+08:00",
    "t4_leave_home_deadline_iso": "2026-11-13T07:43:00+08:00",
    "t5_point_of_no_return_iso": "2026-11-13T07:46:00+08:00"
  },
  "haptic_profile": {
    "rem_window_sec": 1200,
    "ramp_duration_sec": 1200,
    "initial_amplitude": 15,
    "final_amplitude": 255
  },
  "pow_requirements": {
    "post_ack_monitoring_window_sec": 300,
    "min_steps_required": 15,
    "enable_simple_math_prompt": true
  },
  "hmac_sha256": "a94f..."
}
```

#### Справочник всех переменных манифеста и логика пробуждения

**1. Корневые поля:**

| Переменная | Тип | Что означает и как использовать на телефоне |
|---|---|---|
| `manifest_id` | `string` (UUIDv5) | Детерминированный ID конкретной версии плана (меняется при любом изменении времени/содержимого). |
| `version` | `int` | Версия манифеста на `target_date` (`1, 2, ...`). Сохраняйте локально и сравнивайте с новой при синхронизации. |
| `target_date` | `string` | Дата будильника (`YYYY-MM-DD`). Один манифест = ровно один утренний цикл пробуждения на эту дату. |
| `timezone` | `string` | Часовой пояс (`Asia/Kuala_Lumpur`, `UTC+8`). Все ISO-даты в манифесте уже с `+08:00`. |
| `status` | `string` | `"ACTIVE_ALARM"` — взвести все будильники по `escalation_timeline`. `"NO_CLASSES_OFF"` — выходной / все пары отменены: **отменить все локальные будильники на `target_date`** и игнорировать фиктивное время `09:00` в `escalation_timeline`. |
| `hmac_sha256` | `string` | Подпись всего JSON (без самого поля `hmac_sha256`). Обязательно проверять до применения плана (§4.2). |

**2. `event_context` (к чему именно будим):**

| Переменная | Что означает |
|---|---|
| `source` | Источник: `"APSPACE_TIMETABLE"`, `"MS_TEAMS_OVERRIDE"`, `"CUSTOM_TRIP_TG"`, `"MANUAL_TG_IMPERATIVE"`, `"NO_EVENTS_TODAY"`. |
| `title` | Название события для UI/уведомлений. Если в день **2 и более активных пар**, сервер сам формирует перечень всех пар, напр.: `"2 пары: 08:30–10:30 BM023... (B-07-04) · 15:30–17:30 AQ005... (S-08-05)"`. |
| `location_name` | Место **первой** активной пары дня (или кастомной поездки), куда нужно прибыть утром. |
| `destination_coords` | `{ "lat": Double, "lon": Double }` — координаты цели (учитывать в геофенсе/проверке выезда). |
| `event_start_iso` | Время начала **первой** пары/события. От него сервер уже рассчитал `transit_plan` и `escalation_timeline`. |

**3. `transit_plan` (информация о дороге и сборах — уже учтена в `t0..t5`):**

| Переменная | Что означает |
|---|---|
| `mode` | `"QUANTIZED_SHUTTLE"` (привязка к шаттлу), `"DYNAMIC_ROUTING"` (по трафику без шаттла), `"ONLINE_NO_COMMUTE"` (онлайн, ехать не нужно), `"DIRECT_MANUAL"` (ручной будильник из ТГ). |
| `selected_shuttle_departure_iso` | Время основного шаттла (`null`, если режим не шаттл). |
| `next_fallback_shuttle_iso` | Следующий резервный шаттл (`null`, если нет) — показывать на экране / TTS при опоздании к `t5`. |
| `transit_duration_sec` | Расчетное время в пути до цели (сек). |
| `traffic_buffer_sec` | Буфер на пробки (сек). |
| `walk_to_stop_sec` | Суммарный запас «дойти до остановки + запас на остановке» (сек, напр. `120` = 2 мин -> выход в `07:43` к автобусу `07:45`). |
| `morning_routine_sec` | Запас от пика часов `t2` до выхода `t4` (сек, напр. `1380` = 23 мин: время полежать/окончательно встать после `t2`/`t3` + сборы). |

> Телефону **не нужно** вычитать эти секунды повторно — они уже применены сервером при расчете `escalation_timeline`.

**4. `escalation_timeline` — 6 временных меток пробуждения (точная машина состояний):**

| Переменная | Фаза | Точное действие Phone + Watch |
|---|---|---|
| `t0_watchdog_ble_ping_iso` | **Фаза 0 (Watchdog)** | В это время (`06:55`) телефон просыпается по `AlarmManager.setAlarmClock` и шлет BLE-пинг `/watchdog/ping` на TicWatch Pro 5. **Правило Failover:** если ответа нет за 3 с, заряд часов `< 15%` или часы сняты с руки (`is_on_wrist == false`), телефон выставляет `PRIMARY_EXECUTOR = PHONE` (в `t1`/`t2` начнет вибрировать сам телефон, а в `t2`/`t3` гарантированно включится звук). |
| `t1_watch_haptic_soft_start_iso` | **Фаза 1 (Плавная вибрация)** | Ровно в `t1` (`07:00`) часы начинают плавный разгон вибромотора (`VibrationEffect.createWaveform`) длительностью `ramp_duration_sec` (`1200` с = 20 мин) от `initial_amplitude` (`15`, ~6%) до `final_amplitude` (`255`, 100%). |
| `t2_watch_haptic_hard_max_iso` | **Фаза 2 (Пик вибрации + старт окна PoW)** | К `t2` (`07:20`) вибрация достигает `final_amplitude` (`255` = 100%). На часах открывается экран будильника с кнопкой **«Встаю»** (если `enable_simple_math_prompt == true`, можно требовать 1 простой пример). После нажатия звук/вибрация ставятся на паузу и запускается проверка шагов (`min_steps_required`) до `t3` (`post_ack_monitoring_window_sec`). **Если пользователь нажал «Встаю» и набрал `>= min_steps_required` шагов до `t3`** -> состояние `VERIFIED_AWAKE`, сирена на телефоне `t3` отменяется! |
| `t3_phone_root_siren_override_iso` | **Фаза 3 (Главный будильник телефона)** | Если к `t3` (`07:25`) статус еще **не** `VERIFIED_AWAKE` (часы не ответили, или пользователь спит/лежит и не прошел `min_steps_required` шагов после `t2`), телефон принудительно будит владельца: через Root/`libsu` снимает DND (`set_dnd off`), ставит громкость `STREAM_ALARM = max`, включает экран, при подключенной зарядке включает Nothing Glyph и запускает громкую сирену/будильник (отключается только после реального подъема / `min_steps_required` шагов или NFC/математики). |
| `t4_leave_home_deadline_iso` | **Фаза 4 (Выход из дома)** | Дедлайн выхода из дома (`07:43`). На UI (и при желании через TTS) показывать обратный отсчет «Выход через N мин к автобусу `07:45`». |
| `t5_point_of_no_return_iso` | **Фаза 5 (Точка невозврата)** | Крайний момент (`07:46`). Если `VERIFIED_AWAKE == false` или координаты все еще домашние: телефон пересчитывает/озвучивает резерв (`next_fallback_shuttle_iso` или такси Grab к `event_start_iso`). |

**5. `haptic_profile` (параметры вибромотора часов):**

| Переменная | Значение / формула использования |
|---|---|
| `rem_window_sec` | Максимальная ширина окна смарт-пробуждения до пика (сек, напр. `1200`). Если часы не анализируют фазу сна, вибромотор запускается ровно в `t1_watch_haptic_soft_start_iso`. |
| `ramp_duration_sec` | Длительность плавного разгона вибрации (сек, напр. `1200` = `t2 - t1`). |
| `initial_amplitude` | Начальная амплитуда `VibrationEffect` (`15` из `255`, ~6% — минимум для запуска мотора, т.к. `0` в Android останавливает вибрацию). |
| `final_amplitude` | Максимальная амплитуда к `t2` (`255` = 100%). |

Формула амплитуды на шаге времени $t \in [t_1, t_2]$:
$$\text{amp}(t) = \text{round}\!\left(\text{initial\_amplitude} + (\text{final\_amplitude} - \text{initial\_amplitude}) \cdot \frac{t - t_1}{\text{ramp\_duration\_sec}}\right)$$

**6. `pow_requirements` (Proof-of-Wakefulness — защита от «выключил и лег спать»):**

| Переменная | Что означает |
|---|---|
| `post_ack_monitoring_window_sec` | Длительность окна контроля движения (`300` с = 5 мин, ровно от `t2` до `t3`). |
| `min_steps_required` | Сколько шагов (`TYPE_STEP_DETECTOR`, напр. `15`) нужно зафиксировать для перехода в `VERIFIED_AWAKE` и отмены/отключения сирены `t3`. |
| `enable_simple_math_prompt` | `true` — при ручном выключении будильника показывать простую математическую задачу, чтобы нельзя было выключить в полусне. |

---

### 4.2. Проверка `hmac_sha256` внутри манифеста (на телефоне)

Перед тем как доверять полученному `AlarmScheduleManifest`, телефон обязан проверить поле `"hmac_sha256"`:

1. Удалить ключ `"hmac_sha256"` из JSON-объекта.
2. Сериализовать весь оставшийся JSON рекурсивно в канонический вид (соответствует Python `json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)`):
   - все ключи во всех вложенных объектах отсортированы лексикографически;
   - пробелы после `:` и `,` отсутствуют;
   - не-ASCII символы (кириллица) **не экранируются** в `\uXXXX`, а идут чистым UTF-8;
   - порядок элементов в массивах сохраняется (в манифесте массивов нет).
3. Вычислить `HMAC-SHA256(CS_HMAC_SHARED_SECRET, canonical_utf8_bytes)` и сравнить с `hmac_sha256` за константное время (`MessageDigest.isEqual`).

> **Важно для Android:** библиотеки вроде `Gson` или `kotlinx.serialization` могут форматировать `Double` с лишними `.0` или по-другому экранировать символы. Надёжнее всего перед проверкой подписи работать с распарсенным JSON AST (например, `kotlinx.serialization.json.JsonElement` / `org.json.JSONObject`), рекурсивно сортируя ключи и сохраняя исходное представление чисел/строк из ответа сервера (или не преобразуя `lat`/`lon` через DTO до проверки подписи).

---

### 4.3. Подтверждение установки будильника — `POST /api/v1/sync/ack`

Вызывается после того, как телефон (и опционально часы) поставили будильники на `target_date`.

- **Тело запроса (`Content-Type: application/json`):**
```json
{
  "target_date": "2026-11-12",
  "manifest_version": 1,
  "node_state": "WATCH_AND_PHONE_ACK"
}
```

- **Допустимые значения `node_state` (строгое ограничение БД):**
  - `"PHONE_ACK"` — будильник выставлен только на телефоне (часы не на связи)
  - `"WATCH_AND_PHONE_ACK"` — будильник выставлен и на часах, и на телефоне
  *(Любое другое значение вызовет ошибку БД.)*

- **Ответ (`200 OK`):**
```json
{
  "status": "OK",
  "synced_date": "2026-11-12",
  "state": "WATCH_AND_PHONE_ACK"
}
```

---

### 4.4. Отправка утренней телеметрии — `POST /api/v1/sync/telemetry`

Отправляется после завершения сценария пробуждения (подтверждены шаги PoW или отработала/отключена сирена). Сервер сохраняет лог в БД и отправляет отчёт в служебный топик `#hardware` в Telegram.

- **Тело запроса (`Content-Type: application/json`):**
```json
{
  "target_date": "2026-11-12",
  "manifest_version": 1,
  "ble_watchdog_rtt_ms": 42,
  "watch_battery_pct": 68,
  "watch_on_wrist": true,
  "primary_node_used": "WATCH",
  "ack_tapped_at_epoch": 1794439025,
  "verified_awake_epoch": 1794439180,
  "pow_steps_counted": 21,
  "pow_peak_hr_bpm": 96,
  "siren_phase3_triggered": false,
  "glyph_used": false
}
```

- **Ограничения полей:**
  - `target_date` *(string, обязательно)* — дата в формате `YYYY-MM-DD`.
  - `manifest_version` *(int, обязательно)* — версия сработавшего манифеста.
  - `primary_node_used` *(string, default `"WATCH"`)* — **строго** `"WATCH"` или `"PHONE_FAILOVER"`.
  - `ack_tapped_at_epoch`, `verified_awake_epoch` *(int | null)* — Unix epoch в секундах (могут быть `null`).
  - Остальные числовые/булевы поля имеют дефолты (`0`, `100`, `true`/`false`).

- **Ответ (`200 OK`):**
```json
{"status": "RECORDED"}
```

---

### 4.5. Загрузка PATA-токенов — `POST /api/v1/auth/vault-update`

Вызывается телефоном, если при синхронизации получен заголовок `X-CS-PATA-Refresh: true` (или превентивно после логина пользователя в Microsoft / обновления токена на резидентском IP в Малайзии).

- **Тело запроса (`Content-Type: application/json`):**
```json
{
  "tokens": [
    {
      "provider_id": "ms_entra",
      "access_token": "eyJ0eXAiOiJKV1QiLCJhbGciOiJSUzI1NiJ9...",
      "refresh_token": "0.ARoA...",
      "access_expires_at": 1794415600,
      "refresh_expires_at": 1802188000
    }
  ]
}
```

- **Ограничения полей:**
  - `tokens` *(array)* — список из 1–2 объектов:
    - `provider_id`: строго `"ms_entra"` или `"apu_cas"` (для проверки флага `X-CS-PATA-Refresh` на сервере сейчас проверяется именно `"ms_entra"`).
    - `access_token`: строка минимум **10 символов**.
    - `refresh_token`: строка (по умолчанию `""`; если передана пустая строка при обновлении, сервер сохраняет прежний зашифрованный `refresh_token` в БД).
    - `access_expires_at`, `refresh_expires_at`: Unix epoch в секундах (`int`).

- **Ответ (`200 OK`):**
```json
{"status": "VAULT_UPDATED", "providers_updated": 1}
```

#### Важные правила обновления токенов Microsoft Entra ID (Teams JWT):

1. **Режим обновления «по необходимости» (On-Demand):**
   - Телефон **НЕ должен** слать токены каждые несколько часов или в выходные.
   - Заголовок ответа `X-CS-PATA-Refresh: true` от `GET /api/v1/sync/manifest` возвращается сервером **только перед учебными днями** (вечером накануне в 21:00 MYT и утром в 05:00 MYT), когда реально предстоят утренние пары и требуется проверить анонсы лекторов в Teams.
   - В выходные (суббота, воскресенье) и дни без ранних пар `X-CS-PATA-Refresh` всегда равен `false`.

2. **Проблема токенов Single Page App (SPA) и её решение:**
   - Если токен был скопирован из браузерной версии Teams (`teams.microsoft.com`), Microsoft принудительно ограничивает время жизни такого Refresh Token **ровно 24 часами** (`AADSTS700084: The refresh token was issued to a single page app, limited lifetime of 1.00:00:00`). Через 24 часа такой refresh-токен сгорает, а access-токен живет всего **60–90 минут**.
   - **Как настроить долгосрочную тихую фоновую авторизацию на телефоне:**
     - **Вариант А (Фоновый headless WebView с Cookie):** После одного входа в аккаунт APU в приложении сессионные cookies Microsoft (`ESTSAUTH`, `ESTSAUTHPERSISTENT`) сохраняются в Android `CookieManager` на **до 180 дней**. Фоновая задача `WorkManager` раз в день накануне учебного дня тихо открывает URL авторизации, подхватывает cookie, получает свежий `access_token` и отправляет его на `POST /api/v1/auth/vault-update` без участия пользователя.
     - **Вариант Б (Нативный Mobile Client ID):** Использовать Client ID официального мобильного приложения Teams (`1fec8e78-bce4-4aaf-ab1b-5451cc387264`). Для нативных мобильных приложений Microsoft выдает полноценный Refresh Token со сроком жизни **90 дней** с rolling-продлением при каждом использовании.

---

## 5. FCM High-Priority Data Push (Сервер -> Телефон)

Чтобы получать мгновенные пробуждения до планового окна (`05:00` / `13:00` / `21:00 MYT`):

1. В Android-приложении при старте подпишитесь на FCM-топик:
   ```kotlin
   Firebase.messaging.subscribeToTopic("chronosentinel_phone_wake")
   ```
2. При получении data-сообщения в `FirebaseMessagingService.onMessageReceived(remoteMessage)`:
   ```json
   {
     "action": "IMMEDIATE_MANIFEST_SYNC",
     "target_date": "2026-11-12",
     "manifest_version": "2",
     "pushed_at_epoch": "1794410000"
   }
   ```
   Если `remoteMessage.data["action"] == "IMMEDIATE_MANIFEST_SYNC"`, немедленно запустите запрос `GET /api/v1/sync/manifest?target_date={target_date}` (без ожидания следующего окна) и отправьте `POST /api/v1/sync/ack`.
3. На стороне сервера для работы FCM должны быть заполнены `CS_FCM_PROJECT_ID` и файл сервисного аккаунта по пути `CS_FCM_SERVICE_ACCOUNT_JSON_PATH`. Если FCM не настроен, сервер не падает — телефон просто получит обновление в ближайшем окне синхронизации.

---

## 6. Эталонный код клиента (Kotlin / Android)

Пример подписания HTTP-запросов (OkHttp / HttpURLConnection):

```kotlin
import java.nio.charset.StandardCharsets
import java.security.MessageDigest
import java.util.UUID
import javax.crypto.Mac
import javax.crypto.spec.SecretKeySpec

data class SignedRequestHeaders(
    val timestamp: String,
    val nonce: String,
    val signature: String,
)

object ChronoAuthSigner {
    private fun sha256Hex(bytes: ByteArray): String {
        val digest = MessageDigest.getInstance("SHA-256").digest(bytes)
        return digest.joinToString("") { "%02x".format(it) }
    }

    private fun hmacSha256Hex(secret: String, data: ByteArray): String {
        val mac = Mac.getInstance("HmacSHA256")
        mac.init(SecretKeySpec(secret.toByteArray(StandardCharsets.UTF_8), "HmacSHA256"))
        return mac.doFinal(data).joinToString("") { "%02x".format(it) }
    }

    fun signHttpRequest(
        method: String,          // "GET" or "POST"
        uriPathOnly: String,     // e.g. "/api/v1/sync/manifest" (NO query string!)
        rawBodyBytes: ByteArray, // ByteArray(0) for GET
        sharedSecret: String,
    ): SignedRequestHeaders {
        val ts = (System.currentTimeMillis() / 1000L).toString()
        val nonce = UUID.randomUUID().toString()
        val bodyHash = sha256Hex(rawBodyBytes)
        val canonical = "${method.uppercase()}:$uriPathOnly:$ts:$nonce:$bodyHash"
        val sig = hmacSha256Hex(sharedSecret, canonical.toByteArray(StandardCharsets.UTF_8))
        return SignedRequestHeaders(timestamp = ts, nonce = nonce, signature = sig)
    }
}
```

### Типовой жизненный цикл сессии синхронизации на телефоне

1. **Запрос манифеста:** `GET /api/v1/sync/manifest` с заголовком `If-None-Match` (если есть сохранённый ETag).
2. **Проверка PATA:** прочитать заголовок ответа `X-CS-PATA-Refresh`. Если `"true"` -> обновить токен `ms_entra` и отправить `POST /api/v1/auth/vault-update`.
3. **Обработка ответа:**
   - При `304 Not Modified` -> завершить работу (экономия батареи).
   - При `200 OK`:
     1. Проверить `hmac_sha256` внутри JSON.
     2. Сохранить новый `ETag` и `version`.
     3. Если `status == "NO_CLASSES_OFF"` -> отменить все локальные будильники и отправить команду отбоя на часы.
     4. Если `status == "ACTIVE_ALARM"` -> взвести фазы `t0..t5` на телефоне и часах.
     5. Вызвать `POST /api/v1/sync/ack` (`"WATCH_AND_PHONE_ACK"` или `"PHONE_ACK"`).
4. **После утреннего подъёма:** отправить статистику на `POST /api/v1/sync/telemetry`.

