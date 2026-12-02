# ==============================================================================
# ПУТЬ: server/app/scrapers/tls_client.py
# НАЗНАЧЕНИЕ: Асинхронный HTTP/2 клиент на базе curl_cffi с мимикрией JA3/JA4
#             отпечатка браузера Chrome 124 и политикой ретраев Full Jitter.
# ==============================================================================
from __future__ import annotations

import asyncio
import logging
import random
from typing import Any

from curl_cffi.requests import AsyncSession, Response

from app.core.exceptions import TokenExpiredOrMissingError, UpstreamRateLimitOrTimeoutError

logger = logging.getLogger("chronosentinel.scraper.tls")


class ImpersonatedTLSClient:
    """
    Выполняет HTTP-запросы к Microsoft Teams CSA, APSpace и Google Maps RPC,
    полностью копируя TLS Handshake (JA3/JA4) и HTTP/2-фреймы настоящего Chrome 124.
    Потребляет ~4 МБ RAM вместо 600 МБ у Headless Chromium.
    """

    DEFAULT_HEADERS = {
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-US,en;q=0.9",
        "Sec-Ch-Ua": '"Chromium";v="124", "Google Chrome";v="124", "Not-A.Brand";v="99"',
        "Sec-Ch-Ua-Mobile": "?0",
        "Sec-Ch-Ua-Platform": '"Windows"',
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0.0.0 Safari/537.36"
        ),
    }

    def __init__(self, timeout_sec: float = 8.0, max_retries: int = 3) -> None:
        self._timeout_sec = timeout_sec
        self._max_retries = max_retries

    async def request_json(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        provider_id_for_auth_error: str = "external_api",
    ) -> Any:
        merged_headers = {**self.DEFAULT_HEADERS, **(headers or {})}
        last_exc: Exception | None = None

        async with AsyncSession(
            impersonate="chrome124", timeout=self._timeout_sec
        ) as session:
            for attempt in range(self._max_retries):
                try:
                    resp: Response = await session.request(
                        method=method.upper(),
                        url=url,
                        headers=merged_headers,
                        params=params,
                        json=json_body,
                    )

                    if resp.status_code in (401, 403):
                        raise TokenExpiredOrMissingError(
                            provider_id_for_auth_error,
                            f"HTTP {resp.status_code} Unauthorized from {url}",
                        )

                    if resp.status_code == 429 or resp.status_code >= 500:
                        raise UpstreamRateLimitOrTimeoutError(
                            f"HTTP {resp.status_code} from {url}"
                        )

                    resp.raise_for_status()
                    return resp.json()

                except TokenExpiredOrMissingError:
                    # Ошибки авторизации не ретраим — сразу передаем сигнал модулю PATA
                    raise
                except Exception as exc:
                    last_exc = exc
                    if attempt + 1 >= self._max_retries:
                        break
                    # Exponential Backoff with Full Jitter: Uniform(0.5, min(15.0, 1.0 * 2^attempt))
                    cap_sleep = min(15.0, 1.0 * (2**attempt))
                    sleep_sec = random.uniform(0.5, max(0.6, cap_sleep))
                    logger.warning(
                        "TLS request to %s failed (attempt %d/%d): %s. Retrying in %.2fs",
                        url,
                        attempt + 1,
                        self._max_retries,
                        exc,
                        sleep_sec,
                    )
                    await asyncio.sleep(sleep_sec)

        raise UpstreamRateLimitOrTimeoutError(
            f"All {self._max_retries} attempts failed for {url}: {last_exc}"
        )

    async def request_text(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
    ) -> str:
        merged_headers = {**self.DEFAULT_HEADERS, **(headers or {})}
        async with AsyncSession(
            impersonate="chrome124", timeout=self._timeout_sec
        ) as session:
            resp: Response = await session.request(
                method=method.upper(),
                url=url,
                headers=merged_headers,
                params=params,
            )
            if resp.status_code == 429 or resp.status_code >= 500:
                raise UpstreamRateLimitOrTimeoutError(f"HTTP {resp.status_code} from {url}")
            resp.raise_for_status()
            return resp.text