# ==============================================================================
# ПУТЬ: server/app/ai/schemas.py
# НАЗНАЧЕНИЕ: Строгие контракты структурированного вывода (Pydantic v2) для LLM.
#             Используются как response_schema в Gemini 2.5 Flash и DeepSeek-V3.
# ==============================================================================
from __future__ import annotations

import re
from enum import Enum
from typing import Optional

from pydantic import BaseModel, Field, field_validator


class IntentType(str, Enum):
    NO_SCHEDULE_IMPACT = "NO_SCHEDULE_IMPACT"         # Обычное сообщение в чате, не влияет на будильник
    CLASS_CANCELLED = "CLASS_CANCELLED"               # Пара отменена лектором
    CLASS_CONVERTED_ONLINE = "CLASS_CONVERTED_ONLINE" # Очная пара переведена в онлайн (MS Teams)
    CLASS_RESCHEDULED = "CLASS_RESCHEDULED"           # Время начала пары перенесено
    CUSTOM_TRIP_ARRIVAL = "CUSTOM_TRIP_ARRIVAL"       # Поездка к определенному времени ("к 9:00 в Sunway Pyramid")
    DIRECT_ALARM_SET = "DIRECT_ALARM_SET"             # Прямая команда ("поставь будильник на 07:20")


TIME_HHMM_REGEX = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")
DATE_ISO_REGEX = re.compile(r"^\d{4}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01])$")


class ScheduleMutationSchema(BaseModel):
    """Структурированный результат семантического анализа сообщения из Teams или Telegram."""

    intent: IntentType = Field(
        description="Классификация намерения и влияния сообщения на расписание будильника."
    )
    target_date_iso: str = Field(
        description="Целевая дата события в формате YYYY-MM-DD (по часовому поясу Asia/Kuala_Lumpur)."
    )
    affected_module_code: Optional[str] = Field(
        default=None,
        description="Точный код предмета из расписания студента (например, CT042-3-2), если применимо.",
    )
    new_event_start_hhmm: Optional[str] = Field(
        default=None,
        description="Новое время начала пары или желаемое время прибытия в точку назначения в формате HH:MM (24ч).",
    )
    explicit_wake_time_hhmm: Optional[str] = Field(
        default=None,
        description="Точное время пробуждения (WakeHard) в формате HH:MM (24ч), только для DIRECT_ALARM_SET.",
    )
    destination_query: Optional[str] = Field(
        default=None,
        description="Нормализованное англоязычное название локации в Малайзии (напр. 'Sunway Pyramid', 'APU Campus').",
    )
    requires_physical_commute: bool = Field(
        default=True,
        description="True, если нужно физически ехать на транспорте; False, если пара переведена в онлайн или отменена.",
    )
    confidence_score: float = Field(
        ge=0.0,
        le=1.0,
        description="Оценка уверенности модели от 0.0 до 1.0.",
    )
    reasoning_summary_ru: str = Field(
        max_length=240,
        description="Краткое и понятное резюме на русском языке для уведомления пользователя в Telegram.",
    )

    @field_validator("target_date_iso")
    @classmethod
    def validate_date_iso(cls, v: str) -> str:
        cleaned = v.strip()
        if not DATE_ISO_REGEX.match(cleaned):
            raise ValueError(f"target_date_iso must match YYYY-MM-DD, got '{v}'")
        return cleaned

    @field_validator("new_event_start_hhmm", "explicit_wake_time_hhmm")
    @classmethod
    def validate_hhmm(cls, v: Optional[str]) -> Optional[str]:
        if v is None or v == "":
            return None
        cleaned = v.strip()
        if len(cleaned) == 4 and cleaned[1] == ":":
            cleaned = f"0{cleaned}"
        if not TIME_HHMM_REGEX.match(cleaned):
            raise ValueError(f"Time must be 24h HH:MM format, got '{v}'")
        return cleaned


class TelegramActionType(str, Enum):
    NO_OP = "NO_OP"                                 # Обычный разговор/вопрос без изменения будильников
    SET_DIRECT_ALARM = "SET_DIRECT_ALARM"           # Прямой будильник на HH:MM или через relative_offset_minutes
    SET_CUSTOM_TRIP = "SET_CUSTOM_TRIP"             # Поездка к HH:MM (или через N минут) в локацию (APU Campus, Sunway и т.д.)
    DELETE_MANUAL_ALARM = "DELETE_MANUAL_ALARM"     # Удалить только ручные будильники/поездки (не трогая пары вуза!)
    DISABLE_DAY_ALARM = "DISABLE_DAY_ALARM"         # Полностью выключить будильник на день (выходной, без подъема)
    RESTORE_TIMETABLE_DAY = "RESTORE_TIMETABLE_DAY" # Сбросить ручные оверрайды и вернуть базовое расписание APU на даты
    CANCEL_CLASS = "CANCEL_CLASS"                   # Отменить конкретную (или первую) пару на дату
    CONVERT_CLASS_ONLINE = "CONVERT_CLASS_ONLINE"   # Перевести пару в онлайн на дату
    RESCHEDULE_CLASS = "RESCHEDULE_CLASS"           # Перенести время начала пары на дату
    LIST_ALARMS = "LIST_ALARMS"                     # Показать будильники на даты / неделю
    LIST_TIMETABLE = "LIST_TIMETABLE"               # Показать расписание пар (без будильников)


class TelegramActionItem(BaseModel):
    """Одно атомарное действие из многосоставной команды пользователя в Telegram."""

    action: TelegramActionType = Field(
        description="Action type for alarm or schedule."
    )
    target_dates_iso: list[str] = Field(
        default_factory=list,
        description="Target dates YYYY-MM-DD (Asia/Kuala_Lumpur). Empty when relative_offset_minutes is set.",
    )
    relative_offset_minutes: Optional[int] = Field(
        default=None,
        description="Minutes from now (e.g. 180 for +3h, 45 for +45m). Overrides target_dates_iso and clock time.",
    )
    explicit_wake_time_hhmm: Optional[str] = Field(
        default=None,
        description="24h HH:MM wake time for SET_DIRECT_ALARM.",
    )
    new_event_start_hhmm: Optional[str] = Field(
        default=None,
        description="24h HH:MM arrival/start time for SET_CUSTOM_TRIP or RESCHEDULE_CLASS.",
    )
    destination_query: Optional[str] = Field(
        default=None,
        description="English destination name (e.g. 'APU Campus', 'Sunway Pyramid') for SET_CUSTOM_TRIP.",
    )
    affected_module_code: Optional[str] = Field(
        default=None,
        description="Module code (e.g. CT042-3-2) for class actions.",
    )
    delete_last_count: Optional[int] = Field(
        default=None,
        description="Number of most recent manual alarms to delete for DELETE_MANUAL_ALARM (e.g. 1 or 2).",
    )
    requires_physical_commute: bool = Field(
        default=True,
        description="True for SET_CUSTOM_TRIP, False otherwise.",
    )
    label_ru: str = Field(
        default="",
        description="Short Russian label for this action.",
    )

    @field_validator("target_dates_iso")
    @classmethod
    def validate_dates_iso(cls, values: list[str]) -> list[str]:
        cleaned_list: list[str] = []
        for raw in values:
            cleaned = raw.strip()
            if not DATE_ISO_REGEX.match(cleaned):
                raise ValueError(f"Each target date must match YYYY-MM-DD, got '{raw}'")
            if cleaned not in cleaned_list:
                cleaned_list.append(cleaned)
        return cleaned_list

    @field_validator("relative_offset_minutes")
    @classmethod
    def validate_offset(cls, v: Optional[int]) -> Optional[int]:
        if v is None:
            return None
        if v < 1 or v > 10080:
            raise ValueError("relative_offset_minutes must be between 1 and 10080")
        return v

    @field_validator("delete_last_count")
    @classmethod
    def validate_delete_count(cls, v: Optional[int]) -> Optional[int]:
        if v is None:
            return None
        if v < 1 or v > 20:
            raise ValueError("delete_last_count must be between 1 and 20")
        return v

    @field_validator("label_ru")
    @classmethod
    def trim_label(cls, v: str) -> str:
        return v.strip()[:160]

    @field_validator("new_event_start_hhmm", "explicit_wake_time_hhmm")
    @classmethod
    def validate_action_hhmm(cls, v: Optional[str]) -> Optional[str]:
        return ScheduleMutationSchema.validate_hhmm(v)


class TelegramBatchPlanSchema(BaseModel):
    """Пакет из 1..N последовательных действий, извлеченных из одного сообщения в Telegram."""

    actions: list[TelegramActionItem] = Field(
        description="Ordered list of 1 to 15 actions to execute sequentially.",
    )
    confidence_score: float = Field(
        description="Confidence score between 0.0 and 1.0.",
    )
    reply_summary_ru: str = Field(
        description="Concise overall summary or answer in Russian.",
    )

    @field_validator("actions")
    @classmethod
    def validate_actions_nonempty(cls, v: list[TelegramActionItem]) -> list[TelegramActionItem]:
        if not v:
            raise ValueError("actions must contain at least 1 item")
        return v[:15]

    @field_validator("confidence_score")
    @classmethod
    def clamp_confidence(cls, v: float) -> float:
        return max(0.0, min(1.0, float(v)))

    @field_validator("reply_summary_ru")
    @classmethod
    def trim_reply(cls, v: str) -> str:
        return v.strip()[:320]