# ==============================================================================
# ПУТЬ: server/app/core/exceptions.py
# НАЗНАЧЕНИЕ: Доменные исключения серверного ядра
# ==============================================================================
from __future__ import annotations


class ChronoSentinelError(Exception):
    """Базовое исключение системы ChronoSentinel."""


class TokenExpiredOrMissingError(ChronoSentinelError):
    """
    Возникает, когда токен MS Entra ID или тикет APU CAS отсутствует или протух.
    Сигнализирует эндпоинту синхронизации вернуть флаг REFRESH_MS_TOKEN_REQUIRED смартфону.
    """

    def __init__(self, provider_id: str, message: str = "OAuth/CAS token expired") -> None:
        self.provider_id = provider_id
        super().__init__(f"[{provider_id}] {message}")


class UpstreamRateLimitOrTimeoutError(ChronoSentinelError):
    """
    Возникает при таймауте или коде 429/5xx от внешнего провайдера (Gemini, HERE Maps).
    Активирует мгновенное переключение Circuit Breaker на резервный провайдер.
    """


class GuardrailBlockedError(ChronoSentinelError):
    """
    Возникает, когда сообщение из Teams написано студентом (не лектором)
    или сдвигает будильник > 90 минут с низкой уверенностью модели.
    Переводит изменение в режим ожидания ручного подтверждения в Telegram.
    """

    def __init__(self, reason: str, proposed_payload: dict) -> None:
        self.reason = reason
        self.proposed_payload = proposed_payload
        super().__init__(reason)


class SignatureVerificationError(ChronoSentinelError):
    """Ошибка проверки HMAC-SHA256 или заголовков Cloudflare Zero-Trust."""