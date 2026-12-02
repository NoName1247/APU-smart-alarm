# ==============================================================================
# ПУТЬ: server/app/api/sync_routes.py
# НАЗНАЧЕНИЕ: REST-эндпоинты синхронизации расписаний будильников с телефоном
#             и часами (с поддержкой ETag 304 Not Modified и флага PATA)
# ==============================================================================
from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any

from fastapi import APIRouter, Depends, Header, Request, Response, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from app.api.middleware import verify_edge_device_signature
from app.config import Settings, get_settings


class TelemetryReportPayload(BaseModel):
    target_date: str
    manifest_version: int
    ble_watchdog_rtt_ms: int = Field(default=0)
    watch_battery_pct: int = Field(default=100)
    watch_on_wrist: bool = Field(default=True)
    primary_node_used: str = Field(default="WATCH")
    ack_tapped_at_epoch: int | None = None
    verified_awake_epoch: int | None = None
    pow_steps_counted: int = Field(default=0)
    pow_peak_hr_bpm: int = Field(default=0)
    siren_phase3_triggered: bool = Field(default=False)
    glyph_used: bool = Field(default=False)


class SyncAckPayload(BaseModel):
    target_date: str
    manifest_version: int
    node_state: str = Field(description="PHONE_ACK | WATCH_AND_PHONE_ACK")


sync_router = APIRouter(
    prefix="/api/v1/sync",
    tags=["edge-sync"],
    dependencies=[Depends(verify_edge_device_signature)],
)


@sync_router.get("/manifest")
async def get_latest_alarm_manifest(
    request: Request,
    target_date: str | None = None,
    if_none_match: str | None = Header(default=None, alias="If-None-Match"),
    settings: Settings = Depends(get_settings),
) -> Response:
    """
    Вызывается смартфоном Nothing Phone (1) в окна синхронизации (13:00, 21:00, 05:00 MYT)
    или по экстренному FCM Push.
    Если ETag совпадает — возвращает 304 Not Modified (0 байт тела).
    Если токен MS Teams/APSpace скоро истекает — выставляет заголовок X-CS-PATA-Refresh: true.
    """
    repo = request.app.state.repo
    solver = request.app.state.solver
    manifest_builder = request.app.state.manifest_builder

    now_myt = datetime.now(settings.tz_info)
    if not target_date:
        # До 08:30 утра отдаем сегодняшний будильник, либо если на сегодня стоит активный будущий будильник; иначе — завтрашний
        today_iso = now_myt.date().isoformat()
        today_stored = await repo.get_manifest_for_date(today_iso)
        has_upcoming_today = (
            today_stored is not None
            and today_stored.status == "ACTIVE_ALARM"
            and today_stored.t2_wake_hard_epoch > int(now_myt.timestamp())
        )
        if has_upcoming_today or now_myt.hour < 8 or (now_myt.hour == 8 and now_myt.minute < 30):
            target_date = today_iso
        else:
            target_date = (now_myt + timedelta(days=1)).date().isoformat()

    stored = await repo.get_manifest_for_date(target_date)
    if stored is None:
        from datetime import date as dt_date

        plan = await solver.solve_for_date(dt_date.fromisoformat(target_date))
        await manifest_builder.build_and_persist_manifest(plan)
        stored = await repo.get_manifest_for_date(target_date)

    assert stored is not None
    needs_pata = await repo.check_any_token_needs_pata_refresh(horizon_sec=3600)
    custom_headers = {
        "ETag": stored.etag,
        "X-CS-PATA-Refresh": "true" if needs_pata else "false",
        "X-CS-Manifest-Version": str(stored.version),
    }

    if if_none_match and if_none_match == stored.etag:
        return Response(
            status_code=status.HTTP_304_NOT_MODIFIED,
            headers=custom_headers,
        )

    return JSONResponse(
        status_code=status.HTTP_200_OK,
        content=json.loads(stored.full_manifest_json),
        headers=custom_headers,
    )


@sync_router.post("/ack")
async def acknowledge_manifest_armed(
    payload: SyncAckPayload,
    request: Request,
) -> dict[str, Any]:
    repo = request.app.state.repo
    await repo.mark_manifest_synced(payload.target_date, payload.node_state)
    return {"status": "OK", "synced_date": payload.target_date, "state": payload.node_state}


@sync_router.post("/telemetry")
async def report_morning_telemetry(
    payload: TelemetryReportPayload,
    request: Request,
) -> dict[str, str]:
    repo = request.app.state.repo
    ops_notifier = request.app.state.ops_notifier
    data_dict = payload.model_dump()
    await repo.insert_wakeup_telemetry(data_dict)
    await ops_notifier.notify_hardware_telemetry(data_dict)
    return {"status": "RECORDED"}