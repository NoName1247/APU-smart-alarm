-- ==============================================================================
-- ПУТЬ: server/app/db/schema.sql
-- НАЗНАЧЕНИЕ: Полная схема БД SQLite 3 (WAL Mode), индексы, FTS5 и начальные
--             справочные данные шаттлов APU и локаций Куала-Лумпура
-- ==============================================================================

-- 1. Хранилище зашифрованных токенов авторизации (PATA: ms_entra и apu_cas)
CREATE TABLE IF NOT EXISTS oauth_token_vault (
    provider_id TEXT PRIMARY KEY CHECK (provider_id IN ('ms_entra', 'apu_cas')),
    encrypted_access_token BLOB NOT NULL,
    encrypted_refresh_token BLOB NOT NULL,
    access_expires_at INTEGER NOT NULL,
    refresh_expires_at INTEGER NOT NULL,
    updated_via_ip TEXT NOT NULL DEFAULT '127.0.0.1',
    updated_at INTEGER NOT NULL
);

-- 2. Базовое расписание занятий студента из APSpace
CREATE TABLE IF NOT EXISTS base_timetable_slots (
    slot_id TEXT PRIMARY KEY,
    intake_code TEXT NOT NULL,
    module_code TEXT NOT NULL,
    module_title TEXT NOT NULL DEFAULT '',
    lecturer_name TEXT NOT NULL DEFAULT '',
    day_of_week INTEGER NOT NULL CHECK (day_of_week BETWEEN 1 AND 7), -- 1=Mon .. 7=Sun
    start_time_myt TEXT NOT NULL,                                    -- Формат HH:MM (24h)
    end_time_myt TEXT NOT NULL,                                      -- Формат HH:MM (24h)
    room_location TEXT NOT NULL,
    is_online_default INTEGER NOT NULL DEFAULT 0 CHECK (is_online_default IN (0, 1)),
    valid_from_epoch INTEGER NOT NULL,
    valid_until_epoch INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_timetable_dow_valid
    ON base_timetable_slots(day_of_week, valid_from_epoch, valid_until_epoch, start_time_myt);

-- 3. Фиксированное расписание университетских автобусов-шаттлов APU
CREATE TABLE IF NOT EXISTS shuttle_bus_timetables (
    schedule_id INTEGER PRIMARY KEY AUTOINCREMENT,
    route_code TEXT NOT NULL,
    day_category TEXT NOT NULL CHECK (day_category IN ('MON_THU', 'FRI')),
    departure_time_myt TEXT NOT NULL, -- Формат HH:MM (24h, напр. '07:45')
    est_duration_sec INTEGER NOT NULL DEFAULT 1500,
    UNIQUE(route_code, day_category, departure_time_myt)
);

CREATE INDEX IF NOT EXISTS idx_shuttle_lookup
    ON shuttle_bus_timetables(route_code, day_category, departure_time_myt);

-- 4. Таблица идемпотентности и дедупликации сообщений из MS Teams и Telegram
CREATE TABLE IF NOT EXISTS ingested_messages_dedup (
    idempotency_hash TEXT PRIMARY KEY, -- SHA-256(channel_id + msg_id + last_modified_ts)
    source_type TEXT NOT NULL CHECK (source_type IN ('MS_TEAMS', 'TELEGRAM')),
    channel_or_chat_id TEXT NOT NULL,
    raw_sender_id TEXT NOT NULL,
    raw_sender_name TEXT NOT NULL,
    is_verified_lecturer INTEGER NOT NULL DEFAULT 0 CHECK (is_verified_lecturer IN (0, 1)),
    raw_content TEXT NOT NULL,
    affects_schedule INTEGER NOT NULL DEFAULT 0 CHECK (affects_schedule IN (0, 1)),
    ingested_at INTEGER NOT NULL
);

-- 5. Оверрайды расписания (отмены/переносы пар лекторами в Teams или команды из Telegram)
CREATE TABLE IF NOT EXISTS schedule_overrides (
    override_id TEXT PRIMARY KEY,
    target_date TEXT NOT NULL, -- YYYY-MM-DD (Asia/Kuala_Lumpur)
    source_hash TEXT NOT NULL REFERENCES ingested_messages_dedup(idempotency_hash) ON DELETE CASCADE,
    override_type TEXT NOT NULL CHECK (
        override_type IN (
            'CLASS_CANCELLED',
            'CLASS_CONVERTED_ONLINE',
            'CLASS_RESCHEDULED',
            'CUSTOM_TRIP_ARRIVAL',
            'DIRECT_ALARM_SET'
        )
    ),
    target_module TEXT,              -- Код предмета (напр. 'CT042-3-2') или NULL для поездок
    new_event_time_myt TEXT,         -- Новое время начала пары или прибытия HH:MM
    explicit_wake_time_myt TEXT,     -- Прямое время будильника HH:MM (для DIRECT_ALARM_SET)
    custom_destination_name TEXT,    -- Напр. 'Sunway Pyramid'
    dest_lat REAL,
    dest_lon REAL,
    requires_physical_commute INTEGER NOT NULL DEFAULT 1 CHECK (requires_physical_commute IN (0, 1)),
    priority_rank INTEGER NOT NULL,  -- 100=Direct TG, 80=Custom Trip TG, 50=Teams Lecturer
    approval_status TEXT NOT NULL DEFAULT 'APPROVED' CHECK (
        approval_status IN ('APPROVED', 'PENDING_CONFIRMATION', 'REJECTED')
    ),
    reasoning_summary_ru TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_overrides_date_prio
    ON schedule_overrides(target_date, approval_status, priority_rank DESC, created_at DESC);

-- 6. Итоговые подписанные манифесты будильников на каждый день
CREATE TABLE IF NOT EXISTS alarm_manifests (
    manifest_id TEXT PRIMARY KEY,
    target_date TEXT NOT NULL UNIQUE, -- YYYY-MM-DD
    version INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL CHECK (status IN ('ACTIVE_ALARM', 'NO_CLASSES_OFF')),
    t0_watchdog_epoch INTEGER NOT NULL,
    t1_wake_soft_epoch INTEGER NOT NULL,
    t2_wake_hard_epoch INTEGER NOT NULL,
    t3_siren_override_epoch INTEGER NOT NULL,
    t4_leave_home_epoch INTEGER NOT NULL,
    t5_point_of_no_return_epoch INTEGER NOT NULL,
    full_manifest_json TEXT NOT NULL,
    hmac_signature TEXT NOT NULL,
    etag TEXT NOT NULL,
    sync_state TEXT NOT NULL DEFAULT 'PENDING' CHECK (
        sync_state IN ('PENDING', 'PHONE_ACK', 'WATCH_AND_PHONE_ACK')
    ),
    updated_at INTEGER NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_manifests_date ON alarm_manifests(target_date);

-- 7. Паттерн Transactional Outbox для гарантированной отправки FCM Push и уведомлений ТГ
CREATE TABLE IF NOT EXISTS transactional_outbox (
    event_id TEXT PRIMARY KEY,
    event_type TEXT NOT NULL CHECK (
        event_type IN ('DISPATCH_FCM_SYNC', 'SEND_TG_ALERT', 'SEND_TG_CONFIRMATION_PROMPT')
    ),
    payload_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'PENDING' CHECK (status IN ('PENDING', 'COMPLETED', 'DEAD_LETTER')),
    retry_count INTEGER NOT NULL DEFAULT 0,
    next_retry_at INTEGER NOT NULL,
    last_error TEXT,
    created_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_outbox_pending
    ON transactional_outbox(status, next_retry_at)
    WHERE status = 'PENDING';

-- 8. Телеметрия утреннего пробуждения (Watchdog T-5m, шаги, пульс, срабатывание сирены)
CREATE TABLE IF NOT EXISTS telemetry_wakeup_logs (
    log_id INTEGER PRIMARY KEY AUTOINCREMENT,
    target_date TEXT NOT NULL,
    manifest_version INTEGER NOT NULL,
    ble_watchdog_rtt_ms INTEGER NOT NULL,
    watch_battery_pct INTEGER NOT NULL,
    watch_on_wrist INTEGER NOT NULL CHECK (watch_on_wrist IN (0, 1)),
    primary_node_used TEXT NOT NULL CHECK (primary_node_used IN ('WATCH', 'PHONE_FAILOVER')),
    ack_tapped_at_epoch INTEGER,
    verified_awake_epoch INTEGER,
    pow_steps_counted INTEGER NOT NULL DEFAULT 0,
    pow_peak_hr_bpm INTEGER NOT NULL DEFAULT 0,
    siren_phase3_triggered INTEGER NOT NULL DEFAULT 0 CHECK (siren_phase3_triggered IN (0, 1)),
    glyph_used INTEGER NOT NULL DEFAULT 0 CHECK (glyph_used IN (0, 1)),
    recorded_at INTEGER NOT NULL
);

-- 9. Персистентный кэш исторических маршрутов по Куала-Лумпуру (L2 Cache)
CREATE TABLE IF NOT EXISTS route_historical_cache (
    route_cache_key TEXT PRIMARY KEY,
    origin_coords TEXT NOT NULL,
    dest_coords TEXT NOT NULL,
    duration_sec INTEGER NOT NULL,
    traffic_delay_sec INTEGER NOT NULL,
    provider_used TEXT NOT NULL CHECK (provider_used IN ('HERE_V8', 'GMAPS_RPC', 'SEED_DEFAULT')),
    updated_at INTEGER NOT NULL
);

-- 10. Dead Letter Queue для нераспознанных сообщений
CREATE TABLE IF NOT EXISTS dead_letter_queue (
    dlq_id TEXT PRIMARY KEY,
    source_type TEXT NOT NULL,
    raw_payload TEXT NOT NULL,
    error_reason TEXT NOT NULL,
    created_at INTEGER NOT NULL
);

-- 10b. Краткосрочная память диалога Telegram (5 минут TTL, переживает рестарты)
CREATE TABLE IF NOT EXISTS tg_dialogue_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('User', 'Bot')),
    content TEXT NOT NULL,
    created_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_tg_dialogue_chat_ts
    ON tg_dialogue_history(chat_id, created_at DESC);

-- 11. Справочник известных локаций Малайзии (POI) + полнотекстовый индекс FTS5
CREATE TABLE IF NOT EXISTS malaysia_poi_directory (
    poi_id INTEGER PRIMARY KEY AUTOINCREMENT,
    canonical_name TEXT NOT NULL UNIQUE,
    aliases_search_text TEXT NOT NULL, -- Синонимы на русском и английском
    latitude REAL NOT NULL,
    longitude REAL NOT NULL,
    indoor_walk_buffer_sec INTEGER NOT NULL DEFAULT 300
);

CREATE VIRTUAL TABLE IF NOT EXISTS malaysia_poi_fts USING fts5(
    canonical_name,
    aliases_search_text,
    content='malaysia_poi_directory',
    content_rowid='poi_id',
    tokenize='unicode61'
);

-- Триггеры синхронизации FTS5-индекса со справочником локаций
CREATE TRIGGER IF NOT EXISTS trg_poi_ai AFTER INSERT ON malaysia_poi_directory BEGIN
    INSERT INTO malaysia_poi_fts(rowid, canonical_name, aliases_search_text)
    VALUES (new.poi_id, new.canonical_name, new.aliases_search_text);
END;

-- Предзаполнение базовых локаций Куала-Лумпура и шаттлов APU (идемпотентно)
INSERT OR IGNORE INTO malaysia_poi_directory (canonical_name, aliases_search_text, latitude, longitude, indoor_walk_buffer_sec) VALUES
    ('APU Campus (Asia Pacific University)', 'apu вуз универ кампус апу техпарк technology park malaysia bukit jalil', 3.055400, 101.700500, 300),
    ('Sunway Pyramid', 'санвей пирамид санни пирамид пирамида sunway pyramid mall bandar sunway', 3.073300, 101.606700, 420),
    ('Pavilion Bukit Jalil', 'павилион букит джалил павильон pavilion bukit jalil mall', 3.050300, 101.671400, 360),
    ('KLCC / Suria KLCC', 'клсс петронасы башни сурия klcc twin towers центр', 3.157900, 101.711600, 420),
    ('Mid Valley Megamall', 'мид велли мидвелли mid valley megamall gardens', 3.117700, 101.677400, 360),
    ('KL Sentral', 'кл сентрал вокзал kl sentral station nu sentral', 3.134200, 101.686100, 360),
    ('Bukit Bintang / Pavilion KL', 'букит бинтанг павилион кл центр pavilion kuala lumpur trx', 3.148900, 101.713300, 360);

-- Предзаполнение утреннего расписания шаттлов APU от LRT Bukit Jalil
INSERT OR IGNORE INTO shuttle_bus_timetables (route_code, day_category, departure_time_myt, est_duration_sec) VALUES
    ('LRT_BUKIT_JALIL_TO_APU', 'MON_THU', '07:15', 1380),
    ('LRT_BUKIT_JALIL_TO_APU', 'MON_THU', '07:30', 1500),
    ('LRT_BUKIT_JALIL_TO_APU', 'MON_THU', '07:45', 1500),
    ('LRT_BUKIT_JALIL_TO_APU', 'MON_THU', '08:00', 1620),
    ('LRT_BUKIT_JALIL_TO_APU', 'MON_THU', '08:15', 1620),
    ('LRT_BUKIT_JALIL_TO_APU', 'MON_THU', '08:30', 1500),
    ('LRT_BUKIT_JALIL_TO_APU', 'MON_THU', '09:00', 1380),
    ('LRT_BUKIT_JALIL_TO_APU', 'MON_THU', '09:30', 1320),
    ('LRT_BUKIT_JALIL_TO_APU', 'MON_THU', '10:00', 1200),
    ('LRT_BUKIT_JALIL_TO_APU', 'FRI',     '07:15', 1380),
    ('LRT_BUKIT_JALIL_TO_APU', 'FRI',     '07:30', 1500),
    ('LRT_BUKIT_JALIL_TO_APU', 'FRI',     '07:45', 1500),
    ('LRT_BUKIT_JALIL_TO_APU', 'FRI',     '08:00', 1620),
    ('LRT_BUKIT_JALIL_TO_APU', 'FRI',     '08:30', 1500),
    ('LRT_BUKIT_JALIL_TO_APU', 'FRI',     '09:00', 1380),
    ('LRT_BUKIT_JALIL_TO_APU', 'FRI',     '09:30', 1320),
    ('LRT_BUKIT_JALIL_TO_APU', 'FRI',     '10:00', 1200),
    ('DIVO_TO_APU',            'MON_THU', '07:45', 1800),
    ('DIVO_TO_APU',            'MON_THU', '09:45', 1800),
    ('DIVO_TO_APU',            'MON_THU', '11:25', 1800),
    ('DIVO_TO_APU',            'MON_THU', '13:25', 1800),
    ('DIVO_TO_APU',            'FRI',     '07:45', 1800),
    ('DIVO_TO_APU',            'FRI',     '09:45', 1800),
    ('DIVO_TO_APU',            'FRI',     '11:25', 1800),
    ('DIVO_TO_APU',            'FRI',     '13:25', 1800);