# ==============================================================================
# ПУТЬ: server/app/config.py
# НАЗНАЧЕНИЕ: Строгая конфигурация приложения и констант солвера через Pydantic
# ==============================================================================
from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_prefix="CS_",
        env_file_encoding="utf-8",
        extra="ignore",
        frozen=True,
    )

    # Общие параметры среды
    env: Literal["development", "production", "testing"] = "production"
    timezone: str = "Asia/Kuala_Lumpur"
    sqlite_db_path: Path = Path("/var/lib/chronosentinel/chronosentinel.db")
    unix_socket_path: Path = Path("/run/chronosentinel/uvicorn.sock")

    # Криптография и защита периметра
    vault_master_key_file: Path = Path(
        "/run/credentials/chronosentinel.service/vault_master_key"
    )
    vault_fallback_hex_key: str = Field(
        default="0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
        min_length=64,
        max_length=64,
    )
    hmac_shared_secret: str = Field(..., min_length=32)
    cf_access_client_id: str = Field(default="")
    cf_access_client_secret: str = Field(default="")

    # Параметры студента APU Malaysia и гео-координаты
    apu_intake_code: str = Field(..., min_length=4)
    apu_group_id: str = Field(default="")   # Например "G6" — фильтр GROUPING в APSpace JSON
    verified_lecturer_aad_ids: list[str] = Field(default_factory=list)
    teams_watched_channels: list[str] = Field(default_factory=list)
    home_lat: float = Field(default=3.058100, ge=-90.0, le=90.0)
    home_lon: float = Field(default=101.688900, ge=-180.0, le=180.0)
    apu_campus_lat: float = Field(default=3.055400, ge=-90.0, le=90.0)
    apu_campus_lon: float = Field(default=101.700500, ge=-180.0, le=180.0)
    default_shuttle_route: str = "DIVO_TO_APU"

    # Временные константы солвера (в секундах)
    morning_routine_sec: int = Field(default=900, ge=180, le=7200)       # 15 мин на сборы
    walk_to_stop_sec: int = Field(default=420, ge=0, le=3600)            # 7 мин до остановки
    stop_safety_margin_sec: int = Field(default=180, ge=60, le=1800)     # 3 мин запас на остановке
    campus_indoor_walk_sec: int = Field(default=300, ge=60, le=1800)     # 5 мин внутри кампуса/ТЦ
    haptic_ramp_sec: int = Field(default=600, ge=180, le=1800)           # 10 мин плавной вибрации
    rem_window_sec: int = Field(default=900, ge=300, le=2400)            # 15 мин окно легкого сна
    watchdog_lead_sec: int = Field(default=300, ge=120, le=900)          # 5 мин до вибрации (T-5m пинг)
    post_ack_pow_window_sec: int = Field(default=300, ge=120, le=900)    # 5 мин контроль шагов после кнопки
    min_pow_steps: int = Field(default=15, ge=5, le=100)                 # 15 шагов для подтверждения подъема

    # ИИ и Карты
    gemini_api_key: str = Field(...)
    gemini_model: str = "gemini-3.6-flash"
    deepseek_api_key: str = Field(default="")
    deepseek_base_url: str = "https://api.deepseek.com/v1"
    deepseek_model: str = "deepseek-chat"
    here_routing_api_key: str = Field(...)

    # Telegram Bot и Топики мониторинга
    tg_bot_token: str = Field(...)
    tg_webhook_secret: str = Field(..., min_length=16)
    tg_allowed_user_id: int = Field(...)
    tg_ops_group_id: int = Field(default=0)
    tg_topic_alarms_id: int = Field(default=0)
    tg_topic_teams_id: int = Field(default=0)
    tg_topic_hardware_id: int = Field(default=0)
    tg_topic_alerts_id: int = Field(default=0)

    # Firebase Cloud Messaging (FCM)
    fcm_project_id: str = Field(default="")
    fcm_service_account_json_path: Path = Path(
        "/etc/chronosentinel/fcm_service_account.json"
    )

    @property
    def tz_info(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    @field_validator("timezone")
    @classmethod
    def validate_timezone(cls, v: str) -> str:
        ZoneInfo(v)
        return v

    def load_vault_master_key_bytes(self) -> bytes:
        """
        Читает 32-байтный ключ AES-256-GCM из tmpfs (systemd-creds).
        Если запущено локально в dev/test режиме без systemd — использует hex-фоллбэк.
        """
        if self.vault_master_key_file.exists() and os.access(
            self.vault_master_key_file, os.R_OK
        ):
            raw = self.vault_master_key_file.read_bytes().strip()
            if len(raw) == 32:
                return raw
            if len(raw) == 64:
                return bytes.fromhex(raw.decode("ascii"))
        return bytes.fromhex(self.vault_fallback_hex_key)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]