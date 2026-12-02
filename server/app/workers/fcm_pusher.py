# ==============================================================================
# ПУТЬ: server/app/workers/fcm_pusher.py
# НАЗНАЧЕНИЕ: Отправка экстренного FCM High-Priority Data Push на смартфон
#             Nothing Phone (1) при ручном изменении будильника через Telegram.
# ==============================================================================
from __future__ import annotations

import base64
import json
import logging
import time
from typing import Any

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from app.config import Settings
from app.scrapers.tls_client import ImpersonatedTLSClient

logger = logging.getLogger("chronosentinel.worker.fcm")


class FCMPusher:
    """
    Отправляет пробуждающий пуш через Firebase Cloud Messaging HTTP v1 API,
    генерируя OAuth2 JWT-токен напрямую через cryptography (без тяжелых SDK).
    """

    OAUTH_TOKEN_URI = "https://oauth2.googleapis.com/token"
    FCM_SCOPE = "https://www.googleapis.com/auth/firebase.messaging"

    def __init__(self, settings: Settings, tls_client: ImpersonatedTLSClient) -> None:
        self._settings = settings
        self._tls = tls_client
        self._cached_bearer: str = ""
        self._bearer_expires_at: float = 0.0

    async def send_high_priority_sync_push(
        self, target_date: str, manifest_version: int
    ) -> bool:
        if (
            not self._settings.fcm_project_id
            or not self._settings.fcm_service_account_json_path.exists()
        ):
            logger.debug("FCM credentials not configured; skipping push (phone will sync on window)")
            return True

        bearer = await self._get_fcm_access_token()
        url = f"https://fcm.googleapis.com/v1/projects/{self._settings.fcm_project_id}/messages:send"
        body = {
            "message": {
                "topic": "chronosentinel_phone_wake",
                "android": {
                    "priority": "HIGH",
                    "ttl": "14400s",
                },
                "data": {
                    "action": "IMMEDIATE_MANIFEST_SYNC",
                    "target_date": target_date,
                    "manifest_version": str(manifest_version),
                    "pushed_at_epoch": str(int(time.time())),
                },
            }
        }
        await self._tls.request_json(
            "POST",
            url,
            headers={"Authorization": f"Bearer {bearer}"},
            json_body=body,
        )
        logger.info(
            "FCM High-Priority Push dispatched for %s (v%d)", target_date, manifest_version
        )
        return True

    async def _get_fcm_access_token(self) -> str:
        now = time.time()
        if self._cached_bearer and now < self._bearer_expires_at - 120:
            return self._cached_bearer

        sa_data: dict[str, Any] = json.loads(
            self._settings.fcm_service_account_json_path.read_text(encoding="utf-8")
        )
        private_key = serialization.load_pem_private_key(
            sa_data["private_key"].encode("utf-8"), password=None
        )
        if not isinstance(private_key, rsa.RSAPrivateKey):
            raise TypeError("FCM service account private_key must be an RSA private key")

        header_b64 = self._b64url(json.dumps({"alg": "RS256", "typ": "JWT"}).encode())
        claims_b64 = self._b64url(
            json.dumps(
                {
                    "iss": sa_data["client_email"],
                    "scope": self.FCM_SCOPE,
                    "aud": self.OAUTH_TOKEN_URI,
                    "iat": int(now),
                    "exp": int(now) + 3600,
                }
            ).encode()
        )
        signing_input = f"{header_b64}.{claims_b64}".encode("ascii")
        signature = private_key.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
        assertion_jwt = f"{header_b64}.{claims_b64}.{self._b64url(signature)}"

        resp = await self._tls.request_json(
            "POST",
            self.OAUTH_TOKEN_URI,
            json_body={
                "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                "assertion": assertion_jwt,
            },
        )
        self._cached_bearer = resp["access_token"]
        self._bearer_expires_at = now + int(resp.get("expires_in", 3600))
        return self._cached_bearer

    @staticmethod
    def _b64url(data: bytes) -> str:
        return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")