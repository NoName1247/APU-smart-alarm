# ==============================================================================
# ПУТЬ: server/app/api/pata_routes.py
# НАЗНАЧЕНИЕ: Прием обновленных токенов Microsoft Entra ID и тикетов APU CAS,
#             полученных смартфоном Nothing Phone (1) через малайзийский интернет.
# ==============================================================================
from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field

from app.api.middleware import verify_edge_device_signature


class SingleTokenUpdate(BaseModel):
    provider_id: Literal["ms_entra", "apu_cas"]
    access_token: str = Field(..., min_length=10)
    refresh_token: str = Field(default="")
    access_expires_at: int
    refresh_expires_at: int


class PataVaultUpdateRequest(BaseModel):
    tokens: list[SingleTokenUpdate]


pata_router = APIRouter(
    prefix="/api/v1/auth",
    tags=["pata-auth"],
    dependencies=[Depends(verify_edge_device_signature)],
)


@pata_router.post("/vault-update")
async def update_token_vault_from_phone(
    payload: PataVaultUpdateRequest,
    request: Request,
) -> dict[str, int | str]:
    """
    Сохраняет свежие токены MS Teams (CSA/Graph) и APSpace в зашифрованное
    хранилище AES-256-GCM на VPS.
    """
    repo = request.app.state.repo
    client_ip = (
        request.headers.get("CF-Connecting-IP")
        or (request.client.host if request.client else "127.0.0.1")
    )

    updated_count = 0
    for item in payload.tokens:
        await repo.upsert_oauth_tokens(
            provider_id=item.provider_id,
            access_token=item.access_token,
            refresh_token=item.refresh_token,
            access_expires_at=item.access_expires_at,
            refresh_expires_at=item.refresh_expires_at,
            client_ip=client_ip,
        )
        updated_count += 1

    return {"status": "VAULT_UPDATED", "providers_updated": updated_count}