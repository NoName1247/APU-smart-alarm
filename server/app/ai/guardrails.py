# ==============================================================================
# ПУТЬ: server/app/ai/guardrails.py
# НАЗНАЧЕНИЕ: Защитные рельсы (AI Safety & Temporal Guardrails).
#             Предотвращает ложное отключение будильника из-за шуток одногруппников
#             в MS Teams или галлюцинаций модели при низкой уверенности.
# ==============================================================================
from __future__ import annotations

from dataclasses import dataclass

from app.ai.schemas import IntentType, ScheduleMutationSchema


@dataclass(frozen=True, slots=True)
class GuardrailVerdict:
    approval_status: str  # 'APPROVED' | 'PENDING_CONFIRMATION' | 'IGNORED'
    requires_user_confirmation_in_tg: bool
    warning_reason_ru: str | None


def evaluate_mutation_guardrails(
    *,
    mutation: ScheduleMutationSchema,
    source_type: str,
    is_verified_lecturer: bool,
    sender_name: str,
) -> GuardrailVerdict:
    """
    Проверяет безопасность применения извлеченного изменения расписания:
    1. Если intent == NO_SCHEDULE_IMPACT -> IGNORED.
    2. Если источник == TELEGRAM (лично владелец бота) -> всегда APPROVED.
    3. Если источник == MS_TEAMS, но автор НЕ верифицированный преподаватель ->
       блокируем автоматическую отмену/перенос и переводим в PENDING_CONFIRMATION.
    4. Если уверенность модели < 0.90 при полной отмене пары (CLASS_CANCELLED) ->
       переводим в PENDING_CONFIRMATION (спрашиваем в Telegram кнопкой в 1 клик).
    """
    if mutation.intent == IntentType.NO_SCHEDULE_IMPACT:
        return GuardrailVerdict(
            approval_status="IGNORED",
            requires_user_confirmation_in_tg=False,
            warning_reason_ru=None,
        )

    # Команды самого пользователя из его личного Telegram-бота имеют наивысший приоритет
    if source_type == "TELEGRAM":
        return GuardrailVerdict(
            approval_status="APPROVED",
            requires_user_confirmation_in_tg=False,
            warning_reason_ru=None,
        )

    # Защита от Indirect Prompt Injection и фейковых отмен от студентов в MS Teams
    if not is_verified_lecturer:
        return GuardrailVerdict(
            approval_status="PENDING_CONFIRMATION",
            requires_user_confirmation_in_tg=True,
            warning_reason_ru=(
                f"⚠️ Сообщение в MS Teams написал не верифицированный лектор, "
                f"а пользователь «{sender_name}». Автоматическая отмена будильника заблокирована."
            ),
        )

    # Темпоральный предохранитель при низкой уверенности модели на отмену/онлайн
    if (
        mutation.intent in (IntentType.CLASS_CANCELLED, IntentType.CLASS_CONVERTED_ONLINE)
        and mutation.confidence_score < 0.90
    ):
        return GuardrailVerdict(
            approval_status="PENDING_CONFIRMATION",
            requires_user_confirmation_in_tg=True,
            warning_reason_ru=(
                f"⚠️ Уверенность ИИ в отмене/онлайн-переводе пары составляет "
                f"{mutation.confidence_score * 100:.0f}% (< 90%). Подтвердите сдвиг будильника."
            ),
        )

    return GuardrailVerdict(
        approval_status="APPROVED",
        requires_user_confirmation_in_tg=False,
        warning_reason_ru=None,
    )