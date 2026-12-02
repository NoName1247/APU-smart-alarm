# ==============================================================================
# ПУТЬ: server/app/bot/router.py
# НАЗНАЧЕНИЕ: Обработчик личных команд пользователя в Telegram-боте.
#             Принимает естественный язык ("мне завтра к 9 в Санни Пирамид",
#             "поставь будильник на 7:20"), пересчитывает маршрут и будит телефон.
# ==============================================================================
from __future__ import annotations

import hashlib
import html
import re
import time
import uuid
from dataclasses import dataclass
from datetime import date, datetime, time as dt_time, timedelta
from typing import Any

from aiogram import F, Router
from aiogram.enums import ParseMode
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Message

from app.ai.llm_router import CascadingLLMRouter
from app.ai.prompts import build_telegram_batch_prompt
from app.ai.schemas import TelegramActionItem, TelegramActionType
from app.bot.keyboards import build_quick_alarm_actions_kb
from app.bot.ops_notifier import TelegramOpsNotifier
from app.config import Settings
from app.core.exceptions import TokenExpiredOrMissingError, UpstreamRateLimitOrTimeoutError
from app.db.repositories import ChronoRepository, ScheduleOverrideRow
from app.db.vector_rag import HybridLocationRAG
from app.scrapers.apspace_client import APSpaceTimetableClient
from app.solver.manifest_builder import AlarmManifestBuilder
from app.solver.temporal_math import BackwardChainingSolver
from app.workers.scheduler import DutyCycleOrchestrator


def create_telegram_router(
    *,
    settings: Settings,
    repo: ChronoRepository,
    rag: HybridLocationRAG,
    llm_router: CascadingLLMRouter,
    solver: BackwardChainingSolver,
    manifest_builder: AlarmManifestBuilder,
    ops_notifier: TelegramOpsNotifier,
    apspace_client: APSpaceTimetableClient | None = None,
    teams_orchestrator: DutyCycleOrchestrator | None = None,
) -> Router:
    router = Router(name="chronosentinel_personal_bot")

    # Фильтр безопасности: бот отвечает ТОЛЬКО владельцу (по tg_allowed_user_id)
    router.message.filter(F.from_user.id == settings.tg_allowed_user_id)
    router.callback_query.filter(F.from_user.id == settings.tg_allowed_user_id)

    @router.message(Command("start", "status"))
    async def cmd_status(message: Message) -> None:
        now_myt = datetime.now(settings.tz_info)
        target_d = await _resolve_default_status_date(repo, settings, now_myt)
        views = await _collect_day_views(
            [target_d.isoformat()], repo, settings, solver, manifest_builder
        )
        view = views[0]
        if view.manifest["status"] == "NO_CLASSES_OFF" and not view.classes:
            await message.answer(
                _format_off_range_line(target_d.isoformat(), target_d.isoformat()),
                parse_mode=ParseMode.HTML,
            )
            return

        await message.answer(
            "\n".join(_format_day_card(view, detailed=True)),
            parse_mode=ParseMode.HTML,
            reply_markup=build_quick_alarm_actions_kb(target_d.isoformat()),
        )
        await _save_dialogue_pair(
            repo,
            message.chat.id,
            now_myt,
            message.text or "/status",
            _summarize_views_for_memory([view], [], []),
        )

    @router.message(Command("alarms"))
    async def cmd_alarms(message: Message) -> None:
        now_myt = datetime.now(settings.tz_info)
        dates = [(now_myt.date() + timedelta(days=i)).isoformat() for i in range(7)]
        views = await _collect_day_views(dates, repo, settings, solver, manifest_builder)
        await message.answer("\n".join(_format_multi_day_views(views)), parse_mode=ParseMode.HTML)
        await _save_dialogue_pair(
            repo,
            message.chat.id,
            now_myt,
            message.text or "/alarms",
            _summarize_views_for_memory([], views, []),
        )

    @router.message(Command("timetable", "week"))
    async def cmd_timetable(message: Message) -> None:
        now_myt = datetime.now(settings.tz_info)
        dates = [(now_myt.date() + timedelta(days=i)).isoformat() for i in range(7)]
        views = await _collect_day_views(
            dates, repo, settings, solver, manifest_builder, include_manifest=False
        )
        await message.answer(_format_timetable_views(views), parse_mode=ParseMode.HTML)
        await _save_dialogue_pair(
            repo,
            message.chat.id,
            now_myt,
            message.text or "/timetable",
            _summarize_views_for_memory([], [], views),
        )

    @router.message(Command("sync"))
    async def cmd_sync_apspace(message: Message) -> None:
        if apspace_client is None:
            await message.answer("⚠️ Клиент синхронизации APSpace не подключен.")
            return
        status_msg = await message.answer("🔄 <i>Обновляю расписание из APSpace...</i>", parse_mode=ParseMode.HTML)
        try:
            count = await apspace_client.sync_weekly_timetable()
        except Exception as exc:
            await status_msg.edit_text(
                f"❌ <b>Ошибка синхронизации APSpace:</b>\n<code>{html.escape(str(exc)[:300])}</code>",
                parse_mode=ParseMode.HTML,
            )
            return

        now_myt = datetime.now(settings.tz_info)
        target_d = await _resolve_default_status_date(repo, settings, now_myt)
        plan = await solver.solve_for_date(target_d)
        manifest = await manifest_builder.build_and_persist_manifest(plan)
        if manifest["status"] == "NO_CLASSES_OFF":
            wake_info = f"на {target_d.isoformat()} пар нет (будильник отключен)."
        else:
            tl = manifest["escalation_timeline"]
            wake_info = (
                f"на {target_d.isoformat()} подъем в <code>{tl['t2_watch_haptic_hard_max_iso'][11:16]}</code> "
                f"({html.escape(manifest['event_context']['title'])})."
            )
        await status_msg.edit_text(
            f"✅ <b>Синхронизация завершена!</b> Загружено слотов: <b>{count}</b>\n"
            f"⏰ {wake_info}\n\n"
            f"Отправьте /timetable для просмотра расписания на неделю.",
            parse_mode=ParseMode.HTML,
        )

    @router.message(Command("teams"))
    async def cmd_sync_teams(message: Message) -> None:
        if teams_orchestrator is None:
            await message.answer("⚠️ Парсер MS Teams не подключен.")
            return
        status_msg = await message.answer(
            "🔎 <i>Проверяю каналы MS Teams на наличие переносов и отмен...</i>",
            parse_mode=ParseMode.HTML,
        )
        try:
            report = await teams_orchestrator.run_teams_sync(
                lookback_hours=168,
                recompute_manifest=True,
                dispatch_fcm_on_approved=True,
            )
        except TokenExpiredOrMissingError as exc:
            await status_msg.edit_text(
                f"🔐 <b>Токен MS Teams истек или отсутствует.</b>\n"
                f"Телефон обновит его через PATA (<code>/api/v1/auth/vault-update</code>).\n"
                f"<code>{html.escape(str(exc)[:250])}</code>",
                parse_mode=ParseMode.HTML,
            )
            return
        except Exception as exc:  # noqa: BLE001
            await status_msg.edit_text(
                f"❌ <b>Ошибка опроса MS Teams:</b>\n<code>{html.escape(str(exc)[:300])}</code>",
                parse_mode=ParseMode.HTML,
            )
            return

        st = report.stats
        lines: list[str] = [
            "📡 <b>Проверка MS Teams завершена</b>",
            f"• Каналов проверено: <b>{st.channels_scanned}</b>",
            f"• Сообщений за 7 дней: <b>{st.raw_messages}</b> (новых: <b>{st.new_messages}</b>, триггеров Tier-0: <b>{st.tier0_candidates}</b>)",
        ]
        if report.extracted_overrides:
            lines.append("")
            lines.append("<b>Найдены изменения расписания:</b>")
            for ch_name, sender, ov_status, ov_date, summary in report.extracted_overrides:
                lines.append(
                    f"• <b>[{html.escape(ov_date)}]</b> {html.escape(ch_name)} ({html.escape(sender)}, <code>{html.escape(ov_status)}</code>): "
                    f"{html.escape(summary)}"
                )
        else:
            lines.append("• Новых переносов или отмен на текущие/будущие даты не найдено.")

        await status_msg.edit_text("\n".join(lines), parse_mode=ParseMode.HTML)

    @router.message(F.text)
    async def handle_natural_language_message(message: Message) -> None:
        user_text = (message.text or "").strip()
        if not user_text:
            return

        status_msg = await message.answer("⏳ <i>Анализирую команду и расписание...</i>", parse_mode=ParseMode.HTML)

        now_myt = datetime.now(settings.tz_info)
        day_summaries = await _build_7day_calendar_summaries(repo, settings, now_myt)
        matched_pois = await rag.search_malaysia_poi(user_text, top_k=4)
        recent_dialogue = await _load_recent_dialogue(repo, settings, message.chat.id, now_myt)
        manual_alarms = await _build_manual_alarms_context(repo, settings)

        prompt = build_telegram_batch_prompt(
            raw_text=user_text,
            now_myt=now_myt,
            day_summaries=day_summaries,
            matched_pois=matched_pois,
            recent_dialogue=recent_dialogue,
            manual_alarms=manual_alarms,
        )

        try:
            batch = await llm_router.extract_telegram_batch(prompt)
        except UpstreamRateLimitOrTimeoutError as exc:
            await status_msg.edit_text(
                f"⚠️ <b>Не удалось распознать команду через LLM.</b>\n"
                f"<code>{html.escape(str(exc)[:300])}</code>",
                parse_mode=ParseMode.HTML,
            )
            return

        if all(item.action == TelegramActionType.NO_OP for item in batch.actions):
            await status_msg.edit_text(
                f"ℹ️ <i>{html.escape(batch.reply_summary_ru)}</i>",
                parse_mode=ParseMode.HTML,
            )
            await _save_dialogue_pair(repo, message.chat.id, now_myt, user_text, batch.reply_summary_ru)
            return

        msg_hash = hashlib.sha256(
            f"TG:{message.message_id}:{user_text}".encode("utf-8")
        ).hexdigest()
        has_mutations = any(
            item.action
            not in (
                TelegramActionType.NO_OP,
                TelegramActionType.LIST_ALARMS,
                TelegramActionType.LIST_TIMETABLE,
            )
            for item in batch.actions
        )
        await repo.record_ingested_message(
            idempotency_hash=msg_hash,
            source_type="TELEGRAM",
            channel_or_chat_id=str(message.chat.id),
            raw_sender_id=str(settings.tg_allowed_user_id),
            raw_sender_name="Owner",
            is_verified_lecturer=True,
            raw_content=user_text,
            affects_schedule=has_mutations,
        )

        touched_dates: list[str] = []
        listed_dates: list[str] = []
        timetable_dates: list[str] = []
        notes: list[str] = []
        batch_trip_cleared_dates: set[str] = set()

        for item in batch.actions:
            d_touched, d_listed, item_notes = await _apply_telegram_action(
                item=item,
                now_myt=now_myt,
                msg_hash=msg_hash,
                settings=settings,
                repo=repo,
                rag=rag,
                batch_trip_cleared_dates=batch_trip_cleared_dates,
                timetable_dates=timetable_dates,
            )
            for d_iso in d_touched:
                if d_iso not in touched_dates:
                    touched_dates.append(d_iso)
            for d_iso in d_listed:
                if d_iso not in listed_dates:
                    listed_dates.append(d_iso)
            notes.extend(item_notes)

        updated_views = await _collect_day_views(
            touched_dates,
            repo,
            settings,
            solver,
            manifest_builder,
            dispatch_fcm_push=True,
        )
        if settings.tg_ops_group_id:
            for view in updated_views:
                await ops_notifier.notify_alarm_manifest_updated(view.manifest, "TG_COMMAND")

        pending_list_dates = [d for d in listed_dates if d not in touched_dates]
        listed_views = await _collect_day_views(
            pending_list_dates, repo, settings, solver, manifest_builder
        )
        timetable_views = await _collect_day_views(
            timetable_dates, repo, settings, solver, manifest_builder, include_manifest=False
        )

        text_out, reply_kb = _render_batch_response(
            reply_summary=batch.reply_summary_ru,
            updated_views=updated_views,
            listed_views=listed_views,
            timetable_views=timetable_views,
            notes=notes,
        )
        await status_msg.edit_text(
            text_out,
            parse_mode=ParseMode.HTML,
            reply_markup=reply_kb,
        )
        await _save_dialogue_pair(
            repo,
            message.chat.id,
            now_myt,
            user_text,
            _summarize_views_for_memory(updated_views, listed_views, timetable_views)
            or batch.reply_summary_ru,
        )

    @router.callback_query(F.data.startswith("ovr_approve:"))
    async def cb_approve_override(callback: CallbackQuery) -> None:
        override_id = (callback.data or "").split(":", 1)[1]
        updated = await repo.update_override_approval_status(override_id, "APPROVED")
        if not updated:
            await callback.answer("Запись не найдена", show_alert=True)
            return

        target_d = date.fromisoformat(updated.target_date)
        plan = await solver.solve_for_date(target_d)
        manifest = await manifest_builder.build_and_persist_manifest(plan, dispatch_fcm_push=True)
        tl = manifest["escalation_timeline"]

        if isinstance(callback.message, Message):
            await callback.message.edit_text(
                f"✅ <b>Перенос подтвержден!</b>\n"
                f"Новый подъем на {updated.target_date}: <code>{tl['t2_watch_haptic_hard_max_iso'][11:16]}</code> "
                f"(вибрация с <code>{tl['t1_watch_haptic_soft_start_iso'][11:16]}</code>).",
                parse_mode=ParseMode.HTML,
            )
        await callback.answer("Будильник обновлен!")

    @router.callback_query(F.data.startswith("ovr_reject:"))
    async def cb_reject_override(callback: CallbackQuery) -> None:
        override_id = (callback.data or "").split(":", 1)[1]
        await repo.update_override_approval_status(override_id, "REJECTED")
        if isinstance(callback.message, Message):
            await callback.message.edit_text(
                "❌ <b>Сообщение отклонено.</b> Прежний будильник сохранен без изменений.",
                parse_mode=ParseMode.HTML,
            )
        await callback.answer("Отклонено")

    @router.callback_query(F.data.startswith("recalc:"))
    async def cb_recalculate_day(callback: CallbackQuery) -> None:
        target_iso = (callback.data or "").split(":", 1)[1]
        target_d = date.fromisoformat(target_iso)
        plan = await solver.solve_for_date(target_d)
        manifest = await manifest_builder.build_and_persist_manifest(plan, dispatch_fcm_push=True)
        tl = manifest["escalation_timeline"]
        await callback.answer(
            f"Пересчитано! Подъем: {tl['t2_watch_haptic_hard_max_iso'][11:16]}",
            show_alert=True,
        )

    @router.callback_query(F.data.startswith("disable_day:"))
    async def cb_disable_day(callback: CallbackQuery) -> None:
        target_iso = (callback.data or "").split(":", 1)[1]
        msg_hash = hashlib.sha256(f"DISABLE:{target_iso}:{time.time()}".encode()).hexdigest()
        await repo.record_ingested_message(
            idempotency_hash=msg_hash,
            source_type="TELEGRAM",
            channel_or_chat_id="callback",
            raw_sender_id=str(settings.tg_allowed_user_id),
            raw_sender_name="Owner",
            is_verified_lecturer=True,
            raw_content=f"Disable alarm for {target_iso}",
            affects_schedule=True,
        )
        await _apply_disable_day(
            repo=repo,
            settings=settings,
            target_iso=target_iso,
            msg_hash=msg_hash,
            reason_ru="Отключено вручную пользователем в Telegram",
        )
        plan = await solver.solve_for_date(date.fromisoformat(target_iso))
        await manifest_builder.build_and_persist_manifest(plan, dispatch_fcm_push=True)
        if isinstance(callback.message, Message):
            await callback.message.edit_text(
                f"🔕 <b>Будильник на {target_iso} отключен.</b> На телефон отправлен сигнал отбоя.",
                parse_mode=ParseMode.HTML,
            )
        await callback.answer("Будильник отключен")

    return router


class RecentDialogueMemory:
    """Хранит реплики диалога за последние ttl_sec секунд (по умолчанию 5 минут)."""

    def __init__(self, ttl_sec: int = 300, max_turns: int = 12) -> None:
        self._ttl_sec = ttl_sec
        self._max_turns = max_turns
        self._chats: dict[int, list[tuple[float, str]]] = {}

    def _prune(self, chat_id: int, now_ts: float) -> list[tuple[float, str]]:
        entries = [
            (ts, line)
            for ts, line in self._chats.get(chat_id, [])
            if now_ts - ts <= self._ttl_sec
        ]
        if len(entries) > self._max_turns:
            entries = entries[-self._max_turns :]
        self._chats[chat_id] = entries
        return entries

    def get_recent_lines(self, chat_id: int, now_ts: float) -> list[str]:
        return [line for _, line in self._prune(chat_id, now_ts)]

    def append_turn(self, chat_id: int, now_dt: datetime, role: str, text: str) -> None:
        now_ts = now_dt.timestamp()
        entries = self._prune(chat_id, now_ts)
        compact = " ".join(text.strip().split())[:260]
        if not compact:
            return
        entries.append((now_ts, f"[{now_dt.strftime('%H:%M')}] {role}: {compact}"))
        if len(entries) > self._max_turns:
            entries = entries[-self._max_turns :]
        self._chats[chat_id] = entries


def _summarize_views_for_memory(
    updated_views: list[DayDisplayView],
    listed_views: list[DayDisplayView],
    timetable_views: list[DayDisplayView],
) -> str:
    """Краткая фактологическая сводка ответа с точными ISO-датами для 5-минутной памяти ИИ."""
    parts: list[str] = []
    for v in updated_views:
        m = v.manifest
        if m["status"] == "NO_CLASSES_OFF":
            parts.append(f"{v.date_iso}: будильник выкл")
            continue
        wake = m["escalation_timeline"]["t2_watch_haptic_hard_max_iso"][11:16]
        src = m["event_context"]["source"]
        if src == "CUSTOM_TRIP_TG" and v.custom_trips:
            arr, loc = v.custom_trips[-1]
            parts.append(f"{v.date_iso}: поездка {loc} к {arr} (подъем {wake})")
        else:
            parts.append(f"{v.date_iso}: будильник {wake}")
    if listed_views:
        parts.append(
            "показал будильники (" + ", ".join(v.date_iso for v in listed_views[:4]) + ")"
        )
    if timetable_views:
        parts.append(
            "показал расписание ("
            + ", ".join(v.date_iso for v in timetable_views if v.classes)
            + ")"
        )
    return "; ".join(parts)


async def _load_recent_dialogue(
    repo: ChronoRepository, settings: Settings, chat_id: int, now_myt: datetime
) -> list[str]:
    """Читает реплики диалога за последние 5 минут из SQLite (переживает перезапуски)."""
    rows = await repo.get_recent_tg_dialogue_turns(
        chat_id=chat_id, now_epoch=int(now_myt.timestamp()), ttl_sec=300, limit=12
    )
    lines: list[str] = []
    for ts, role, text in rows:
        stamp = datetime.fromtimestamp(ts, tz=settings.tz_info).strftime("%H:%M")
        lines.append(f"[{stamp}] {role}: {text}")
    return lines


async def _save_dialogue_pair(
    repo: ChronoRepository, chat_id: int, now_myt: datetime, user_text: str, bot_text: str
) -> None:
    ts = int(now_myt.timestamp())
    await repo.append_tg_dialogue_turn(chat_id, "User", user_text, ts)
    if bot_text.strip():
        await repo.append_tg_dialogue_turn(chat_id, "Bot", bot_text, ts)


async def _build_manual_alarms_context(
    repo: ChronoRepository, settings: Settings
) -> list[str]:
    """Формирует список активных ручных будильников/поездок от новейших к старым."""
    rows = await repo.get_active_manual_overrides(limit=10)
    out: list[str] = []
    for ov in rows:
        stamp = datetime.fromtimestamp(ov.created_at, tz=settings.tz_info).strftime("%H:%M:%S")
        t_val = ov.explicit_wake_time_myt or ov.new_event_time_myt or ""
        loc = f" -> {ov.custom_destination_name}" if ov.custom_destination_name else ""
        out.append(
            f"- [created {stamp}] {ov.target_date}: {ov.override_type} {t_val}{loc} ({ov.reasoning_summary_ru})"
        )
    return out


_DAY_NAMES_RU = {1: "Пн", 2: "Вт", 3: "Ср", 4: "Чт", 5: "Пт", 6: "Сб", 7: "Вс"}
_CLASS_OVERRIDE_MAP: dict[TelegramActionType, str] = {
    TelegramActionType.CANCEL_CLASS: "CLASS_CANCELLED",
    TelegramActionType.CONVERT_CLASS_ONLINE: "CLASS_CONVERTED_ONLINE",
    TelegramActionType.RESCHEDULE_CLASS: "CLASS_RESCHEDULED",
}


async def _resolve_default_status_date(
    repo: ChronoRepository, settings: Settings, now_myt: datetime
) -> date:
    """Возвращает сегодня, если еще нет 08:00 или на сегодня стоит предстоящий будильник; иначе завтра."""
    today_iso = now_myt.date().isoformat()
    today_stored = await repo.get_manifest_for_date(today_iso)
    has_upcoming_today = (
        today_stored is not None
        and today_stored.status == "ACTIVE_ALARM"
        and today_stored.t2_wake_hard_epoch > int(now_myt.timestamp())
    )
    if has_upcoming_today or now_myt.hour < 8:
        return now_myt.date()
    return (now_myt + timedelta(days=1)).date()


@dataclass(frozen=True, slots=True)
class DayDisplayView:
    date_iso: str
    manifest: dict[str, Any]
    classes: list[tuple[str, str, str, bool]]
    custom_trips: list[tuple[str, str]]


_SUBJECT_SHORT_MAP: tuple[tuple[str, str], ...] = (
    ("digital communication and collaboration", "Digital Comm"),
    ("personal development and study skills", "Study Skills"),
    ("english for academic purposes", "English"),
    ("mathematics", "Mathematics"),
)
_MODULE_PREFIX_RE = re.compile(r"^[A-Z]{2,4}\d{2,4}(?:-[A-Za-z0-9]+)+\s+")


def _short_subject_name(title: str) -> str:
    """Убирает код предмета и сокращает длинные официальные названия курсов."""
    cleaned = _MODULE_PREFIX_RE.sub("", title.strip()).strip()
    lower = cleaned.lower()
    for needle, short in _SUBJECT_SHORT_MAP:
        if needle in lower:
            return short
    if len(cleaned) <= 22:
        return cleaned
    for sep in (" and ", " for ", " in ", " of "):
        head = cleaned.split(sep, 1)[0].strip()
        if 4 <= len(head) <= 22:
            return head
    return f"{cleaned[:21].rstrip()}…"


def _short_location_name(loc: str) -> str:
    cleaned = loc.replace("(Asia Pacific University)", "").strip()
    if cleaned.lower().startswith("apu campus"):
        return "APU"
    return cleaned or loc


def _shift_hhmm(orig_start: str, orig_end: str, new_start: str) -> str:
    try:
        t_s = datetime.strptime(orig_start, "%H:%M")
        t_e = datetime.strptime(orig_end, "%H:%M")
        t_n = datetime.strptime(new_start, "%H:%M")
        return (t_n + (t_e - t_s)).strftime("%H:%M")
    except ValueError:
        return orig_end


async def _get_effective_day_classes(
    repo: ChronoRepository, settings: Settings, target_d: date
) -> list[tuple[str, str, str, bool]]:
    """Возвращает активные пары на дату с учетом отмен, переносов и онлайн-режима."""
    noon_epoch = int(
        datetime.combine(target_d, dt_time(12, 0), tzinfo=settings.tz_info).timestamp()
    )
    base_slots = await repo.get_timetable_for_day(target_d.isoweekday(), noon_epoch)
    overrides = await repo.get_approved_overrides_for_date(target_d.isoformat())

    cancelled: set[str] = set()
    online: set[str] = set()
    rescheduled: dict[str, str] = {}
    for ov in overrides:
        mod = (ov.target_module or "").strip().upper()
        if ov.override_type == "CLASS_CANCELLED":
            # priority_rank == 95 означает только ручное отключение будильника на день, а не отмену пары
            if ov.priority_rank == 95:
                continue
            if mod:
                cancelled.add(mod)
            elif base_slots:
                cancelled.add(base_slots[0].module_code.upper())
        elif ov.override_type == "CLASS_CONVERTED_ONLINE":
            if mod:
                online.add(mod)
            elif base_slots:
                online.add(base_slots[0].module_code.upper())
        elif ov.override_type == "CLASS_RESCHEDULED" and ov.new_event_time_myt:
            t_mod = mod or (base_slots[0].module_code.upper() if base_slots else "")
            if t_mod and t_mod not in rescheduled:
                rescheduled[t_mod] = ov.new_event_time_myt

    classes: list[tuple[str, str, str, bool]] = []
    for sl in base_slots:
        mod_u = sl.module_code.upper()
        if mod_u in cancelled:
            continue
        start_s = rescheduled.get(mod_u, sl.start_time_myt)
        end_s = (
            _shift_hhmm(sl.start_time_myt, sl.end_time_myt, start_s)
            if mod_u in rescheduled
            else sl.end_time_myt
        )
        is_online = sl.is_online_default or (mod_u in online)
        classes.append((start_s, end_s, _short_subject_name(sl.module_title), is_online))

    classes.sort(key=lambda item: (item[0], item[1]))
    return classes


_MONTHS_RU = {
    1: "янв",
    2: "фев",
    3: "мар",
    4: "апр",
    5: "мая",
    6: "июн",
    7: "июл",
    8: "авг",
    9: "сен",
    10: "окт",
    11: "ноя",
    12: "дек",
}


def _format_human_date(d_iso: str) -> str:
    d = date.fromisoformat(d_iso)
    return f"{_DAY_NAMES_RU[d.isoweekday()]}, {d.day} {_MONTHS_RU[d.month]}"


async def _collect_day_views(
    dates_iso: list[str],
    repo: ChronoRepository,
    settings: Settings,
    solver: BackwardChainingSolver,
    manifest_builder: AlarmManifestBuilder,
    *,
    dispatch_fcm_push: bool = False,
    include_manifest: bool = True,
) -> list[DayDisplayView]:
    views: list[DayDisplayView] = []
    for d_iso in dates_iso:
        target_d = date.fromisoformat(d_iso)
        if include_manifest:
            plan = await solver.solve_for_date(target_d)
            manifest = await manifest_builder.build_and_persist_manifest(
                plan, dispatch_fcm_push=dispatch_fcm_push
            )
        else:
            manifest = {
                "status": "TIMETABLE_ONLY",
                "event_context": {},
                "transit_plan": {},
                "escalation_timeline": {},
            }
        classes = await _get_effective_day_classes(repo, settings, target_d)
        overrides = await repo.get_approved_overrides_for_date(d_iso)
        trips = [
            (
                ov.new_event_time_myt,
                _short_location_name(ov.custom_destination_name or "APU"),
            )
            for ov in overrides
            if ov.override_type == "CUSTOM_TRIP_ARRIVAL" and ov.new_event_time_myt
        ]
        views.append(
            DayDisplayView(
                date_iso=d_iso,
                manifest=manifest,
                classes=classes,
                custom_trips=trips,
            )
        )
    return views


def _format_lessons_with_gaps(
    classes: list[tuple[str, str, str, bool]],
) -> list[str]:
    """Форматирует пары в виде '10:15 - 12:15  Предмет' с выровненным 'gap' между несмежными парами."""
    lines: list[str] = []
    prev_end: str | None = None
    gap_indent = "\u00a0" * 5
    for start_s, end_s, name, is_online in classes:
        if prev_end is not None and prev_end < start_s:
            lines.append(f"<i>{gap_indent}gap</i>")
        tag = " (online)" if is_online else ""
        lines.append(f"<code>{start_s} - {end_s}</code>  {html.escape(name)}{tag}")
        prev_end = max(prev_end, end_s) if prev_end is not None else end_s
    return lines


def _format_off_range_line(start_iso: str, end_iso: str) -> str:
    if start_iso == end_iso:
        return f"🔕 <b>{_format_human_date(start_iso)}</b> — выкл"
    d1 = date.fromisoformat(start_iso)
    d2 = date.fromisoformat(end_iso)
    w1, w2 = _DAY_NAMES_RU[d1.isoweekday()], _DAY_NAMES_RU[d2.isoweekday()]
    if d1.month == d2.month:
        span = f"{d1.day}–{d2.day} {_MONTHS_RU[d1.month]}"
    else:
        span = f"{d1.day} {_MONTHS_RU[d1.month]} – {d2.day} {_MONTHS_RU[d2.month]}"
    return f"🔕 <b>{w1}–{w2}, {span}</b> — выкл"


def _format_timetable_views(views: list[DayDisplayView]) -> str:
    """Форматирует чистое расписание пар без времени подъема и будильников."""
    blocks: list[str] = []
    for v in views:
        if not v.classes and not v.custom_trips:
            continue
        inner = _format_lessons_with_gaps(v.classes)
        for arr_hhmm, loc in v.custom_trips:
            inner.append(f"<code>{arr_hhmm}</code>  {html.escape(loc)}")
        blocks.append(
            f"<b>{_format_human_date(v.date_iso)}</b>\n<blockquote>"
            + "\n".join(inner)
            + "</blockquote>"
        )
    if not blocks:
        if len(views) == 1:
            return f"<b>{_format_human_date(views[0].date_iso)}</b>\n<blockquote>Пар нет</blockquote>"
        return "Пар на ближайшие 7 дней нет."
    return "📅 <b>Расписание</b>\n\n" + "\n\n".join(blocks)


def _format_day_card(view: DayDisplayView, *, detailed: bool = False) -> list[str]:
    """Форматирует карточку дня для будильников: ключевые точки времени и пары в blockquote."""
    d_iso = view.date_iso
    date_title = _format_human_date(d_iso)
    m = view.manifest
    if m["status"] == "NO_CLASSES_OFF" and not view.classes and not view.custom_trips:
        return [_format_off_range_line(d_iso, d_iso)]

    tl = m["escalation_timeline"]
    tp = m["transit_plan"]
    src = m["event_context"]["source"]
    wake_hhmm = tl["t2_watch_haptic_hard_max_iso"][11:16]
    shuttle_iso = tp.get("selected_shuttle_departure_iso")
    leave_hhmm = tl["t4_leave_home_deadline_iso"][11:16]

    inner: list[str] = []
    if detailed:
        if m["status"] == "ACTIVE_ALARM":
            inner.append(f"🔔 Подъем: <code>{wake_hhmm}</code>")
            if src != "MANUAL_TG_IMPERATIVE":
                if shuttle_iso:
                    inner.append(f"🚌 Шаттл: <code>{shuttle_iso[11:16]}</code>")
                if tp["mode"] != "ONLINE_NO_COMMUTE":
                    inner.append(f"🚪 Выход: <code>{leave_hhmm}</code>")
        else:
            inner.append("🔕 Будильник выключен")
        if inner and (view.classes or view.custom_trips):
            inner.append("")
    else:
        points: list[str] = []
        if m["status"] == "ACTIVE_ALARM":
            points.append(f"🔔 <code>{wake_hhmm}</code>")
            if src != "MANUAL_TG_IMPERATIVE":
                if shuttle_iso:
                    points.append(f"🚌 <code>{shuttle_iso[11:16]}</code>")
                elif tp["mode"] != "ONLINE_NO_COMMUTE":
                    points.append(f"🚪 <code>{leave_hhmm}</code>")
        else:
            points.append("🔕 Выкл")
        if points:
            inner.append(" · ".join(points))

    if view.classes:
        inner.extend(_format_lessons_with_gaps(view.classes))
    for arr_hhmm, loc in view.custom_trips:
        inner.append(f"<code>{arr_hhmm}</code>  {html.escape(loc)}")

    return [f"<b>{date_title}</b>\n<blockquote>" + "\n".join(inner) + "</blockquote>"]


def _format_multi_day_views(views: list[DayDisplayView]) -> list[str]:
    """Собирает список дней для будильников, объединяя идущие подряд выключенные дни."""
    blocks: list[str] = []
    off_start: str | None = None
    off_end: str | None = None

    def _flush_off() -> None:
        nonlocal off_start, off_end
        if off_start is not None and off_end is not None:
            blocks.append(_format_off_range_line(off_start, off_end))
            off_start = None
            off_end = None

    for v in views:
        is_off = (
            v.manifest["status"] == "NO_CLASSES_OFF"
            and not v.classes
            and not v.custom_trips
        )
        if is_off:
            if off_start is None:
                off_start = v.date_iso
            off_end = v.date_iso
        else:
            _flush_off()
            blocks.append("\n".join(_format_day_card(v, detailed=False)))
    _flush_off()
    return ["\n\n".join(blocks)] if blocks else ["Нет данных."]


async def _build_7day_calendar_summaries(
    repo: ChronoRepository, settings: Settings, now_myt: datetime
) -> list[str]:
    """Собирает 7-дневную сводку пар, оверрайдов и текущих манифестов для промпта ИИ."""
    summaries: list[str] = []
    today_d = now_myt.date()
    for offset in range(7):
        d = today_d + timedelta(days=offset)
        d_iso = d.isoformat()
        noon_epoch = int(
            datetime.combine(d, dt_time(12, 0), tzinfo=settings.tz_info).timestamp()
        )
        slots = await repo.get_timetable_for_day(d.isoweekday(), noon_epoch)
        overrides = await repo.get_approved_overrides_for_date(d_iso)
        stored = await repo.get_manifest_for_date(d_iso)

        slot_desc = (
            ", ".join(
                f"{s.start_time_myt} {s.module_code}{' [ONLINE]' if s.is_online_default else ''}"
                for s in slots
            )
            if slots
            else "no classes"
        )
        ovr_desc = (
            "; ".join(
                f"{o.override_type}({o.explicit_wake_time_myt or o.new_event_time_myt or o.target_module or 'day'})"
                for o in overrides
            )
            if overrides
            else "none"
        )
        alarm_desc = "not computed"
        if stored is not None:
            if stored.status == "NO_CLASSES_OFF":
                alarm_desc = "OFF"
            else:
                wake_hhmm = datetime.fromtimestamp(
                    stored.t2_wake_hard_epoch, tz=settings.tz_info
                ).strftime("%H:%M")
                alarm_desc = f"ACTIVE wake={wake_hhmm}"

        summaries.append(
            f"- {d_iso} ({d.strftime('%A')} / {_DAY_NAMES_RU[d.isoweekday()]}): "
            f"classes=[{slot_desc}] | overrides=[{ovr_desc}] | alarm=[{alarm_desc}]"
        )
    return summaries


async def _apply_disable_day(
    *,
    repo: ChronoRepository,
    settings: Settings,
    target_iso: str,
    msg_hash: str,
    reason_ru: str,
) -> None:
    """Отключает все будильники и отменяет базовые пары на выбранную дату."""
    await repo.reject_all_overrides_for_date(target_iso)
    target_d = date.fromisoformat(target_iso)
    noon_epoch = int(
        datetime.combine(target_d, dt_time(12, 0), tzinfo=settings.tz_info).timestamp()
    )
    slots = await repo.get_timetable_for_day(target_d.isoweekday(), noon_epoch)
    now_ts = int(time.time())
    for s in slots:
        await repo.insert_schedule_override(
            ScheduleOverrideRow(
                override_id=str(uuid.uuid4()),
                target_date=target_iso,
                source_hash=msg_hash,
                override_type="CLASS_CANCELLED",
                target_module=s.module_code,
                new_event_time_myt=None,
                explicit_wake_time_myt=None,
                custom_destination_name=None,
                dest_lat=None,
                dest_lon=None,
                requires_physical_commute=False,
                priority_rank=95,
                approval_status="APPROVED",
                reasoning_summary_ru=reason_ru,
                created_at=now_ts,
            )
        )


def _resolve_date_time_pairs(
    item: TelegramActionItem, now_myt: datetime, clock_hhmm: str | None
) -> list[tuple[str, str]]:
    """Преобразует относительное смещение или список дат + время HH:MM в пары (date_iso, hhmm)."""
    if item.relative_offset_minutes is not None:
        target_dt = now_myt + timedelta(minutes=item.relative_offset_minutes)
        return [(target_dt.date().isoformat(), target_dt.strftime("%H:%M"))]
    if not clock_hhmm:
        return []
    dates = item.target_dates_iso or [now_myt.date().isoformat()]
    return [(d_iso, clock_hhmm) for d_iso in dates]


async def _apply_telegram_action(
    *,
    item: TelegramActionItem,
    now_myt: datetime,
    msg_hash: str,
    settings: Settings,
    repo: ChronoRepository,
    rag: HybridLocationRAG,
    batch_trip_cleared_dates: set[str],
    timetable_dates: list[str] | None = None,
) -> tuple[list[str], list[str], list[str]]:
    """Применяет одно действие из батча и возвращает (touched_dates, listed_dates, notes)."""
    if item.action == TelegramActionType.NO_OP:
        return [], [], []

    if item.action == TelegramActionType.LIST_TIMETABLE:
        dates = item.target_dates_iso or [
            (now_myt.date() + timedelta(days=i)).isoformat() for i in range(7)
        ]
        if timetable_dates is not None:
            for d_iso in dates:
                if d_iso not in timetable_dates:
                    timetable_dates.append(d_iso)
        return [], [], []

    if item.action == TelegramActionType.LIST_ALARMS:
        dates = item.target_dates_iso or [
            (now_myt.date() + timedelta(days=i)).isoformat() for i in range(7)
        ]
        return [], dates, []

    if item.action == TelegramActionType.DELETE_MANUAL_ALARM:
        if item.delete_last_count is not None:
            removed_dates = await repo.reject_recent_manual_overrides(item.delete_last_count)
            if not removed_dates:
                return [], [], ["Активных ручных будильников не найдено."]
            return removed_dates, [], []
        dates = list(item.target_dates_iso)
        if not dates and item.relative_offset_minutes is not None:
            dates = [(now_myt + timedelta(minutes=item.relative_offset_minutes)).date().isoformat()]
        if not dates:
            dates = [now_myt.date().isoformat()]
        for d_iso in dates:
            await repo.reject_overrides_by_types_for_date(
                d_iso, ("DIRECT_ALARM_SET", "CUSTOM_TRIP_ARRIVAL")
            )
        return dates, [], []

    if item.action == TelegramActionType.DISABLE_DAY_ALARM:
        dates = list(item.target_dates_iso)
        if not dates and item.relative_offset_minutes is not None:
            dates = [(now_myt + timedelta(minutes=item.relative_offset_minutes)).date().isoformat()]
        if not dates:
            return [], [], ["Не указана дата для удаления будильника."]
        for d_iso in dates:
            await _apply_disable_day(
                repo=repo,
                settings=settings,
                target_iso=d_iso,
                msg_hash=msg_hash,
                reason_ru=item.label_ru or "Отключено командой в Telegram",
            )
        return dates, [], []

    if item.action == TelegramActionType.RESTORE_TIMETABLE_DAY:
        dates = item.target_dates_iso or [now_myt.date().isoformat()]
        for d_iso in dates:
            await repo.reject_all_overrides_for_date(d_iso)
        return dates, [], []

    now_ts = int(time.time())

    if item.action == TelegramActionType.SET_DIRECT_ALARM:
        pairs = _resolve_date_time_pairs(item, now_myt, item.explicit_wake_time_hhmm)
        if not pairs:
            return [], [], ["Не удалось определить время прямого будильника."]
        touched: list[str] = []
        for d_iso, hhmm in pairs:
            await repo.reject_overrides_by_types_for_date(d_iso, ("DIRECT_ALARM_SET",))
            await repo.insert_schedule_override(
                ScheduleOverrideRow(
                    override_id=str(uuid.uuid4()),
                    target_date=d_iso,
                    source_hash=msg_hash,
                    override_type="DIRECT_ALARM_SET",
                    target_module=None,
                    new_event_time_myt=None,
                    explicit_wake_time_myt=hhmm,
                    custom_destination_name=None,
                    dest_lat=None,
                    dest_lon=None,
                    requires_physical_commute=False,
                    priority_rank=100,
                    approval_status="APPROVED",
                    reasoning_summary_ru=item.label_ru or f"Будильник на {hhmm}",
                    created_at=now_ts,
                )
            )
            touched.append(d_iso)
        return touched, [], []

    if item.action == TelegramActionType.SET_CUSTOM_TRIP:
        pairs = _resolve_date_time_pairs(
            item, now_myt, item.new_event_start_hhmm or item.explicit_wake_time_hhmm
        )
        if not pairs:
            return [], [], ["Не указано время прибытия для поездки."]
        dest_name = (item.destination_query or "APU Campus").strip()
        dest_lat: float | None = None
        dest_lon: float | None = None
        pois = await rag.search_malaysia_poi(dest_name, top_k=1)
        if pois:
            dest_name = pois[0].canonical_name
            dest_lat = pois[0].latitude
            dest_lon = pois[0].longitude
        touched = []
        for d_iso, arr_hhmm in pairs:
            await repo.reject_overrides_by_types_for_date(d_iso, ("DIRECT_ALARM_SET",))
            if d_iso not in batch_trip_cleared_dates:
                await repo.reject_overrides_by_types_for_date(d_iso, ("CUSTOM_TRIP_ARRIVAL",))
                batch_trip_cleared_dates.add(d_iso)
            await repo.insert_schedule_override(
                ScheduleOverrideRow(
                    override_id=str(uuid.uuid4()),
                    target_date=d_iso,
                    source_hash=msg_hash,
                    override_type="CUSTOM_TRIP_ARRIVAL",
                    target_module=None,
                    new_event_time_myt=arr_hhmm,
                    explicit_wake_time_myt=None,
                    custom_destination_name=dest_name,
                    dest_lat=dest_lat,
                    dest_lon=dest_lon,
                    requires_physical_commute=True,
                    priority_rank=80,
                    approval_status="APPROVED",
                    reasoning_summary_ru=item.label_ru or f"Поездка: {dest_name} к {arr_hhmm}",
                    created_at=now_ts,
                )
            )
            touched.append(d_iso)
        return touched, [], []

    # Изменение конкретной учебной пары (отмена / онлайн / перенос)
    db_override_type = _CLASS_OVERRIDE_MAP.get(item.action)
    if db_override_type:
        dates = item.target_dates_iso or [now_myt.date().isoformat()]
        for d_iso in dates:
            await repo.insert_schedule_override(
                ScheduleOverrideRow(
                    override_id=str(uuid.uuid4()),
                    target_date=d_iso,
                    source_hash=msg_hash,
                    override_type=db_override_type,
                    target_module=item.affected_module_code,
                    new_event_time_myt=item.new_event_start_hhmm,
                    explicit_wake_time_myt=None,
                    custom_destination_name=None,
                    dest_lat=None,
                    dest_lon=None,
                    requires_physical_commute=(db_override_type == "CLASS_RESCHEDULED"),
                    priority_rank=90,
                    approval_status="APPROVED",
                    reasoning_summary_ru=item.label_ru or db_override_type,
                    created_at=now_ts,
                )
            )
        return dates, [], []

    return [], [], [f"Неизвестное действие: {item.action.value}"]


def _render_batch_response(
    *,
    reply_summary: str,
    updated_views: list[DayDisplayView],
    listed_views: list[DayDisplayView],
    timetable_views: list[DayDisplayView] | None = None,
    notes: list[str],
) -> tuple[str, Any]:
    """Собирает краткий HTML-ответ в Telegram и инлайн-клавиатуру."""
    tt_views = timetable_views or []
    if len(updated_views) == 1 and not listed_views and not tt_views and not notes:
        view = updated_views[0]
        if view.manifest["status"] == "NO_CLASSES_OFF" and not view.classes and not view.custom_trips:
            return _format_off_range_line(view.date_iso, view.date_iso), None
        return "\n".join(_format_day_card(view, detailed=True)), build_quick_alarm_actions_kb(
            view.date_iso
        )

    sections: list[str] = []
    if updated_views:
        sections.extend(_format_multi_day_views(updated_views))
    if listed_views:
        sections.extend(_format_multi_day_views(listed_views))
    if tt_views:
        sections.append(_format_timetable_views(tt_views))
    if notes:
        sections.append("\n".join(f"⚠️ {html.escape(note)}" for note in notes))

    text_out = "\n\n".join(s for s in sections if s)
    if not text_out:
        text_out = f"ℹ️ <i>{html.escape(reply_summary or 'Готово.')}</i>"

    active_updated = [
        v.date_iso for v in updated_views if v.manifest["status"] == "ACTIVE_ALARM"
    ]
    kb = build_quick_alarm_actions_kb(active_updated[0]) if len(active_updated) == 1 else None
    return text_out, kb