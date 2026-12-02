# ==============================================================================
# ПУТЬ: server/app/api/middleware.py
# НАЗНАЧЕНИЕ: FastAPI Dependency для криптографической верификации запросов
#             от смартфона Nothing Phone (1) и часов TicWatch Pro 5.
# ==============================================================================
from __future__ import annotations

from fastapi import Depends, HTTPException, Request, status

from app.config import Settings, get_settings
from app.core.exceptions import SignatureVerificationError
from app.core.security import verify_device_request_headers


async def verify_edge_device_signature(
    request: Request,
    settings: Settings = Depends(get_settings),
) -> bytes:
    """
    Проверяет заголовки Cloudflare Access Service Token и подпись HMAC-SHA256
    на всех эндпоинтах /api/v1/sync/* и /api/v1/auth/*.
    """
    body_bytes = await request.body()
    try:
        verify_device_request_headers(
            settings=settings,
            http_method=request.method,
            uri_path=request.url.path,
            body_bytes=body_bytes,
            timestamp_header=request.headers.get("X-CS-Timestamp"),
            nonce_header=request.headers.get("X-CS-Nonce"),
            signature_header=request.headers.get("X-CS-Signature"),
            cf_client_id=request.headers.get("CF-Access-Client-Id"),
            cf_client_secret=request.headers.get("CF-Access-Client-Secret"),
        )
        return body_bytes
    except SignatureVerificationError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=str(exc),
        ) from exc