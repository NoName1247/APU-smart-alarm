# ==============================================================================
# ПУТЬ: server/app/core/security.py
# НАЗНАЧЕНИЕ: Криптографическая подпись манифестов (HMAC-SHA256), защита от
#             Replay-атак и верификация токенов Cloudflare Access / Telegram
# ==============================================================================
from __future__ import annotations

import hashlib
import hmac
import json
import time
from collections import OrderedDict
from typing import Any

from app.config import Settings
from app.core.exceptions import SignatureVerificationError


class NonceReplayCache:
    """
    Кольцевой In-Memory буфер использованных Nonce за последние 120 секунд.
    Защищает API синхронизации от повторной отправки перехваченных пакетов (Replay Attack).
    Потребление памяти: < 32 КБ (до 512 записей).
    """

    def __init__(self, max_size: int = 512, ttl_seconds: int = 120) -> None:
        self._store: OrderedDict[str, float] = OrderedDict()
        self._max_size = max_size
        self._ttl = ttl_seconds

    def check_and_register(self, nonce: str, now_ts: float) -> bool:
        if not nonce or len(nonce) < 8:
            return False

        # Очистка устаревших nonce
        cutoff = now_ts - self._ttl
        keys_to_delete = [k for k, ts in self._store.items() if ts < cutoff]
        for k in keys_to_delete:
            del self._store[k]

        if nonce in self._store:
            return False

        self._store[nonce] = now_ts
        if len(self._store) > self._max_size:
            self._store.popitem(last=False)
        return True


_nonce_cache = NonceReplayCache()


def canonicalize_json_for_hmac(payload: dict[str, Any]) -> bytes:
    """
    Сериализует словарь в канонический JSON (ключи отсортированы, без пробелов),
    исключая само поле 'hmac_sha256', для детерминированной проверки на Python и Kotlin.
    """
    filtered = {k: v for k, v in payload.items() if k != "hmac_sha256"}
    return json.dumps(filtered, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )


def sign_manifest_dict(manifest_dict: dict[str, Any], secret: str) -> str:
    """Вычисляет HMAC-SHA256 для манифеста расписания будильника."""
    canonical_bytes = canonicalize_json_for_hmac(manifest_dict)
    return hmac.new(
        secret.encode("utf-8"), canonical_bytes, hashlib.sha256
    ).hexdigest()


def verify_manifest_signature(manifest_dict: dict[str, Any], secret: str) -> bool:
    """Проверяет целостность манифеста за константное время."""
    provided_sig = manifest_dict.get("hmac_sha256", "")
    if not provided_sig:
        return False
    expected_sig = sign_manifest_dict(manifest_dict, secret)
    return hmac.compare_digest(provided_sig, expected_sig)


def verify_device_request_headers(
    *,
    settings: Settings,
    http_method: str,
    uri_path: str,
    body_bytes: bytes,
    timestamp_header: str | None,
    nonce_header: str | None,
    signature_header: str | None,
    cf_client_id: str | None,
    cf_client_secret: str | None,
    max_clock_skew_sec: int = 60,
) -> None:
    """
    Двухконтурная проверка входящего запроса от смартфона Nothing Phone (1) или часов TicWatch Pro 5:
    1. Проверка сервисных заголовков Cloudflare Zero-Trust Access (если настроены в .env).
    2. Проверка временной метки, уникальности Nonce и подписи HMAC-SHA256 тела запроса.
    """
    # 1. Проверка Cloudflare Service Token (в production-режиме)
    if settings.env == "production" and settings.cf_access_client_id:
        if not cf_client_id or not cf_client_secret:
            raise SignatureVerificationError("Missing Cloudflare Access Service Token headers")
        if not (
            hmac.compare_digest(cf_client_id, settings.cf_access_client_id)
            and hmac.compare_digest(cf_client_secret, settings.cf_access_client_secret)
        ):
            raise SignatureVerificationError("Invalid Cloudflare Access Service Token")

    # 2. Проверка наличия крипто-заголовков устройства
    if not timestamp_header or not nonce_header or not signature_header:
        raise SignatureVerificationError("Missing X-CS-Timestamp, X-CS-Nonce or X-CS-Signature")

    try:
        req_ts = float(timestamp_header)
    except ValueError as exc:
        raise SignatureVerificationError("Malformed X-CS-Timestamp header") from exc

    now_ts = time.time()
    if abs(now_ts - req_ts) > max_clock_skew_sec:
        raise SignatureVerificationError(
            f"Clock skew too large: delta={abs(now_ts - req_ts):.1f}s > {max_clock_skew_sec}s"
        )

    if not _nonce_cache.check_and_register(nonce_header, now_ts):
        raise SignatureVerificationError("Replay detected: Nonce already used or invalid")

    # Вычисление строки подписи: METHOD:URI:TIMESTAMP:NONCE:SHA256(BODY)
    body_sha256 = hashlib.sha256(body_bytes).hexdigest()
    signing_string = (
        f"{http_method.upper()}:{uri_path}:{timestamp_header}:{nonce_header}:{body_sha256}"
    )
    expected_sig = hmac.new(
        settings.hmac_shared_secret.encode("utf-8"),
        signing_string.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()

    if not hmac.compare_digest(signature_header.lower(), expected_sig.lower()):
        raise SignatureVerificationError("HMAC-SHA256 signature mismatch")


def verify_telegram_webhook_secret(provided_header: str | None, expected_secret: str) -> bool:
    """Константная по времени проверка заголовка X-Telegram-Bot-Api-Secret-Token."""
    if not provided_header:
        return False
    return hmac.compare_digest(provided_header, expected_secret)