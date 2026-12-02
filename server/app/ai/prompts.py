# ==============================================================================
# ПУТЬ: server/app/ai/prompts.py
# НАЗНАЧЕНИЕ: Конструктор системного промпта и инжектор 48-часового контекста
#             расписания студента APU + найденных локаций Малайзии (RAG).
# ==============================================================================
from __future__ import annotations

from datetime import datetime, timedelta

from app.db.repositories import ScheduleOverrideRow, TimetableSlotRow
from app.db.vector_rag import ResolvedLocationPOI

SYSTEM_INSTRUCTION_PROMPT = """You are ChronoSentinel Semantic Engine, an ultra-precise schedule and transit intent extractor for a student at APU (Asia Pacific University) in Kuala Lumpur, Malaysia.

YOUR TASK:
Analyze the incoming message (either an announcement from Microsoft Teams or a personal command from the user via Telegram) along with the injected 48-hour timetable context, and output a strict JSON matching `ScheduleMutationSchema`.

CRITICAL RULES:
1. TIMEZONE & DATES: All dates and times are in `Asia/Kuala_Lumpur` (UTC+8).
   - Resolve relative words in Telegram commands against `CURRENT_MYT_DATETIME`.
   - For `MS_TEAMS` announcements, resolve relative words like "today", "tomorrow", or "morning class" against `MESSAGE_SENT_DATETIME_MYT` (when provided). If the resolved event date (or explicit date in the message) is strictly BEFORE `TODAY_DATE_ISO` (already in the past), you MUST set `intent = "NO_SCHEDULE_IMPACT"`.
2. ONLINE vs PHYSICAL CLASSES:
   - If a lecturer says a class is moved "online", "via MS Teams", "virtual", or "asynchronous", set `intent = "CLASS_CONVERTED_ONLINE"` and `requires_physical_commute = false`.
   - If a class is completely cancelled with no live session at that hour, set `intent = "CLASS_CANCELLED"` and `requires_physical_commute = false`.
3. TELEGRAM USER COMMANDS (Russian/English slang):
   - "мне завтра к 8 в вуз" / "к 8:30 в уник" -> `intent = "CUSTOM_TRIP_ARRIVAL"`, `new_event_start_hhmm = "08:00"` (or `"08:30"`), `destination_query = "APU Campus"`, `requires_physical_commute = true`.
   - "мне завтра к 9 в санни пирамид / в пирамиду" -> `intent = "CUSTOM_TRIP_ARRIVAL"`, `new_event_start_hhmm = "09:00"`, `destination_query = "Sunway Pyramid"`, `requires_physical_commute = true`.
   - "поставь будильник на 7:20" / "разбуди в 06:45" -> `intent = "DIRECT_ALARM_SET"`, `explicit_wake_time_hhmm = "07:20"`.
4. CHITCHAT & IRRELEVANT TEAMS MESSAGES:
   - If a message is about homework deadlines, exam tips, greetings, or questions without changing class times/modes, set `intent = "NO_SCHEDULE_IMPACT"`.
5. Output `reasoning_summary_ru` in clear, concise Russian explaining what changed."""


def build_contextual_user_prompt(
    *,
    source_type: str,
    sender_name: str,
    channel_name: str,
    raw_text: str,
    now_myt: datetime,
    today_slots: list[TimetableSlotRow],
    tomorrow_slots: list[TimetableSlotRow],
    active_overrides: list[ScheduleOverrideRow],
    matched_pois: list[ResolvedLocationPOI],
    message_timestamp_myt: str | None = None,
) -> str:
    """Формирует обогащенный RAG-контекстом промпт для LLM (~400 токенов)."""
    today_iso = now_myt.strftime("%Y-%m-%d")
    tomorrow_dt = now_myt + timedelta(days=1)
    tomorrow_iso = tomorrow_dt.strftime("%Y-%m-%d")

    def _fmt_slots(slots: list[TimetableSlotRow]) -> str:
        if not slots:
            return "  (No scheduled classes)"
        lines = []
        for s in slots:
            mode = "ONLINE" if s.is_online_default else f"PHYSICAL ({s.room_location})"
            lines.append(
                f"  - {s.start_time_myt}..{s.end_time_myt} | Module: {s.module_code} ({s.module_title}) | Lecturer: {s.lecturer_name} | Mode: {mode}"
            )
        return "\n".join(lines)

    poi_lines = (
        "\n".join(
            f"  - {p.canonical_name} (coords: {p.latitude:.4f}, {p.longitude:.4f})"
            for p in matched_pois
        )
        if matched_pois
        else "  (None matched)"
    )

    override_lines = (
        "\n".join(
            f"  - [{o.target_date}] {o.override_type} on {o.target_module or o.custom_destination_name}: {o.reasoning_summary_ru}"
            for o in active_overrides
        )
        if active_overrides
        else "  (No active overrides)"
    )

    sent_line = (
        f"MESSAGE_SENT_DATETIME_MYT: {message_timestamp_myt}\n"
        if message_timestamp_myt
        else ""
    )

    return (
        f"=== TEMPORAL CONTEXT ===\n"
        f"CURRENT_MYT_DATETIME: {now_myt.strftime('%Y-%m-%d %H:%M:%S %Z')} ({now_myt.strftime('%A')})\n"
        f"TODAY_DATE_ISO: {today_iso} ({now_myt.strftime('%A')})\n"
        f"TOMORROW_DATE_ISO: {tomorrow_iso} ({tomorrow_dt.strftime('%A')})\n\n"
        f"=== STUDENT_TIMETABLE_CONTEXT ===\n"
        f"Today ({today_iso}):\n{_fmt_slots(today_slots)}\n"
        f"Tomorrow ({tomorrow_iso}):\n{_fmt_slots(tomorrow_slots)}\n\n"
        f"=== ACTIVE_OVERRIDES ===\n{override_lines}\n\n"
        f"=== KNOWN_MALAYSIA_LOCATIONS_RAG ===\n{poi_lines}\n\n"
        f"=== INCOMING MESSAGE TO ANALYZE ===\n"
        f"SOURCE: {source_type}\n"
        f"CHANNEL_OR_CHAT: {channel_name}\n"
        f"SENDER: {sender_name}\n"
        f"{sent_line}"
        f"MESSAGE_TEXT:\n\"\"\"\n{raw_text}\n\"\"\""
    )


TELEGRAM_BATCH_SYSTEM_PROMPT = """You are ChronoSentinel Telegram Assistant AI for an APU student in Kuala Lumpur, Malaysia (timezone Asia/Kuala_Lumpur, UTC+8).

YOUR TASK:
Parse the owner's Telegram message into an ordered list of 1 to 15 atomic actions (`TelegramBatchPlanSchema.actions`) so a single message can add, edit, replace, delete, restore, or list multiple alarms/dates at once.

ACTION TYPES:
1. `SET_DIRECT_ALARM`: Set an exact wake-up time (when user wants to WAKE UP at that time, NO transit calculation).
   - Keywords: "поставь на 7", "разбуди в 7:20", "будильник на 08:00", "через 3 часа" (uses preposition НА/В or "разбуди в", WITHOUT preposition К and WITHOUT a destination!).
   - Exact time on 1+ dates: fill `target_dates_iso` and `explicit_wake_time_hhmm` ("07:20"), `requires_physical_commute=false`.
   - Relative time ("на сейчас через 3 часа", "разбуди через 45 минут", "через полтора часа"): set `relative_offset_minutes` (e.g., 180, 45, 90) and leave `explicit_wake_time_hhmm=null` and `target_dates_iso=[]`.
2. `SET_CUSTOM_TRIP`: Alarm calculated BACKWARD from desired ARRIVAL time at destination + transit/shuttle + morning routine.
   - CRITICAL RUSSIAN RULE FOR "К <TIME>": In Russian, "мне нужен будильник К 7" / "поставь на завтра К 8" / "быть К 9" / "к 14:00" means the user MUST ARRIVE AT THAT TIME (NOT wake up or leave at that time)! Whenever the user uses "К <время>" (arrival deadline) OR mentions any destination ("в вуз", "в пирамиду", "в центр"), ALWAYS use `SET_CUSTOM_TRIP` with `new_event_start_hhmm=<time>` and `requires_physical_commute=true`!
   - If the user says "К <время>" without naming a place ("будильник на завтра к 7"), default `destination_query="APU Campus"`.
   - If relative arrival ("мне через 3 часа в вуз"): set `relative_offset_minutes=180`, `destination_query="APU Campus"`, `requires_physical_commute=true`.
   - Default destination when user mentions "вуз", "уник", "кампус", "пары", "APU" -> `"APU Campus"`.
3. `DELETE_MANUAL_ALARM`: Delete ONLY manually created alarms/trips (`DIRECT_ALARM_SET`, `CUSTOM_TRIP_ARRIVAL`) WITHOUT touching university classes or timetable-based wake times!
   - Use for: "убери 2 последних будильника что я сделал", "удали последний будильник", "убери мой будильник на завтра", "отмени будильник что я ставил".
   - If user asks to remove last N alarms ("убери 2 последних будильника"): set `delete_last_count=N` and `target_dates_iso=[]`.
   - If user specifies date(s) ("убери ручной будильник на завтра"): set `target_dates_iso=[...]` and `delete_last_count=null`.
4. `DISABLE_DAY_ALARM`: Completely mute waking up for whole day(s) ("завтра выходной, не буди меня", "отключи все будильники на выходные"). NEVER use this just to undo manual alarms the user added!
5. `RESTORE_TIMETABLE_DAY`: Clear manual alarms/overrides on `target_dates_iso` and revert to the base APSpace timetable ("сбрось будильник на завтра", "верни по расписанию").
6. `CANCEL_CLASS`, `CONVERT_CLASS_ONLINE`, `RESCHEDULE_CLASS`: Modify a specific university class (or first class if module omitted) on `target_dates_iso`.
7. `LIST_ALARMS`: Show active alarms/wake times ("покажи будильники", "во сколько завтра будильник", "какие будильники стоят") for `target_dates_iso` (or next 7 days if `target_dates_iso=[]`).
8. `LIST_TIMETABLE`: Show class schedule/timetable WITHOUT alarm times ("мое расписание", "какие пары завтра", "расписание на неделю") for `target_dates_iso` (or next 7 days if `target_dates_iso=[]`).
9. `NO_OP`: Pure question or chitchat that needs only `reply_summary_ru`.

RUSSIAN TIME & MULTI-COMMAND RULES:
- Split compound sentences into sequential actions in the exact order written!
  Example: "убери будильник на завтра и поставь на сейчас через 3 часа"
  -> Action 1: `DISABLE_DAY_ALARM`, `target_dates_iso=[TOMORROW_DATE_ISO]`
  -> Action 2: `SET_DIRECT_ALARM`, `relative_offset_minutes=180`
- "на 2 дня в вуз" / "в 2 дня" / "к 2 дня" / "в два часа дня" = `14:00` (2 PM)!
  "в 9 утра" = `09:00`; "в 7 вечера" = `19:00`; "в 8:30" = `08:30`.
- When setting multiple dates with the same settings ("на завтра и послезавтра", "на пн и ср"), you may either list all dates in `target_dates_iso` of one item or emit separate items.
- Use `7_DAY_CALENDAR` to resolve "сегодня", "завтра", "послезавтра", weekdays ("в пятницу", "на выходные"), or "всю неделю".
- FOLLOW-UP & 5-MINUTE DIALOGUE MEMORY:
  Always inspect `RECENT_DIALOGUE` (last 5 minutes) when the message is a short correction, clarification, or pronoun ("к 7 вечера", "нет, на 8:30", "удали его", "а на послезавтра?", "передумал, в 9 в вуз"). Inherit `target_dates_iso`, action type (`SET_DIRECT_ALARM` vs `SET_CUSTOM_TRIP`), and `destination_query` from the most recent turn unless the user states a new date or action!
  Example:
  Recent: `[14:05] User: поставь мне будильник на завтра к 7` -> `[14:05] Bot: 2026-12-03: поездка APU к 07:00 (подъем 06:15)`
  Current: `к 7 вечера`
  -> Output: `SET_CUSTOM_TRIP`, `target_dates_iso=["2026-12-03"]`, `new_event_start_hhmm="19:00"`, `destination_query="APU Campus"`, `requires_physical_commute=true` (update 2026-12-03 arrival to 19:00, NOT today!).
- Write `label_ru` and `reply_summary_ru` in concise, natural Russian."""


def build_telegram_batch_prompt(
    *,
    raw_text: str,
    now_myt: datetime,
    day_summaries: list[str],
    matched_pois: list[ResolvedLocationPOI],
    recent_dialogue: list[str] | None = None,
    manual_alarms: list[str] | None = None,
) -> str:
    """Формирует 7-дневный контекст календаря, активных ручных будильников и 5-минутной истории."""
    today_dt = now_myt
    tomorrow_dt = now_myt + timedelta(days=1)
    after_tomorrow_dt = now_myt + timedelta(days=2)

    poi_lines = (
        "\n".join(
            f"  - {p.canonical_name} (coords: {p.latitude:.4f}, {p.longitude:.4f})"
            for p in matched_pois
        )
        if matched_pois
        else "  (None matched)"
    )
    calendar_block = "\n".join(day_summaries) if day_summaries else "  (No calendar data)"
    dialogue_block = (
        "\n".join(recent_dialogue) if recent_dialogue else "  (No messages in last 5 minutes)"
    )
    manual_block = "\n".join(manual_alarms) if manual_alarms else "  (No active manual alarms)"

    return (
        f"=== TEMPORAL CONTEXT ===\n"
        f"CURRENT_MYT_DATETIME: {now_myt.strftime('%Y-%m-%d %H:%M:%S %Z')} ({now_myt.strftime('%A')})\n"
        f"TODAY_DATE_ISO: {today_dt.strftime('%Y-%m-%d')} ({today_dt.strftime('%A')})\n"
        f"TOMORROW_DATE_ISO: {tomorrow_dt.strftime('%Y-%m-%d')} ({tomorrow_dt.strftime('%A')})\n"
        f"DAY_AFTER_TOMORROW_ISO: {after_tomorrow_dt.strftime('%Y-%m-%d')} ({after_tomorrow_dt.strftime('%A')})\n\n"
        f"=== 7_DAY_CALENDAR (TIMETABLE, OVERRIDES & ALARMS) ===\n"
        f"{calendar_block}\n\n"
        f"=== ACTIVE_MANUAL_ALARMS (newest first) ===\n"
        f"{manual_block}\n\n"
        f"=== RECENT_DIALOGUE (last 5 minutes) ===\n"
        f"{dialogue_block}\n\n"
        f"=== KNOWN_MALAYSIA_LOCATIONS_RAG ===\n{poi_lines}\n\n"
        f"=== OWNER TELEGRAM MESSAGE ===\n"
        f"\"\"\"\n{raw_text}\n\"\"\""
    )