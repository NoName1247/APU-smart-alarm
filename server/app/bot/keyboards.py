# ==============================================================================
# ПУТЬ: server/app/bot/keyboards.py
# НАЗНАЧЕНИЕ: Инлайн-клавиатуры подтверждения переносов из MS Teams и ручного
#             управления будильником в Telegram.
# ==============================================================================
from __future__ import annotations

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup


def build_override_confirmation_kb(override_id: str) -> InlineKeyboardMarkup:
    """
    Клавиатура подтверждения, когда о переносе/отмене пары написал студент,
    или когда уверенность нейросети < 90%.
    """
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✅ Применить перенос",
                    callback_data=f"ovr_approve:{override_id}",
                ),
                InlineKeyboardButton(
                    text="❌ Игнорировать (Спам)",
                    callback_data=f"ovr_reject:{override_id}",
                ),
            ]
        ]
    )


def build_quick_alarm_actions_kb(target_date_iso: str) -> InlineKeyboardMarkup:
    """Быстрые действия под сводкой установленного будильника."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🔄 Пересчитать маршрут",
                    callback_data=f"recalc:{target_date_iso}",
                ),
                InlineKeyboardButton(
                    text="🔕 Выходной (Отключить)",
                    callback_data=f"disable_day:{target_date_iso}",
                ),
            ]
        ]
    )