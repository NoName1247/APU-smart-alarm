# ==============================================================================
# ПУТЬ: server/app/db/repositories.py
# НАЗНАЧЕНИЕ: Слой доступа к данным (Data Access Layer) поверх SQLite SWMR Engine.
#             Обеспечивает атомарность записи манифестов и Transactional Outbox.
# ==============================================================================
from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass
from typing import Any, Callable

from app.core.crypto_vault import CryptoTokenVault, DecryptedTokenBundle
from app.core.exceptions import TokenExpiredOrMissingError
from app.db.engine import SQLiteSWMREngine


@dataclass(frozen=True, slots=True)
class TimetableSlotRow:
    slot_id: str
    intake_code: str
    module_code: str
    module_title: str
    lecturer_name: str
    day_of_week: int
    start_time_myt: str
    end_time_myt: str
    room_location: str
    is_online_default: bool
    valid_from_epoch: int | None = None
    valid_until_epoch: int | None = None


@dataclass(frozen=True, slots=True)
class ShuttleSlotRow:
    route_code: str
    day_category: str
    departure_time_myt: str
    est_duration_sec: int


@dataclass(frozen=True, slots=True)
class ScheduleOverrideRow:
    override_id: str
    target_date: str
    source_hash: str
    override_type: str
    target_module: str | None
    new_event_time_myt: str | None
    explicit_wake_time_myt: str | None
    custom_destination_name: str | None
    dest_lat: float | None
    dest_lon: float | None
    requires_physical_commute: bool
    priority_rank: int
    approval_status: str
    reasoning_summary_ru: str
    created_at: int


@dataclass(frozen=True, slots=True)
class StoredManifestRow:
    manifest_id: str
    target_date: str
    version: int
    status: str
    t0_watchdog_epoch: int
    t1_wake_soft_epoch: int
    t2_wake_hard_epoch: int
    t3_siren_override_epoch: int
    t4_leave_home_epoch: int
    t5_point_of_no_return_epoch: int
    full_manifest_json: str
    hmac_signature: str
    etag: str
    sync_state: str
    updated_at: int


@dataclass(frozen=True, slots=True)
class OutboxEventRow:
    event_id: str
    event_type: str
    payload: dict[str, Any]
    retry_count: int


class ChronoRepository:
    """Единый фасад репозиториев для работы со всеми таблицами SQLite WAL."""

    def __init__(self, engine: SQLiteSWMREngine, vault: CryptoTokenVault) -> None:
        self._engine = engine
        self._vault = vault

    # --------------------------------------------------------------------------
    # 1. Управление токенами PATA (MS Entra ID и APU CAS)
    # --------------------------------------------------------------------------
    async def upsert_oauth_tokens(
        self,
        *,
        provider_id: str,
        access_token: str,
        refresh_token: str,
        access_expires_at: int,
        refresh_expires_at: int,
        client_ip: str,
    ) -> None:
        enc_access = self._vault.encrypt_token(access_token, provider_id)
        enc_refresh = self._vault.encrypt_token(refresh_token, provider_id)
        now_ts = int(time.time())

        async with self._engine.write_transaction() as conn:
            await conn.execute(
                """
                INSERT INTO oauth_token_vault (
                    provider_id, encrypted_access_token, encrypted_refresh_token,
                    access_expires_at, refresh_expires_at, updated_via_ip, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(provider_id) DO UPDATE SET
                    encrypted_access_token = excluded.encrypted_access_token,
                    encrypted_refresh_token = CASE
                        WHEN length(excluded.encrypted_refresh_token) > 0
                        THEN excluded.encrypted_refresh_token
                        ELSE oauth_token_vault.encrypted_refresh_token
                    END,
                    access_expires_at = excluded.access_expires_at,
                    refresh_expires_at = excluded.refresh_expires_at,
                    updated_via_ip = excluded.updated_via_ip,
                    updated_at = excluded.updated_at;
                """,
                (
                    provider_id,
                    enc_access,
                    enc_refresh,
                    access_expires_at,
                    refresh_expires_at,
                    client_ip,
                    now_ts,
                ),
            )

    async def get_valid_token_bundle(
        self, provider_id: str, min_ttl_buffer_sec: int = 300
    ) -> DecryptedTokenBundle:
        async with self._engine.read_connection() as conn:
            cursor = await conn.execute(
                """
                SELECT encrypted_access_token, encrypted_refresh_token,
                       access_expires_at, refresh_expires_at
                FROM oauth_token_vault
                WHERE provider_id = ?;
                """,
                (provider_id,),
            )
            row = await cursor.fetchone()

        if row is None:
            raise TokenExpiredOrMissingError(provider_id, "No token entry in vault")

        now_ts = int(time.time())
        if row["access_expires_at"] <= now_ts + min_ttl_buffer_sec:
            raise TokenExpiredOrMissingError(
                provider_id,
                f"Access token expired or expiring within {min_ttl_buffer_sec}s",
            )

        access_tok = self._vault.decrypt_token(row["encrypted_access_token"], provider_id)
        refresh_tok = self._vault.decrypt_token(row["encrypted_refresh_token"], provider_id)
        return DecryptedTokenBundle(
            provider_id=provider_id,
            access_token=access_tok,
            refresh_token=refresh_tok,
            access_expires_at=int(row["access_expires_at"]),
            refresh_expires_at=int(row["refresh_expires_at"]),
        )

    async def check_any_token_needs_pata_refresh(self, horizon_sec: int = 1800) -> bool:
        """Проверяет, нужно ли попросить смартфон обновить токен MS Entra в текущем окне синхронизации."""
        now_ts = int(time.time())
        async with self._engine.read_connection() as conn:
            cursor = await conn.execute(
                """
                SELECT COUNT(*) AS valid_cnt
                FROM oauth_token_vault
                WHERE provider_id = 'ms_entra'
                  AND access_expires_at > ?;
                """,
                (now_ts + horizon_sec,),
            )
            row = await cursor.fetchone()
            valid_count = int(row["valid_cnt"]) if row else 0
            return valid_count < 1

    # --------------------------------------------------------------------------
    # 2. Дедупликация входящих сообщений (MS Teams и Telegram)
    # --------------------------------------------------------------------------
    async def filter_new_message_hashes(self, candidate_hashes: list[str]) -> set[str]:
        """Возвращает только те хэши из списка, которых еще нет в БД."""
        if not candidate_hashes:
            return set()
        placeholders = ",".join("?" for _ in candidate_hashes)
        async with self._engine.read_connection() as conn:
            cursor = await conn.execute(
                f"SELECT idempotency_hash FROM ingested_messages_dedup WHERE idempotency_hash IN ({placeholders});",
                tuple(candidate_hashes),
            )
            existing = {row["idempotency_hash"] for row in await cursor.fetchall()}
        return set(candidate_hashes) - existing

    async def record_ingested_message(
        self,
        *,
        idempotency_hash: str,
        source_type: str,
        channel_or_chat_id: str,
        raw_sender_id: str,
        raw_sender_name: str,
        is_verified_lecturer: bool,
        raw_content: str,
        affects_schedule: bool,
    ) -> None:
        now_ts = int(time.time())
        async with self._engine.write_transaction() as conn:
            await conn.execute(
                """
                INSERT OR IGNORE INTO ingested_messages_dedup (
                    idempotency_hash, source_type, channel_or_chat_id,
                    raw_sender_id, raw_sender_name, is_verified_lecturer,
                    raw_content, affects_schedule, ingested_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    idempotency_hash,
                    source_type,
                    channel_or_chat_id,
                    raw_sender_id,
                    raw_sender_name,
                    1 if is_verified_lecturer else 0,
                    raw_content,
                    1 if affects_schedule else 0,
                    now_ts,
                ),
            )

    # --------------------------------------------------------------------------
    # 3. Базовое расписание занятий, шаттлы и оверрайды
    # --------------------------------------------------------------------------
    async def replace_base_timetable_slots(self, slots: list[TimetableSlotRow], valid_from: int, valid_until: int) -> None:
        async with self._engine.write_transaction() as conn:
            await conn.execute(
                "DELETE FROM base_timetable_slots WHERE valid_from_epoch >= ? AND valid_until_epoch <= ?;",
                (valid_from, valid_until),
            )
            for s in slots:
                await conn.execute(
                    """
                    INSERT OR REPLACE INTO base_timetable_slots (
                        slot_id, intake_code, module_code, module_title, lecturer_name,
                        day_of_week, start_time_myt, end_time_myt, room_location,
                        is_online_default, valid_from_epoch, valid_until_epoch
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        s.slot_id,
                        s.intake_code,
                        s.module_code,
                        s.module_title,
                        s.lecturer_name,
                        s.day_of_week,
                        s.start_time_myt,
                        s.end_time_myt,
                        s.room_location,
                        1 if s.is_online_default else 0,
                        s.valid_from_epoch if s.valid_from_epoch is not None else valid_from,
                        s.valid_until_epoch if s.valid_until_epoch is not None else valid_until,
                    ),
                )

    async def get_timetable_for_day(self, day_of_week: int, target_epoch: int) -> list[TimetableSlotRow]:
        async with self._engine.read_connection() as conn:
            cursor = await conn.execute(
                """
                SELECT slot_id, intake_code, module_code, module_title, lecturer_name,
                       day_of_week, start_time_myt, end_time_myt, room_location, is_online_default
                FROM base_timetable_slots
                WHERE day_of_week = ?
                  AND valid_from_epoch <= ?
                  AND valid_until_epoch >= ?
                ORDER BY start_time_myt ASC;
                """,
                (day_of_week, target_epoch, target_epoch),
            )
            rows = await cursor.fetchall()
        return [
            TimetableSlotRow(
                slot_id=r["slot_id"],
                intake_code=r["intake_code"],
                module_code=r["module_code"],
                module_title=r["module_title"],
                lecturer_name=r["lecturer_name"],
                day_of_week=int(r["day_of_week"]),
                start_time_myt=r["start_time_myt"],
                end_time_myt=r["end_time_myt"],
                room_location=r["room_location"],
                is_online_default=bool(r["is_online_default"]),
            )
            for r in rows
        ]

    async def get_shuttle_departures(self, route_code: str, is_friday: bool) -> list[ShuttleSlotRow]:
        day_cat = "FRI" if is_friday else "MON_THU"
        async with self._engine.read_connection() as conn:
            cursor = await conn.execute(
                """
                SELECT route_code, day_category, departure_time_myt, est_duration_sec
                FROM shuttle_bus_timetables
                WHERE route_code = ? AND day_category = ?
                ORDER BY departure_time_myt ASC;
                """,
                (route_code, day_cat),
            )
            rows = await cursor.fetchall()
        return [
            ShuttleSlotRow(
                route_code=r["route_code"],
                day_category=r["day_category"],
                departure_time_myt=r["departure_time_myt"],
                est_duration_sec=int(r["est_duration_sec"]),
            )
            for r in rows
        ]

    async def insert_schedule_override(self, override: ScheduleOverrideRow) -> None:
        async with self._engine.write_transaction() as conn:
            await conn.execute(
                """
                INSERT OR REPLACE INTO schedule_overrides (
                    override_id, target_date, source_hash, override_type,
                    target_module, new_event_time_myt, explicit_wake_time_myt,
                    custom_destination_name, dest_lat, dest_lon,
                    requires_physical_commute, priority_rank, approval_status,
                    reasoning_summary_ru, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    override.override_id,
                    override.target_date,
                    override.source_hash,
                    override.override_type,
                    override.target_module,
                    override.new_event_time_myt,
                    override.explicit_wake_time_myt,
                    override.custom_destination_name,
                    override.dest_lat,
                    override.dest_lon,
                    1 if override.requires_physical_commute else 0,
                    override.priority_rank,
                    override.approval_status,
                    override.reasoning_summary_ru,
                    override.created_at,
                ),
            )

    async def update_override_approval_status(self, override_id: str, new_status: str) -> ScheduleOverrideRow | None:
        async with self._engine.write_transaction() as conn:
            await conn.execute(
                "UPDATE schedule_overrides SET approval_status = ? WHERE override_id = ?;",
                (new_status, override_id),
            )
            cursor = await conn.execute(
                "SELECT * FROM schedule_overrides WHERE override_id = ?;",
                (override_id,),
            )
            r = await cursor.fetchone()
            if not r:
                return None
            return self._row_to_override(r)

    async def get_approved_overrides_for_date(self, target_date: str) -> list[ScheduleOverrideRow]:
        async with self._engine.read_connection() as conn:
            cursor = await conn.execute(
                """
                SELECT * FROM schedule_overrides
                WHERE target_date = ? AND approval_status = 'APPROVED'
                ORDER BY priority_rank DESC, created_at DESC;
                """,
                (target_date,),
            )
            rows = await cursor.fetchall()
        return [self._row_to_override(r) for r in rows]

    async def reject_overrides_by_types_for_date(
        self, target_date: str, override_types: tuple[str, ...]
    ) -> None:
        if not override_types:
            return
        placeholders = ",".join("?" for _ in override_types)
        async with self._engine.write_transaction() as conn:
            await conn.execute(
                f"""
                UPDATE schedule_overrides
                SET approval_status = 'REJECTED'
                WHERE target_date = ?
                  AND approval_status = 'APPROVED'
                  AND override_type IN ({placeholders});
                """,
                (target_date, *override_types),
            )

    async def reject_all_overrides_for_date(self, target_date: str) -> int:
        async with self._engine.write_transaction() as conn:
            cursor = await conn.execute(
                """
                UPDATE schedule_overrides
                SET approval_status = 'REJECTED'
                WHERE target_date = ?
                  AND approval_status IN ('APPROVED', 'PENDING_CONFIRMATION');
                """,
                (target_date,),
            )
            return cursor.rowcount if cursor.rowcount is not None else 0

    async def get_active_manual_overrides(self, limit: int = 10) -> list[ScheduleOverrideRow]:
        async with self._engine.read_connection() as conn:
            cursor = await conn.execute(
                """
                SELECT * FROM schedule_overrides
                WHERE approval_status = 'APPROVED'
                  AND override_type IN ('DIRECT_ALARM_SET', 'CUSTOM_TRIP_ARRIVAL')
                ORDER BY created_at DESC, rowid DESC
                LIMIT ?;
                """,
                (limit,),
            )
            rows = await cursor.fetchall()
        return [self._row_to_override(r) for r in rows]

    async def reject_recent_manual_overrides(self, count: int) -> list[str]:
        if count <= 0:
            return []
        async with self._engine.write_transaction() as conn:
            cursor = await conn.execute(
                """
                SELECT override_id, target_date
                FROM schedule_overrides
                WHERE approval_status = 'APPROVED'
                  AND override_type IN ('DIRECT_ALARM_SET', 'CUSTOM_TRIP_ARRIVAL')
                ORDER BY created_at DESC, rowid DESC
                LIMIT ?;
                """,
                (count,),
            )
            rows = await cursor.fetchall()
            if not rows:
                return []
            ids = [r["override_id"] for r in rows]
            dates: list[str] = []
            for r in rows:
                if r["target_date"] not in dates:
                    dates.append(r["target_date"])
            placeholders = ",".join("?" for _ in ids)
            await conn.execute(
                f"UPDATE schedule_overrides SET approval_status = 'REJECTED' WHERE override_id IN ({placeholders});",
                tuple(ids),
            )
            return dates

    async def append_tg_dialogue_turn(
        self, chat_id: int, role: str, content: str, created_at_epoch: int
    ) -> None:
        compact = " ".join(content.strip().split())[:260]
        if not compact:
            return
        cutoff = created_at_epoch - 3600
        async with self._engine.write_transaction() as conn:
            await conn.execute(
                "INSERT INTO tg_dialogue_history (chat_id, role, content, created_at) VALUES (?, ?, ?, ?);",
                (chat_id, role, compact, created_at_epoch),
            )
            await conn.execute(
                "DELETE FROM tg_dialogue_history WHERE chat_id = ? AND created_at < ?;",
                (chat_id, cutoff),
            )

    async def get_recent_tg_dialogue_turns(
        self,
        chat_id: int,
        now_epoch: int,
        ttl_sec: int = 300,
        limit: int = 12,
    ) -> list[tuple[int, str, str]]:
        cutoff = now_epoch - ttl_sec
        async with self._engine.read_connection() as conn:
            cursor = await conn.execute(
                """
                SELECT created_at, role, content
                FROM tg_dialogue_history
                WHERE chat_id = ? AND created_at >= ?
                ORDER BY id DESC
                LIMIT ?;
                """,
                (chat_id, cutoff, limit),
            )
            rows = await cursor.fetchall()
        return [(int(r["created_at"]), r["role"], r["content"]) for r in reversed(rows)]

    @staticmethod
    def _row_to_override(r: Any) -> ScheduleOverrideRow:
        return ScheduleOverrideRow(
            override_id=r["override_id"],
            target_date=r["target_date"],
            source_hash=r["source_hash"],
            override_type=r["override_type"],
            target_module=r["target_module"],
            new_event_time_myt=r["new_event_time_myt"],
            explicit_wake_time_myt=r["explicit_wake_time_myt"],
            custom_destination_name=r["custom_destination_name"],
            dest_lat=float(r["dest_lat"]) if r["dest_lat"] is not None else None,
            dest_lon=float(r["dest_lon"]) if r["dest_lon"] is not None else None,
            requires_physical_commute=bool(r["requires_physical_commute"]),
            priority_rank=int(r["priority_rank"]),
            approval_status=r["approval_status"],
            reasoning_summary_ru=r["reasoning_summary_ru"],
            created_at=int(r["created_at"]),
        )

    # --------------------------------------------------------------------------
    # 4. Манифесты будильников + Атомарный Transactional Outbox
    # --------------------------------------------------------------------------
    async def save_manifest_with_outbox(
        self,
        *,
        manifest_id: str,
        target_date: str,
        status: str,
        t0_watchdog_epoch: int,
        t1_wake_soft_epoch: int,
        t2_wake_hard_epoch: int,
        t3_siren_override_epoch: int,
        t4_leave_home_epoch: int,
        t5_point_of_no_return_epoch: int,
        manifest_dict: dict[str, Any],
        hmac_signature: str,
        etag: str,
        sign_fn: Callable[[dict[str, Any]], str] | None = None,
        dispatch_fcm_push: bool = False,
        tg_alert_message: str | None = None,
    ) -> int:
        """
        Сохраняет или обновляет манифест будильника (автоматически инкрементируя version)
        и в ТОЙ ЖЕ транзакции ставит задачи в transactional_outbox.
        """
        now_ts = int(time.time())
        async with self._engine.write_transaction() as conn:
            cursor = await conn.execute(
                "SELECT version, etag, hmac_signature FROM alarm_manifests WHERE target_date = ?;",
                (target_date,),
            )
            existing = await cursor.fetchone()
            if existing:
                # Если ETag / контент не изменился, не плодим версии и не шлем повторный push
                if existing["etag"] == etag or existing["hmac_signature"] == hmac_signature:
                    return int(existing["version"])
                new_version = int(existing["version"]) + 1
            else:
                new_version = 1

            manifest_dict["version"] = new_version
            final_signature = sign_fn(manifest_dict) if sign_fn is not None else hmac_signature
            manifest_dict["hmac_sha256"] = final_signature
            full_json = json.dumps(manifest_dict, ensure_ascii=False)

            await conn.execute(
                """
                INSERT INTO alarm_manifests (
                    manifest_id, target_date, version, status,
                    t0_watchdog_epoch, t1_wake_soft_epoch, t2_wake_hard_epoch,
                    t3_siren_override_epoch, t4_leave_home_epoch, t5_point_of_no_return_epoch,
                    full_manifest_json, hmac_signature, etag, sync_state, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'PENDING', ?)
                ON CONFLICT(target_date) DO UPDATE SET
                    manifest_id = excluded.manifest_id,
                    version = excluded.version,
                    status = excluded.status,
                    t0_watchdog_epoch = excluded.t0_watchdog_epoch,
                    t1_wake_soft_epoch = excluded.t1_wake_soft_epoch,
                    t2_wake_hard_epoch = excluded.t2_wake_hard_epoch,
                    t3_siren_override_epoch = excluded.t3_siren_override_epoch,
                    t4_leave_home_epoch = excluded.t4_leave_home_epoch,
                    t5_point_of_no_return_epoch = excluded.t5_point_of_no_return_epoch,
                    full_manifest_json = excluded.full_manifest_json,
                    hmac_signature = excluded.hmac_signature,
                    etag = excluded.etag,
                    sync_state = 'PENDING',
                    updated_at = excluded.updated_at;
                """,
                (
                    manifest_id,
                    target_date,
                    new_version,
                    status,
                    t0_watchdog_epoch,
                    t1_wake_soft_epoch,
                    t2_wake_hard_epoch,
                    t3_siren_override_epoch,
                    t4_leave_home_epoch,
                    t5_point_of_no_return_epoch,
                    full_json,
                    final_signature,
                    etag,
                    now_ts,
                ),
            )

            if dispatch_fcm_push:
                await conn.execute(
                    """
                    INSERT INTO transactional_outbox (
                        event_id, event_type, payload_json, status, next_retry_at, created_at
                    ) VALUES (?, 'DISPATCH_FCM_SYNC', ?, 'PENDING', ?, ?);
                    """,
                    (
                        str(uuid.uuid4()),
                        json.dumps({"target_date": target_date, "version": new_version}),
                        now_ts,
                        now_ts,
                    ),
                )

            if tg_alert_message:
                await conn.execute(
                    """
                    INSERT INTO transactional_outbox (
                        event_id, event_type, payload_json, status, next_retry_at, created_at
                    ) VALUES (?, 'SEND_TG_ALERT', ?, 'PENDING', ?, ?);
                    """,
                    (
                        str(uuid.uuid4()),
                        json.dumps({"text": tg_alert_message, "target_date": target_date}),
                        now_ts,
                        now_ts,
                    ),
                )

            return new_version

    async def get_manifest_for_date(self, target_date: str) -> StoredManifestRow | None:
        async with self._engine.read_connection() as conn:
            cursor = await conn.execute(
                "SELECT * FROM alarm_manifests WHERE target_date = ?;",
                (target_date,),
            )
            r = await cursor.fetchone()
        if not r:
            return None
        return StoredManifestRow(
            manifest_id=r["manifest_id"],
            target_date=r["target_date"],
            version=int(r["version"]),
            status=r["status"],
            t0_watchdog_epoch=int(r["t0_watchdog_epoch"]),
            t1_wake_soft_epoch=int(r["t1_wake_soft_epoch"]),
            t2_wake_hard_epoch=int(r["t2_wake_hard_epoch"]),
            t3_siren_override_epoch=int(r["t3_siren_override_epoch"]),
            t4_leave_home_epoch=int(r["t4_leave_home_epoch"]),
            t5_point_of_no_return_epoch=int(r["t5_point_of_no_return_epoch"]),
            full_manifest_json=r["full_manifest_json"],
            hmac_signature=r["hmac_signature"],
            etag=r["etag"],
            sync_state=r["sync_state"],
            updated_at=int(r["updated_at"]),
        )

    async def mark_manifest_synced(self, target_date: str, sync_state: str) -> None:
        async with self._engine.write_transaction() as conn:
            await conn.execute(
                "UPDATE alarm_manifests SET sync_state = ?, updated_at = ? WHERE target_date = ?;",
                (sync_state, int(time.time()), target_date),
            )

    # --------------------------------------------------------------------------
    # 5. Очередь Outbox, Кэш маршрутов L2, Телеметрия и DLQ
    # --------------------------------------------------------------------------
    async def fetch_pending_outbox_events(self, limit: int = 10) -> list[OutboxEventRow]:
        now_ts = int(time.time())
        async with self._engine.read_connection() as conn:
            cursor = await conn.execute(
                """
                SELECT event_id, event_type, payload_json, retry_count
                FROM transactional_outbox
                WHERE status = 'PENDING' AND next_retry_at <= ?
                ORDER BY created_at ASC
                LIMIT ?;
                """,
                (now_ts, limit),
            )
            rows = await cursor.fetchall()
        return [
            OutboxEventRow(
                event_id=r["event_id"],
                event_type=r["event_type"],
                payload=json.loads(r["payload_json"]),
                retry_count=int(r["retry_count"]),
            )
            for r in rows
        ]

    async def complete_outbox_event(self, event_id: str) -> None:
        async with self._engine.write_transaction() as conn:
            await conn.execute(
                "UPDATE transactional_outbox SET status = 'COMPLETED' WHERE event_id = ?;",
                (event_id,),
            )

    async def fail_or_retry_outbox_event(
        self, event_id: str, retry_count: int, error_msg: str, max_retries: int = 4
    ) -> None:
        now_ts = int(time.time())
        if retry_count + 1 >= max_retries:
            new_status = "DEAD_LETTER"
            next_retry = now_ts
        else:
            new_status = "PENDING"
            next_retry = now_ts + (2 ** (retry_count + 1)) * 5

        async with self._engine.write_transaction() as conn:
            await conn.execute(
                """
                UPDATE transactional_outbox
                SET status = ?, retry_count = retry_count + 1, next_retry_at = ?, last_error = ?
                WHERE event_id = ?;
                """,
                (new_status, next_retry, error_msg[:500], event_id),
            )

    async def get_cached_route(
        self, route_cache_key: str, max_age_sec: int = 1209600
    ) -> tuple[int, int] | None:
        """Возвращает (duration_sec, traffic_delay_sec) из L2 кэша SQLite."""
        cutoff = int(time.time()) - max_age_sec
        async with self._engine.read_connection() as conn:
            cursor = await conn.execute(
                """
                SELECT duration_sec, traffic_delay_sec
                FROM route_historical_cache
                WHERE route_cache_key = ? AND updated_at >= ?;
                """,
                (route_cache_key, cutoff),
            )
            row = await cursor.fetchone()
        if not row:
            return None
        return int(row["duration_sec"]), int(row["traffic_delay_sec"])

    async def upsert_cached_route(
        self,
        *,
        route_cache_key: str,
        origin_coords: str,
        dest_coords: str,
        duration_sec: int,
        traffic_delay_sec: int,
        provider_used: str,
    ) -> None:
        async with self._engine.write_transaction() as conn:
            await conn.execute(
                """
                INSERT OR REPLACE INTO route_historical_cache (
                    route_cache_key, origin_coords, dest_coords,
                    duration_sec, traffic_delay_sec, provider_used, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    route_cache_key,
                    origin_coords,
                    dest_coords,
                    duration_sec,
                    traffic_delay_sec,
                    provider_used,
                    int(time.time()),
                ),
            )

    async def insert_wakeup_telemetry(self, payload: dict[str, Any]) -> None:
        async with self._engine.write_transaction() as conn:
            await conn.execute(
                """
                INSERT INTO telemetry_wakeup_logs (
                    target_date, manifest_version, ble_watchdog_rtt_ms,
                    watch_battery_pct, watch_on_wrist, primary_node_used,
                    ack_tapped_at_epoch, verified_awake_epoch,
                    pow_steps_counted, pow_peak_hr_bpm,
                    siren_phase3_triggered, glyph_used, recorded_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    payload["target_date"],
                    int(payload["manifest_version"]),
                    int(payload["ble_watchdog_rtt_ms"]),
                    int(payload["watch_battery_pct"]),
                    1 if payload.get("watch_on_wrist") else 0,
                    payload.get("primary_node_used", "WATCH"),
                    payload.get("ack_tapped_at_epoch"),
                    payload.get("verified_awake_epoch"),
                    int(payload.get("pow_steps_counted", 0)),
                    int(payload.get("pow_peak_hr_bpm", 0)),
                    1 if payload.get("siren_phase3_triggered") else 0,
                    1 if payload.get("glyph_used") else 0,
                    int(time.time()),
                ),
            )

    async def insert_dlq_record(self, source_type: str, raw_payload: str, error_reason: str) -> None:
        async with self._engine.write_transaction() as conn:
            await conn.execute(
                """
                INSERT INTO dead_letter_queue (dlq_id, source_type, raw_payload, error_reason, created_at)
                VALUES (?, ?, ?, ?, ?);
                """,
                (str(uuid.uuid4()), source_type, raw_payload[:4000], error_reason[:500], int(time.time())),
            )