# ==============================================================================
# ПУТЬ: server/app/scrapers/apspace_client.py
# НАЗНАЧЕНИЕ: Асинхронный клиент JSON API расписания занятий APU (APSpace)
# ==============================================================================
from __future__ import annotations

import hashlib
import logging
from datetime import date, datetime, time as dt_time, timedelta

from app.config import Settings
from app.db.repositories import ChronoRepository, TimetableSlotRow
from app.scrapers.tls_client import ImpersonatedTLSClient

logger = logging.getLogger("chronosentinel.scraper.apspace")


class APSpaceTimetableClient:
    """
    Синхронизирует сетку расписания занятий студента APU (Asia Pacific University)
    из JSON-фида APSpace для указанного кода группы (Intake Code).
    """

    TIMETABLE_JSON_URL = "https://s3-ap-southeast-1.amazonaws.com/open-ws/weektimetable"

    DAY_NAME_TO_INT = {
        "MON": 1,
        "MONDAY": 1,
        "TUE": 2,
        "TUESDAY": 2,
        "WED": 3,
        "WEDNESDAY": 3,
        "THU": 4,
        "THURSDAY": 4,
        "FRI": 5,
        "FRIDAY": 5,
        "SAT": 6,
        "SATURDAY": 6,
        "SUN": 7,
        "SUNDAY": 7,
    }

    def __init__(
        self,
        settings: Settings,
        repo: ChronoRepository,
        tls_client: ImpersonatedTLSClient,
    ) -> None:
        self._settings = settings
        self._repo = repo
        self._tls = tls_client

    async def sync_weekly_timetable(self) -> int:
        """
        Скачивает актуальный JSON расписания APU, фильтрует по группе студента
        (например, UC2F2502CS(DA)) и обновляет таблицу base_timetable_slots в SQLite.
        """
        raw_items = await self._tls.request_json(
            "GET",
            self.TIMETABLE_JSON_URL,
            provider_id_for_auth_error="apu_cas",
        )
        if not isinstance(raw_items, list):
            return 0

        target_intake = self._settings.apu_intake_code.strip().upper()
        target_group = self._settings.apu_group_id.strip().upper()
        tz = self._settings.tz_info
        now_myt = datetime.now(tz)
        # Базовый горизонт текущей и следующей недели (если в записи нет точной даты)
        monday_myt = (now_myt - timedelta(days=now_myt.weekday())).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        default_from_epoch = int(monday_myt.timestamp())
        default_until_epoch = int((monday_myt + timedelta(days=21)).timestamp())

        matched_slots: list[TimetableSlotRow] = []
        seen_slot_ids: set[str] = set()
        for entry in raw_items:
            intake = str(entry.get("INTAKE", "")).strip().upper()
            if intake != target_intake:
                continue

            # Если задана группа — фильтруем по полю GROUPING (например "G3")
            if target_group:
                entry_group = str(entry.get("GROUPING", "")).strip().upper()
                if entry_group and entry_group != target_group:
                    continue

            modid = str(entry.get("MODID", "UNKNOWN_MOD")).strip()
            mod_name = str(entry.get("MODULE_NAME", modid)).strip()
            lecturer = str(entry.get("NAME", "")).strip()
            room = str(entry.get("ROOM", "APU Campus")).strip()
            location = str(entry.get("LOCATION", "")).strip().upper()

            datestamp_iso = str(entry.get("DATESTAMP_ISO", "")).strip()
            slot_from_epoch = default_from_epoch
            slot_until_epoch = default_until_epoch
            dow = self.DAY_NAME_TO_INT.get(
                str(entry.get("DAY", "MON")).strip().upper()[:3], 1
            )
            if datestamp_iso:
                try:
                    slot_date = date.fromisoformat(datestamp_iso)
                    dow = slot_date.isoweekday()
                    slot_from_epoch = int(
                        datetime.combine(slot_date, dt_time(0, 0, 0), tzinfo=tz).timestamp()
                    )
                    slot_until_epoch = int(
                        datetime.combine(slot_date, dt_time(23, 59, 59), tzinfo=tz).timestamp()
                    )
                except ValueError:
                    datestamp_iso = ""

            start_hhmm = self._normalize_time_str(str(entry.get("TIME_FROM", "08:30")))
            end_hhmm = self._normalize_time_str(str(entry.get("TIME_TO", "10:30")))

            is_online = location == "ONL" or any(
                kw in room.lower() for kw in ("online", "teams", "virtual", "onl")
            )

            date_key = datestamp_iso or f"dow{dow}"
            slot_id = hashlib.sha256(
                f"{intake}:{target_group}:{date_key}:{modid}:{start_hhmm}".encode("utf-8")
            ).hexdigest()[:24]
            if slot_id in seen_slot_ids:
                continue
            seen_slot_ids.add(slot_id)

            matched_slots.append(
                TimetableSlotRow(
                    slot_id=slot_id,
                    intake_code=intake,
                    module_code=modid,
                    module_title=mod_name,
                    lecturer_name=lecturer,
                    day_of_week=dow,
                    start_time_myt=start_hhmm,
                    end_time_myt=end_hhmm,
                    room_location=room,
                    is_online_default=is_online,
                    valid_from_epoch=slot_from_epoch,
                    valid_until_epoch=slot_until_epoch,
                )
            )

        if matched_slots:
            min_from = min(
                s.valid_from_epoch for s in matched_slots if s.valid_from_epoch is not None
            )
            max_until = max(
                s.valid_until_epoch for s in matched_slots if s.valid_until_epoch is not None
            )
            delete_from = min(default_from_epoch, min_from) - 86400 * 7
            delete_until = max(default_until_epoch, max_until) + 86400 * 7
            await self._repo.replace_base_timetable_slots(
                matched_slots, delete_from, delete_until
            )
        logger.info(
            "APSpace timetable synced for intake %s (group=%s): %d class slots stored.",
            target_intake,
            target_group or "ALL",
            len(matched_slots),
        )
        return len(matched_slots)

    @staticmethod
    def _normalize_time_str(raw_time: str) -> str:
        """Конвертирует строки времени вида '08:30 AM' или '1:30 PM' в 24-часовой формат 'HH:MM'."""
        cleaned = raw_time.strip().upper()
        for fmt in ("%H:%M", "%I:%M %p", "%I:%M%p"):
            try:
                return datetime.strptime(cleaned, fmt).strftime("%H:%M")
            except ValueError:
                continue
        return "08:30"