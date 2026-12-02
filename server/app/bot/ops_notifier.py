# ==============================================================================
# ПУТЬ: server/app/bot/ops_notifier.py
# НАЗНАЧЕНИЕ: Отправка структурированных логов, сводок будильников и телеметрии
#             в 4 топика служебной Telegram-группы и в личку пользователя.
# ==============================================================================
from __future__ import annotations

import html
import logging
from typing import Any

from aiogram import Bot
from aiogram.enums import ParseMode
from aiogram.types import InlineKeyboardMarkup

from app.config import Settings

logger = logging.getLogger("chronosentinel.bot.ops")


class TelegramOpsNotifier:
    """
    Бесплатная замена тяжелого стека Grafana/ELK на VPS с 1 ГБ RAM:
    маршрутизирует уведомления по топикам супергруппы (#alarms, #teams, #hardware, #alerts).
    """

    def __init__(self, settings: Settings, bot: Bot) -> None:
        self._settings = settings
        self._bot = bot

    async def send_personal_message(
        self, text: str, reply_markup: InlineKeyboardMarkup | None = None
    ) -> None:
        try:
            await self._bot.send_message(
                chat_id=self._settings.tg_allowed_user_id,
                text=text,
                parse_mode=ParseMode.HTML,
                reply_markup=reply_markup,
            )
        except Exception as exc:
            logger.error("Failed to send personal Telegram message: %s", exc)

    async def notify_alarm_manifest_updated(
        self, manifest: dict[str, Any], window_label: str
    ) -> None:
        ctx = manifest["event_context"]
        tp = manifest["transit_plan"]
        tl = manifest["escalation_timeline"]
        status = manifest["status"]

        if status == "NO_CLASSES_OFF":
            msg = (
                f"🌙 <b>[{html.escape(window_label)}] Будильник на {manifest['target_date']} отключен</b>\n"
                f"Причина: <i>{html.escape(ctx['title'])}</i>"
            )
        else:
            shuttle_str = (
                tp["selected_shuttle_departure_iso"][11:16]
                if tp.get("selected_shuttle_departure_iso")
                else "Не требуется / Городской маршрут"
            )
            transit_min = tp["transit_duration_sec"] // 60
            buffer_min = tp["traffic_buffer_sec"] // 60
            msg = (
                f"⏰ <b>[{html.escape(window_label)}] Расписание будильника на {manifest['target_date']} (v{manifest['version']})</b>\n\n"
                f"📌 <b>Событие:</b> {html.escape(ctx['title'])}\n"
                f"📍 <b>Локация:</b> {html.escape(ctx['location_name'])}\n"
                f"🏁 <b>Начало / Прибытие:</b> <code>{ctx['event_start_iso'][11:16]}</code>\n"
                f"🚌 <b>Режим маршрута:</b> <code>{tp['mode']}</code> (Шаттл: <b>{shuttle_str}</b>, в пути ~{transit_min}+{buffer_min} мин)\n\n"
                f"<b>Матрица утренних фаз:</b>\n"
                f"• <code>{tl['t0_watchdog_ble_ping_iso'][11:16]}</code> — Пинг часов TicWatch 5 (T-5m)\n"
                f"• <code>{tl['t1_watch_haptic_soft_start_iso'][11:16]}</code> — Старт плавной вибрации (Фаза 1)\n"
                f"• <code>{tl['t2_watch_haptic_hard_max_iso'][11:16]}</code> — <b>Подъем (WakeHard)</b> + 5 мин на 15 шагов\n"
                f"• <code>{tl['t3_phone_root_siren_override_iso'][11:16]}</code> — Страховка Nothing Phone (1) (Фаза 3)\n"
                f"• <code>{tl['t4_leave_home_deadline_iso'][11:16]}</code> — 🚪 <b>Выход из дома</b>"
            )

        await self._send_to_ops_topic(self._settings.tg_topic_alarms_id, msg)

    async def notify_teams_extraction(
        self, sender: str, channel: str, raw_text: str, summary_ru: str, status: str
    ) -> None:
        msg = (
            f"📡 <b>MS Teams Триггер ({html.escape(status)})</b>\n"
            f"<b>Канал:</b> {html.escape(channel)}\n"
            f"<b>Автор:</b> {html.escape(sender)}\n"
            f"<b>Вердикт ИИ:</b> {html.escape(summary_ru)}\n\n"
            f"<i>«{html.escape(raw_text[:350])}»</i>"
        )
        await self._send_to_ops_topic(self._settings.tg_topic_teams_id, msg)

    async def notify_hardware_telemetry(self, telemetry: dict[str, Any]) -> None:
        on_wrist_icon = "✅ На руке" if telemetry.get("watch_on_wrist") else "⚠️ Сняты с руки"
        siren_icon = "🚨 ВКЛЮЧАЛАСЬ" if telemetry.get("siren_phase3_triggered") else "🟢 Не потребовалась"
        msg = (
            f"⌚ <b>Утренняя телеметрия ({telemetry.get('target_date')})</b>\n"
            f"• <b>Основной узел:</b> <code>{telemetry.get('primary_node_used')}</code>\n"
            f"• <b>BLE пинг T-5m:</b> <code>{telemetry.get('ble_watchdog_rtt_ms')} мс</code>\n"
            f"• <b>Заряд TicWatch Pro 5:</b> <code>{telemetry.get('watch_battery_pct')}%</code> ({on_wrist_icon})\n"
            f"• <b>Пройдено шагов (PoW):</b> <code>{telemetry.get('pow_steps_counted')} шагов</code> (Пульс: {telemetry.get('pow_peak_hr_bpm')} bpm)\n"
            f"• <b>Сирена Nothing Phone (1):</b> {siren_icon}"
        )
        await self._send_to_ops_topic(self._settings.tg_topic_hardware_id, msg)

    async def notify_alert_or_dlq(self, title: str, details: str) -> None:
        msg = f"🚨 <b>ALERT: {title}</b>\n<code>{details[:600]}</code>"
        await self._send_to_ops_topic(self._settings.tg_topic_alerts_id, msg)

    async def _send_to_ops_topic(self, topic_id: int, html_text: str) -> None:
        chat_id = self._settings.tg_ops_group_id or self._settings.tg_allowed_user_id
        kwargs: dict[str, Any] = {
            "chat_id": chat_id,
            "text": html_text,
            "parse_mode": ParseMode.HTML,
        }
        if self._settings.tg_ops_group_id and topic_id > 0:
            kwargs["message_thread_id"] = topic_id
        try:
            await self._bot.send_message(**kwargs)
        except Exception as exc:
            logger.warning("Failed to send message to ops topic %d: %s", topic_id, exc)