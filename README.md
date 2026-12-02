# ChronoSentinel (APU Smart Alarm)

**ChronoSentinel** — контекстно-зависимый сервер умного будильника для студента APU (Asia Pacific University, Куала-Лумпур). Вместо фиксированных будильников система сама вычисляет оптимальное время подъёма от времени начала первой очной/онлайн пары или поездки в городе — с учётом расписания шаттлов, пробок и утренних сборов.

---

## Идея проекта

Обычный будильник не знает, что пару перенесли в MS Teams, отменили ночью или что автобус-шаттл ходит по расписанию (например, `07:45`, `08:00`). ChronoSentinel объединяет несколько контуров в один сервис:

1. **Backward-Chaining Temporal Solver** ([`temporal_math.py`](server/app/solver/temporal_math.py))
   - Берёт базовое расписание из **APSpace**, накладывает подтверждённые переносы/отмены из **MS Teams** и ручные команды из **Telegram** (с чёткой иерархией приоритетов: прямой будильник `100` > поездка `80` > объявление лектора `50` > расписание `10`).
   - Выбирает самый поздний подходящий рейс шаттла (или считает маршрут через **HERE Routing API v8** / fallback Google Maps RPC + SQLite-кэш) и строит 5 фаз утреннего подъёма:
     - `t0`: BLE Watchdog пинг часов за 5 мин до подъёма
     - `t1`: плавная вибрационная рампа на часах (TicWatch Pro 5)
     - `t2`: целевой подъём (`WakeHard`)
     - `t3`: аварийная сирена на смартфоне (Nothing Phone 1), если нет подтверждения подъёма (PoW шаги/пульс)
     - `t4` / `t5`: дедлайн выхода из дома и точка невозврата

2. **Протокольный скрапинг без браузера (Zero-OOM)**
   - Вместо тяжёлого Chromium используется [`ImpersonatedTLSClient`](server/app/scrapers/tls_client.py) (`curl_cffi` с профилем `chrome124`), чтобы опрашивать JSON-эндпоинты APSpace и MS Teams Chat Service API на бюджетном VPS.
   - Двухэтапная фильтрация Teams: локальный Tier-0 regex + LLM-анализ с защитными рельсами ([`guardrails.py`](server/app/ai/guardrails.py)) от шуток одногруппников.

3. **Telegram-ассистент на естественном языке** ([`router.py`](server/app/bot/router.py))
   - Понимает многосоставные команды за один запрос (`убери будильник на завтра и поставь на сейчас через 3 часа`, `поставь 2 будильника на завтра и послезавтра оба на 2 дня в вуз`), отличает прямую установку (`на 7`) от времени прибытия (`к 7`), умеет точечно удалять только ручные будильники (`DELETE_MANUAL_ALARM`), не трогая пары.
   - Помнит последние 5 минут диалога в SQLite (`tg_dialogue_history`), переживая перезапуски.
   - Поддерживает каскад LLM (`Gemini` Structured Outputs → резерв `DeepSeek-V3`) и локальный гибридный поиск локаций Малайзии (`FTS5 BM25 + триграммный косинус + RRF`).

4. **Edge Sync API + PATA + FCM Push** ([`PHONE_API.md`](server/PHONE_API.md))
   - Смартфон синхронизирует подписанный `HMAC-SHA256` манифест по расписанию (или сразу после пуша FCM) с поддержкой `ETag` (`304 Not Modified`), защитой от Replay-атак (`Timestamp` + `Nonce`) и передаёт свежие OAuth-токены (`PATA`) в сейф [`CryptoTokenVault`](server/app/core/crypto_vault.py) (`AES-256-GCM`).

---

## Структура репозитория

```text
.
├── concept.md                   # Полная инженерная спецификация архитектуры и математики солвера
├── infra/
│   ├── chronosentinel.service   # Пример systemd-юнита
│   ├── cloudflared-config.yml   # Пример конфигурации Cloudflare Tunnel
│   └── zram-generator.conf      # Настройка zram для VPS с малым объёмом RAM
└── server/
    ├── PHONE_API.md             # Контракт HTTP/HMAC API для мобильного клиента
    ├── pyproject.toml           # Зависимости (uv / pip) и настройки ruff/pytest/mypy
    ├── .env.example             # Шаблон переменных окружения
    ├── app/
    │   ├── main.py              # Точка входа FastAPI, lifespan, webhook Telegram
    │   ├── config.py            # Настройки CS_* (pydantic-settings)
    │   ├── ai/                  # Промпты, Pydantic-схемы, Gemini+DeepSeek роутер, guardrails
    │   ├── api/                 # /api/v1/sync/*, /api/v1/auth/vault-update, HMAC middleware
    │   ├── bot/                 # Telegram команды (/status, /alarms, /timetable, /sync, /teams) и N-action батчер
    │   ├── core/                # CryptoTokenVault (AES-256-GCM), HMAC и защита от replay-атак
    │   ├── db/                  # SQLite WAL (SWMR пул), schema.sql, репозитории, FTS5+RRF RAG
    │   ├── scrapers/            # APSpace, MS Teams CSA, Tier-0 фильтр, curl_cffi TLS клиент
    │   ├── solver/              # TemporalSolver, ManifestBuilder, HERE/GMaps routing с singleflight
    │   └── workers/             # Cron-планировщик (12:58, 20:58, 04:58 MYT), Outbox Relay, FCM HTTP v1
    └── tests/                   # Автотесты (test_temporal_solver.py, test_telegram_batch.py)
```

---

## Быстрый старт (локально)

Требования: **Python >= 3.12** и [`uv`](https://docs.astral.sh/uv/) (или стандартный `pip`).

### 1. Установка зависимостей

```bash
cd server
uv venv .venv
uv pip install --python .venv/bin/python -e ".[dev]"
```

*(Через `pip`: `python3 -m venv .venv && .venv/bin/pip install -e ".[dev]"`)*

### 2. Настройка окружения

```bash
cp .env.example .env
```

Обязательно заполните в `server/.env`:
- `CS_HMAC_SHARED_SECRET` — общий секрет для подписи манифестов и API-запросов телефона (минимум 32 символа)
- `CS_VAULT_FALLBACK_HEX_KEY` — 64 hex-символа (32 байта) мастер-ключа `AES-256-GCM` для локального запуска без `systemd`-кредов
- `CS_APU_INTAKE_CODE` / `CS_APU_GROUP_ID` — код группы студента APU
- `CS_GEMINI_API_KEY` (и опционально `CS_DEEPSEEK_API_KEY`, `CS_HERE_ROUTING_API_KEY`)
- `CS_TG_BOT_TOKEN`, `CS_TG_WEBHOOK_SECRET`, `CS_TG_ALLOWED_USER_ID` — токен, секрет вебхука и ваш Telegram ID

### 3. Запуск сервера

```bash
cd server
.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000 --loop uvloop --workers 1
```

Проверка работоспособности:

```bash
curl http://127.0.0.1:8000/healthz
# {"status":"healthy"}
```

> Важно: используйте `--workers 1`, так как планировщик (`DutyCycleOrchestrator`), `TransactionalOutboxRelay` и SWMR-соединение SQLite рассчитаны на один процесс.

### 4. Подключение Telegram Webhook (для продакшена за HTTPS)

Бот принимает обновления по `POST /webhook/telegram` с проверкой заголовка `X-Telegram-Bot-Api-Secret-Token`. После публикации сервиса по HTTPS (через Nginx или Cloudflare Tunnel) зарегистрируйте webhook:

```bash
curl -X POST "https://api.telegram.org/bot<CS_TG_BOT_TOKEN>/setWebhook" \
  -H "Content-Type: application/json" \
  -d '{
    "url": "https://<ВАШ_ДОМЕН>/webhook/telegram",
    "secret_token": "<CS_TG_WEBHOOK_SECRET>",
    "allowed_updates": ["message", "callback_query"]
  }'
```

---

## Деплой через `systemd` + Nginx (Linux VPS)

1. Задайте в `server/.env` продовые параметры (`CS_ENV=production`, пути к БД).
2. Адаптируйте [`infra/chronosentinel.service`](infra/chronosentinel.service) (TCP `127.0.0.1:8000` или Unix-сокет) и установите юнит:

```bash
sudo cp infra/chronosentinel.service /etc/systemd/system/chronosentinel.service
sudo systemctl daemon-reload
sudo systemctl enable --now chronosentinel
sudo systemctl status chronosentinel
```

3. В Nginx проксируйте на `127.0.0.1:8000` маршруты `/healthz`, `/api/v1/sync`, `/api/v1/auth` и `/webhook/telegram`.

---

## Основные команды Telegram-бота

- `/status` — ближайший актуальный будильник и кнопки быстрого пересчёта / отключения дня
- `/alarms` — будильники и расписание на ближайшие 7 дней
- `/timetable` (или `/week`) — чистое расписание пар без времени подъёма
- `/sync` — принудительная синхронизация расписания из APSpace
- `/teams` — внеплановый опрос каналов MS Teams на отмены и переносы
- **Любой текст** — многосоставные команды (`убери будильник на завтра и поставь через 3 часа`, `завтра к 7`, `мое расписание`, `убери последний будильник`).

---

## Запуск тестов

```bash
cd server
.venv/bin/pytest tests/ -q
```
