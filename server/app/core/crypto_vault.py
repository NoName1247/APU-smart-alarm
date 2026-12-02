# ==============================================================================
# ПУТЬ: server/app/core/crypto_vault.py
# НАЗНАЧЕНИЕ: Аппаратно-независимый сейф шифрования AES-256-GCM (At-Rest)
#             для хранения токенов MS Entra ID и тикетов APU CAS в SQLite
# ==============================================================================
from __future__ import annotations

import os
from dataclasses import dataclass

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.core.exceptions import ChronoSentinelError


class VaultDecryptionError(ChronoSentinelError):
    """Ошибка расшифровки токена (неверный мастер-ключ или поврежденные данные)."""


@dataclass(frozen=True, slots=True)
class DecryptedTokenBundle:
    provider_id: str
    access_token: str
    refresh_token: str
    access_expires_at: int
    refresh_expires_at: int


class CryptoTokenVault:
    """
    Шифрует и расшифровывает чувствительные OAuth2/CAS-токены с помощью AES-256-GCM.
    Формат бинарного блоба в БД: [12 байт Nonce (IV)] + [Ciphertext + 16 байт GCM Auth Tag].
    В качестве Associated Data (AAD) передается provider_id ('ms_entra' или 'apu_cas'),
    чтобы токен одного провайдера нельзя было подменить другим на уровне таблиц БД.
    """

    NONCE_BYTE_LENGTH = 12

    def __init__(self, master_key_32_bytes: bytes) -> None:
        if len(master_key_32_bytes) != 32:
            raise ValueError("AES-256-GCM requires an exact 32-byte (256-bit) master key")
        self._aesgcm = AESGCM(master_key_32_bytes)

    def encrypt_token(self, plaintext_token: str, provider_id: str) -> bytes:
        """Шифрует строку токена с криптостойким случайным 96-битным Nonce."""
        if not plaintext_token:
            return b""
        nonce = os.urandom(self.NONCE_BYTE_LENGTH)
        aad = provider_id.encode("utf-8")
        ciphertext_with_tag = self._aesgcm.encrypt(
            nonce, plaintext_token.encode("utf-8"), aad
        )
        return nonce + ciphertext_with_tag

    def decrypt_token(self, encrypted_blob: bytes, provider_id: str) -> str:
        """Расшифровывает бинарный блоб и проверяет тег аутентичности GCM."""
        if not encrypted_blob:
            return ""
        if len(encrypted_blob) < self.NONCE_BYTE_LENGTH + 16:
            raise VaultDecryptionError(f"Encrypted blob for {provider_id} is truncated")

        nonce = encrypted_blob[: self.NONCE_BYTE_LENGTH]
        ciphertext_with_tag = encrypted_blob[self.NONCE_BYTE_LENGTH :]
        aad = provider_id.encode("utf-8")

        try:
            plaintext_bytes = self._aesgcm.decrypt(nonce, ciphertext_with_tag, aad)
            return plaintext_bytes.decode("utf-8")
        except InvalidTag as exc:
            raise VaultDecryptionError(
                f"AES-256-GCM authentication tag verification failed for provider '{provider_id}'"
            ) from exc