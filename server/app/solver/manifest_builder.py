# ==============================================================================
# ПУТЬ: server/app/solver/manifest_builder.py
# НАЗНАЧЕНИЕ: Сборка финального контракта AlarmScheduleManifest (Модуль 3),
#             подписание HMAC-SHA256 и атомарное сохранение в SQLite WAL.
# ==============================================================================
from __future__ import annotations

import uuid
from typing import Any

from app.config import Settings
from app.core.security import sign_manifest_dict
from app.db.repositories import ChronoRepository
from app.solver.temporal_math import SolvedMorningPlan


class AlarmManifestBuilder:
    """Формирует подписанный манифест будильника для Nothing Phone (1) и TicWatch Pro 5."""

    def __init__(self, settings: Settings, repo: ChronoRepository) -> None:
        self._settings = settings
        self._repo = repo

    async def build_and_persist_manifest(
        self,
        plan: SolvedMorningPlan,
        *,
        dispatch_fcm_push: bool = False,
        tg_alert_message: str | None = None,
    ) -> dict[str, Any]:
        status = "ACTIVE_ALARM" if plan.has_active_alarm else "NO_CLASSES_OFF"

        manifest_dict: dict[str, Any] = {
            "manifest_id": "",
            "version": 1,
            "target_date": plan.target_date_iso,
            "timezone": self._settings.timezone,
            "status": status,
            "event_context": {
                "source": plan.source_tag,
                "title": plan.event_title,
                "location_name": plan.location_name,
                "destination_coords": {
                    "lat": round(plan.dest_lat, 6),
                    "lon": round(plan.dest_lon, 6),
                },
                "event_start_iso": plan.event_start_dt.isoformat(),
            },
            "transit_plan": {
                "mode": plan.transit_mode,
                "selected_shuttle_departure_iso": (
                    plan.selected_shuttle_dt.isoformat()
                    if plan.selected_shuttle_dt
                    else None
                ),
                "next_fallback_shuttle_iso": (
                    plan.next_fallback_shuttle_dt.isoformat()
                    if plan.next_fallback_shuttle_dt
                    else None
                ),
                "transit_duration_sec": plan.transit_duration_sec,
                "traffic_buffer_sec": plan.traffic_buffer_sec,
                "walk_to_stop_sec": plan.walk_to_stop_sec,
                "morning_routine_sec": plan.morning_routine_sec,
            },
            "escalation_timeline": {
                "t0_watchdog_ble_ping_iso": plan.t0_watchdog_dt.isoformat(),
                "t1_watch_haptic_soft_start_iso": plan.t1_wake_soft_dt.isoformat(),
                "t2_watch_haptic_hard_max_iso": plan.t2_wake_hard_dt.isoformat(),
                "t3_phone_root_siren_override_iso": plan.t3_siren_override_dt.isoformat(),
                "t4_leave_home_deadline_iso": plan.t4_leave_home_dt.isoformat(),
                "t5_point_of_no_return_iso": plan.t5_point_of_no_return_dt.isoformat(),
            },
            "haptic_profile": {
                "rem_window_sec": self._settings.rem_window_sec,
                "ramp_duration_sec": self._settings.haptic_ramp_sec,
                "initial_amplitude": 15,
                "final_amplitude": 255,
            },
            "pow_requirements": {
                "post_ack_monitoring_window_sec": self._settings.post_ack_pow_window_sec,
                "min_steps_required": self._settings.min_pow_steps,
                "enable_simple_math_prompt": True,
            },
        }

        # Детерминированная подпись контента для ETag-дедупликации и UUIDv5 manifest_id
        content_sig = sign_manifest_dict(
            manifest_dict, self._settings.hmac_shared_secret
        )
        manifest_id = str(
            uuid.uuid5(
                uuid.NAMESPACE_URL,
                f"chronosentinel:{plan.target_date_iso}:{content_sig}",
            )
        )
        manifest_dict["manifest_id"] = manifest_id
        etag = f'W/"{plan.target_date_iso}-{content_sig[:16]}"'

        persisted_version = await self._repo.save_manifest_with_outbox(
            manifest_id=manifest_id,
            target_date=plan.target_date_iso,
            status=status,
            t0_watchdog_epoch=int(plan.t0_watchdog_dt.timestamp()),
            t1_wake_soft_epoch=int(plan.t1_wake_soft_dt.timestamp()),
            t2_wake_hard_epoch=int(plan.t2_wake_hard_dt.timestamp()),
            t3_siren_override_epoch=int(plan.t3_siren_override_dt.timestamp()),
            t4_leave_home_epoch=int(plan.t4_leave_home_dt.timestamp()),
            t5_point_of_no_return_epoch=int(plan.t5_point_of_no_return_dt.timestamp()),
            manifest_dict=manifest_dict,
            hmac_signature=content_sig,
            etag=etag,
            sign_fn=lambda payload: sign_manifest_dict(
                payload, self._settings.hmac_shared_secret
            ),
            dispatch_fcm_push=dispatch_fcm_push,
            tg_alert_message=tg_alert_message,
        )

        manifest_dict["version"] = persisted_version
        manifest_dict["hmac_sha256"] = sign_manifest_dict(
            manifest_dict, self._settings.hmac_shared_secret
        )
        return manifest_dict