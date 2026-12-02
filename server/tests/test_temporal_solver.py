"""Автотесты солвера расписаний, криптографии манифестов, RAG и REST API."""
from __future__ import annotations

import hashlib
import hmac
import json
import time
import uuid
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from google.genai import errors as genai_errors

from app.ai.llm_router import CascadingLLMRouter
from app.ai.schemas import IntentType
from app.config import Settings, get_settings
from app.core.crypto_vault import CryptoTokenVault
from app.core.security import verify_manifest_signature
from app.db.engine import SQLiteSWMREngine
from app.db.repositories import ChronoRepository, ScheduleOverrideRow, TimetableSlotRow
from app.db.vector_rag import HybridLocationRAG
from app.main import app
from app.scrapers.apspace_client import APSpaceTimetableClient
from app.scrapers.ms_teams_csa import MSTeamsCSAScraper
from app.scrapers.tls_client import ImpersonatedTLSClient
from app.solver.manifest_builder import AlarmManifestBuilder
from app.solver.routing_client import MalaysiaRoutingClient
from app.solver.temporal_math import BackwardChainingSolver


def _make_test_settings(db_path: Path) -> Settings:
    return Settings(
        _env_file=None,  # type: ignore[call-arg]
        env="testing",
        timezone="Asia/Kuala_Lumpur",
        sqlite_db_path=db_path,
        unix_socket_path=db_path.parent / "uvicorn.sock",
        hmac_shared_secret="test_hmac_shared_secret_at_least_32_characters_long",
        apu_intake_code="UC2F2502CS(DA)",
        morning_routine_sec=900,
        walk_to_stop_sec=420,
        stop_safety_margin_sec=180,
        campus_indoor_walk_sec=300,
        haptic_ramp_sec=600,
        watchdog_lead_sec=300,
        post_ack_pow_window_sec=300,
        gemini_api_key="test-gemini-key",
        here_routing_api_key="test-here-key",
        tg_bot_token="1234567890:AAFakePlaceholderTokenForTesting0000",
        tg_webhook_secret="test_tg_webhook_secret_123456",
        tg_allowed_user_id=123456789,
    )


async def _init_repo_stack(tmp_path: Path):
    settings = _make_test_settings(tmp_path / "test.db")
    vault = CryptoTokenVault(settings.load_vault_master_key_bytes())
    engine = SQLiteSWMREngine(settings.sqlite_db_path, reader_pool_size=2)
    await engine.initialize()
    repo = ChronoRepository(engine, vault)
    rag = HybridLocationRAG(engine)
    routing = MalaysiaRoutingClient(settings, repo, ImpersonatedTLSClient())
    solver = BackwardChainingSolver(settings, repo, routing, rag)
    builder = AlarmManifestBuilder(settings, repo)
    return settings, engine, repo, rag, solver, builder


@pytest.mark.asyncio
async def test_shuttle_quantization_0830_class(tmp_path: Path) -> None:
    """Проверяет эталонный расчет из concept.md: пара 08:30 -> шаттл 07:45 -> подъем 07:20."""
    settings, engine, repo, _, solver, _ = await _init_repo_stack(tmp_path)
    try:
        target_d = date(2026, 11, 12)  # Четверг (MON_THU)
        noon_epoch = int(datetime(2026, 11, 12, 12, 0, tzinfo=settings.tz_info).timestamp())
        slot = TimetableSlotRow(
            slot_id="slot_0830",
            intake_code="UC2F2502CS(DA)",
            module_code="CT042-3-2",
            module_title="Distributed Systems",
            lecturer_name="Dr. Test",
            day_of_week=target_d.isoweekday(),
            start_time_myt="08:30",
            end_time_myt="10:30",
            room_location="Block B L4",
            is_online_default=False,
        )
        await repo.replace_base_timetable_slots(
            [slot], noon_epoch - 86400, noon_epoch + 86400
        )

        plan = await solver.solve_for_date(target_d)
        assert plan.has_active_alarm is True
        assert plan.transit_mode == "QUANTIZED_SHUTTLE"
        assert plan.selected_shuttle_dt is not None
        assert plan.selected_shuttle_dt.strftime("%H:%M") == "07:45"
        assert plan.t4_leave_home_dt.strftime("%H:%M") == "07:35"
        assert plan.t2_wake_hard_dt.strftime("%H:%M") == "07:20"
        assert plan.t1_wake_soft_dt.strftime("%H:%M") == "07:10"
        assert plan.t0_watchdog_dt.strftime("%H:%M") == "07:05"
        assert plan.t3_siren_override_dt.strftime("%H:%M") == "07:25"
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_online_class_and_cancellation_and_manual_disable(tmp_path: Path) -> None:
    """Проверяет перевод в онлайн, прямое задание будильника и кнопку отключения дня."""
    settings, engine, repo, _, solver, _ = await _init_repo_stack(tmp_path)
    try:
        target_d = date(2026, 11, 12)
        target_iso = target_d.isoformat()
        noon_epoch = int(datetime(2026, 11, 12, 12, 0, tzinfo=settings.tz_info).timestamp())
        await repo.replace_base_timetable_slots(
            [
                TimetableSlotRow(
                    slot_id="slot_online",
                    intake_code="UC2F2502CS(DA)",
                    module_code="CT099",
                    module_title="Cloud Security",
                    lecturer_name="Lecturer",
                    day_of_week=target_d.isoweekday(),
                    start_time_myt="09:00",
                    end_time_myt="11:00",
                    room_location="Teams Online",
                    is_online_default=True,
                )
            ],
            noon_epoch - 86400,
            noon_epoch + 86400,
        )

        online_plan = await solver.solve_for_date(target_d)
        assert online_plan.transit_mode == "ONLINE_NO_COMMUTE"
        assert online_plan.t4_leave_home_dt.strftime("%H:%M") == "08:55"
        assert online_plan.t2_wake_hard_dt.strftime("%H:%M") == "08:40"

        # Прямой будильник из Telegram имеет высший приоритет
        await repo.record_ingested_message(
            idempotency_hash="hash_tg_direct",
            source_type="TELEGRAM",
            channel_or_chat_id="123",
            raw_sender_id="123",
            raw_sender_name="Owner",
            is_verified_lecturer=True,
            raw_content="Поставь будильник на 06:30",
            affects_schedule=True,
        )
        await repo.insert_schedule_override(
            ScheduleOverrideRow(
                override_id="ovr_direct",
                target_date=target_iso,
                source_hash="hash_tg_direct",
                override_type="DIRECT_ALARM_SET",
                target_module=None,
                new_event_time_myt=None,
                explicit_wake_time_myt="06:30",
                custom_destination_name=None,
                dest_lat=None,
                dest_lon=None,
                requires_physical_commute=False,
                priority_rank=100,
                approval_status="APPROVED",
                reasoning_summary_ru="Будильник на 06:30",
                created_at=int(time.time()),
            )
        )
        direct_plan = await solver.solve_for_date(target_d)
        assert direct_plan.transit_mode == "DIRECT_MANUAL"
        assert direct_plan.t2_wake_hard_dt.strftime("%H:%M") == "06:30"

        # Полное отключение дня должно отключать и ручной будильник, и пары
        await repo.reject_overrides_by_types_for_date(
            target_iso, ("DIRECT_ALARM_SET", "CUSTOM_TRIP_ARRIVAL")
        )
        await repo.insert_schedule_override(
            ScheduleOverrideRow(
                override_id="ovr_cancel",
                target_date=target_iso,
                source_hash="hash_tg_direct",
                override_type="CLASS_CANCELLED",
                target_module="CT099",
                new_event_time_myt=None,
                explicit_wake_time_myt=None,
                custom_destination_name=None,
                dest_lat=None,
                dest_lon=None,
                requires_physical_commute=False,
                priority_rank=95,
                approval_status="APPROVED",
                reasoning_summary_ru="Отключено",
                created_at=int(time.time()),
            )
        )
        off_plan = await solver.solve_for_date(target_d)
        assert off_plan.has_active_alarm is False
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_manifest_etag_dedup_and_valid_hmac_across_versions(tmp_path: Path) -> None:
    """Проверяет, что ETag дедуплицирует одинаковые планы, а при v2 подпись в БД валидна."""
    settings, engine, repo, _, solver, builder = await _init_repo_stack(tmp_path)
    try:
        target_d = date(2026, 11, 15)  # Воскресенье -> NO_CLASSES_OFF
        plan1 = await solver.solve_for_date(target_d)
        m1 = await builder.build_and_persist_manifest(plan1)
        m1_repeat = await builder.build_and_persist_manifest(plan1)
        assert m1["version"] == 1
        assert m1_repeat["version"] == 1
        assert m1["manifest_id"] == m1_repeat["manifest_id"]

        stored_v1 = await repo.get_manifest_for_date(target_d.isoformat())
        assert stored_v1 is not None
        assert verify_manifest_signature(
            json.loads(stored_v1.full_manifest_json), settings.hmac_shared_secret
        )

        # Меняем расписание -> должна появиться v2 с валидной подписью внутри full_manifest_json
        await repo.record_ingested_message(
            idempotency_hash="hash_v2",
            source_type="TELEGRAM",
            channel_or_chat_id="1",
            raw_sender_id="1",
            raw_sender_name="Owner",
            is_verified_lecturer=True,
            raw_content="07:00",
            affects_schedule=True,
        )
        await repo.insert_schedule_override(
            ScheduleOverrideRow(
                override_id="ovr_v2",
                target_date=target_d.isoformat(),
                source_hash="hash_v2",
                override_type="DIRECT_ALARM_SET",
                target_module=None,
                new_event_time_myt=None,
                explicit_wake_time_myt="07:00",
                custom_destination_name=None,
                dest_lat=None,
                dest_lon=None,
                requires_physical_commute=False,
                priority_rank=100,
                approval_status="APPROVED",
                reasoning_summary_ru="Подъем 07:00",
                created_at=int(time.time()),
            )
        )
        plan2 = await solver.solve_for_date(target_d)
        m2 = await builder.build_and_persist_manifest(plan2)
        assert m2["version"] == 2

        stored_v2 = await repo.get_manifest_for_date(target_d.isoformat())
        assert stored_v2 is not None
        assert stored_v2.version == 2
        stored_json_v2 = json.loads(stored_v2.full_manifest_json)
        assert stored_json_v2["version"] == 2
        assert verify_manifest_signature(stored_json_v2, settings.hmac_shared_secret)
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_hybrid_location_rag(tmp_path: Path) -> None:
    """Проверяет поиск локаций Малайзии по русскоязычной транслитерации."""
    _, engine, _, rag, _, _ = await _init_repo_stack(tmp_path)
    try:
        pois = await rag.search_malaysia_poi("санни пирамид", top_k=1)
        assert pois
        assert pois[0].canonical_name == "Sunway Pyramid"
    finally:
        await engine.close()


def _signed_headers(secret: str, method: str, path: str, body: bytes = b"") -> dict[str, str]:
    ts = str(int(time.time()))
    nonce = uuid.uuid4().hex
    body_hash = hashlib.sha256(body).hexdigest()
    signing = f"{method.upper()}:{path}:{ts}:{nonce}:{body_hash}"
    sig = hmac.new(secret.encode("utf-8"), signing.encode("utf-8"), hashlib.sha256).hexdigest()
    return {
        "X-CS-Timestamp": ts,
        "X-CS-Nonce": nonce,
        "X-CS-Signature": sig,
    }


def test_fastapi_sync_and_pata_endpoints(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Интеграционный тест REST API: /healthz, HMAC + Replay защита, ETag 304 и PATA Vault."""
    secret = "integration_test_hmac_secret_32_plus_chars"
    monkeypatch.setenv("CS_ENV", "testing")
    monkeypatch.setenv("CS_SQLITE_DB_PATH", str(tmp_path / "api.db"))
    monkeypatch.setenv("CS_HMAC_SHARED_SECRET", secret)
    monkeypatch.setenv("CS_APU_INTAKE_CODE", "UC2F2502CS(DA)")
    monkeypatch.setenv("CS_GEMINI_API_KEY", "test-key")
    monkeypatch.setenv("CS_HERE_ROUTING_API_KEY", "test-key")
    monkeypatch.setenv("CS_TG_BOT_TOKEN", "1234567890:AAFakePlaceholderTokenForTesting0000")
    monkeypatch.setenv("CS_TG_WEBHOOK_SECRET", "test_tg_webhook_secret_123456")
    monkeypatch.setenv("CS_TG_ALLOWED_USER_ID", "123456789")
    get_settings.cache_clear()

    try:
        with TestClient(app) as client:
            assert client.get("/healthz").json() == {"status": "healthy"}

            # Без HMAC должно возвращать 401
            assert client.get("/api/v1/sync/manifest").status_code == 401

            # С валидным HMAC получаем манифест + ETag + X-CS-PATA-Refresh: true
            headers = _signed_headers(secret, "GET", "/api/v1/sync/manifest")
            r1 = client.get("/api/v1/sync/manifest?target_date=2026-11-12", headers=headers)
            assert r1.status_code == 200
            assert r1.headers["X-CS-PATA-Refresh"] == "true"
            etag = r1.headers["ETag"]
            assert verify_manifest_signature(r1.json(), secret)

            # Повтор с тем же Nonce (Replay Attack) должен отклоняться (401)
            assert (
                client.get("/api/v1/sync/manifest?target_date=2026-11-12", headers=headers).status_code
                == 401
            )

            # Повтор с новым Nonce и If-None-Match -> 304 Not Modified
            h304 = _signed_headers(secret, "GET", "/api/v1/sync/manifest")
            h304["If-None-Match"] = etag
            r304 = client.get("/api/v1/sync/manifest?target_date=2026-11-12", headers=h304)
            assert r304.status_code == 304

            # Загрузка PATA-токена ms_entra снимает флаг X-CS-PATA-Refresh
            pata_body = json.dumps(
                {
                    "tokens": [
                        {
                            "provider_id": "ms_entra",
                            "access_token": "eyJ0eXAiOiJKV1QiLCJhbGciOiJSUzI1NiJ9.dummy",
                            "refresh_token": "0.ARoA_dummy_refresh_token",
                            "access_expires_at": int(time.time()) + 7200,
                            "refresh_expires_at": int(time.time()) + 86400 * 90,
                        }
                    ]
                }
            ).encode("utf-8")
            pata_headers = _signed_headers(secret, "POST", "/api/v1/auth/vault-update", pata_body)
            pata_headers["Content-Type"] = "application/json"
            rp = client.post("/api/v1/auth/vault-update", content=pata_body, headers=pata_headers)
            assert rp.status_code == 200
            assert rp.json()["providers_updated"] == 1

            h_after = _signed_headers(secret, "GET", "/api/v1/sync/manifest")
            r_after = client.get("/api/v1/sync/manifest?target_date=2026-11-12", headers=h_after)
            assert r_after.status_code == 200
            assert r_after.headers["X-CS-PATA-Refresh"] == "false"
    finally:
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_apspace_group_and_datestamp_filtering(tmp_path: Path) -> None:
    """Проверяет фильтрацию по GROUPING (G3) и изоляцию недель по DATESTAMP_ISO."""
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        env="testing",
        timezone="Asia/Kuala_Lumpur",
        sqlite_db_path=tmp_path / "apspace.db",
        unix_socket_path=tmp_path / "uvicorn.sock",
        hmac_shared_secret="test_hmac_shared_secret_at_least_32_characters_long",
        apu_intake_code="UCFF2609CT",
        apu_group_id="G3",
        gemini_api_key="test-gemini-key",
        here_routing_api_key="test-here-key",
        tg_bot_token="1234567890:AAFakePlaceholderTokenForTesting0000",
        tg_webhook_secret="test_tg_webhook_secret_123456",
        tg_allowed_user_id=123456789,
    )
    vault = CryptoTokenVault(settings.load_vault_master_key_bytes())
    engine = SQLiteSWMREngine(settings.sqlite_db_path, reader_pool_size=2)
    await engine.initialize()
    try:
        repo = ChronoRepository(engine, vault)

        class FakeTLS(ImpersonatedTLSClient):
            async def request_json(self, *args, **kwargs):  # type: ignore[override]
                return [
                    {
                        "INTAKE": "UCFF2609CT",
                        "GROUPING": "G6",
                        "MODID": "BM024-3-0-PDSS-T-15",
                        "MODULE_NAME": "Wrong Group",
                        "DAY": "THU",
                        "DATESTAMP_ISO": "2026-11-12",
                        "TIME_FROM": "08:30 AM",
                        "TIME_TO": "10:30 AM",
                        "ROOM": "D-09-01",
                        "LOCATION": "APU CAMPUS",
                        "NAME": "Lecturer G6",
                    },
                    {
                        "INTAKE": "UCFF2609CT",
                        "GROUPING": "G3",
                        "MODID": "BM023-4-0-DGCC-T-12",
                        "MODULE_NAME": "Digital Communication",
                        "DAY": "THU",
                        "DATESTAMP_ISO": "2026-11-12",
                        "TIME_FROM": "08:30 AM",
                        "TIME_TO": "10:30 AM",
                        "ROOM": "B-07-04",
                        "LOCATION": "APU CAMPUS",
                        "NAME": "Kartikeya",
                    },
                    {
                        "INTAKE": "UCFF2609CT",
                        "GROUPING": "G3",
                        "MODID": "BM012-4-0-EAP-T-39",
                        "MODULE_NAME": "English For Academic Purposes",
                        "DAY": "THU",
                        "DATESTAMP_ISO": "2026-11-19",
                        "TIME_FROM": "09:15 AM",
                        "TIME_TO": "11:15 AM",
                        "ROOM": "ONLMCO3-1",
                        "LOCATION": "ONL",
                        "NAME": "Leonard",
                    },
                ]

        client = APSpaceTimetableClient(settings, repo, FakeTLS())
        stored = await client.sync_weekly_timetable()
        assert stored == 2

        nov12_epoch = int(datetime(2026, 11, 12, 12, 0, tzinfo=settings.tz_info).timestamp())
        nov19_epoch = int(datetime(2026, 11, 19, 12, 0, tzinfo=settings.tz_info).timestamp())

        slots_nov12 = await repo.get_timetable_for_day(4, nov12_epoch)
        slots_nov19 = await repo.get_timetable_for_day(4, nov19_epoch)
        assert [s.module_code for s in slots_nov12] == ["BM023-4-0-DGCC-T-12"]
        assert slots_nov12[0].is_online_default is False
        assert [s.module_code for s in slots_nov19] == ["BM012-4-0-EAP-T-39"]
        assert slots_nov19[0].is_online_default is True
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_llm_router_gemini_cascade_and_thinking_config(tmp_path: Path) -> None:
    """Проверяет каскад моделей Gemini Flash, отключение thinking для non-lite и откат thinking при 400."""
    settings = _make_test_settings(tmp_path / "llm.db")
    router = CascadingLLMRouter(settings)

    valid_payload = json.dumps(
        {
            "intent": "CUSTOM_TRIP_ARRIVAL",
            "target_date_iso": "2026-11-13",
            "affected_module_code": None,
            "new_event_start_hhmm": "09:00",
            "explicit_wake_time_hhmm": None,
            "destination_query": "Sunway Pyramid",
            "requires_physical_commute": True,
            "confidence_score": 0.96,
            "reasoning_summary_ru": "Поездка в Sunway Pyramid к 09:00",
        }
    )

    calls: list[tuple[str, bool]] = []

    async def fake_generate_cascade(*, model: str, contents: str, config):
        calls.append((model, config.thinking_config is not None))
        assert config.max_output_tokens == 1024
        if model == "gemini-3.6-flash":
            raise genai_errors.ServerError(503, {"error": {"message": "overloaded"}})
        return SimpleNamespace(text=valid_payload)

    router._gemini_client.aio.models.generate_content = fake_generate_cascade  # type: ignore[method-assign]
    res = await router.extract_schedule_mutation("мне завтра к 9 в санни пирамид")
    assert res.intent == IntentType.CUSTOM_TRIP_ARRIVAL
    assert res.destination_query == "Sunway Pyramid"
    assert calls == [
        ("gemini-3.6-flash", True),
        ("gemini-3.5-flash-lite", False),
    ]

    # Проверяем авто-повтор без thinking_config при HTTP 400 от non-lite модели
    retry_calls: list[tuple[str, bool]] = []

    async def fake_generate_400_retry(*, model: str, contents: str, config):
        has_thinking = config.thinking_config is not None
        retry_calls.append((model, has_thinking))
        if has_thinking:
            raise genai_errors.ClientError(400, {"error": {"message": "invalid thinking"}})
        return SimpleNamespace(text=valid_payload)

    router._gemini_client.aio.models.generate_content = fake_generate_400_retry  # type: ignore[method-assign]
    res_retry = await router.extract_schedule_mutation("тест 400 retry")
    assert res_retry.confidence_score == pytest.approx(0.96)
    assert retry_calls == [
        ("gemini-3.6-flash", True),
        ("gemini-3.6-flash", False),
    ]


@pytest.mark.asyncio
async def test_teams_scraper_authz_and_channel_filtering(tmp_path: Path) -> None:
    """Проверяет обмен authz -> ChatSvc, фильтрацию General-каналов и извлечение AAD ID."""
    lecturer_aad = "7ab8c3ab-a0f4-4b16-8219-1b8f19b0b335"
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        env="testing",
        timezone="Asia/Kuala_Lumpur",
        sqlite_db_path=tmp_path / "teams.db",
        unix_socket_path=tmp_path / "uvicorn.sock",
        hmac_shared_secret="test_hmac_shared_secret_at_least_32_characters_long",
        apu_intake_code="UCFF2609CT",
        apu_group_id="G3",
        verified_lecturer_aad_ids=[lecturer_aad],
        teams_watched_channels=["MTS - UCFF2609CT - L2, T3"],
        gemini_api_key="test-gemini-key",
        here_routing_api_key="test-here-key",
        tg_bot_token="1234567890:AAFakePlaceholderTokenForTesting0000",
        tg_webhook_secret="test_tg_webhook_secret_123456",
        tg_allowed_user_id=123456789,
    )
    vault = CryptoTokenVault(settings.load_vault_master_key_bytes())
    engine = SQLiteSWMREngine(settings.sqlite_db_path, reader_pool_size=2)
    await engine.initialize()
    try:
        repo = ChronoRepository(engine, vault)
        now_epoch = int(time.time())
        await repo.upsert_oauth_tokens(
            provider_id="ms_entra",
            access_token="eyJ0eXAiOiJKV1QiLCJhbGciOiJSUzI1NiJ9.dummy_payload.sig",
            refresh_token="0.ARoA_dummy_refresh",
            access_expires_at=now_epoch + 3600,
            refresh_expires_at=now_epoch + 86400,
            client_ip="127.0.0.1",
        )

        recent_iso = (
            datetime.now(UTC) - timedelta(hours=2)
        ).isoformat().replace("+00:00", "Z")
        old_iso = (
            datetime.now(UTC) - timedelta(days=60)
        ).isoformat().replace("+00:00", "Z")
        called_urls: list[str] = []

        class FakeTeamsTLS(ImpersonatedTLSClient):
            async def request_json(self, method: str, url: str, **kwargs):  # type: ignore[override]
                called_urls.append(f"{method}:{url}")
                if "authsvc/v1.0/authz" in url:
                    return {
                        "tokens": {"skypeToken": "fake_skype_tok", "expiresIn": 86400},
                        "regionGtms": {"chatService": "https://apac.ng.msg.teams.microsoft.com"},
                    }
                if url.endswith("/v1/users/ME/conversations"):
                    return {
                        "conversations": [
                            {
                                "id": "19:mts_ok@thread.tacv2",
                                "threadProperties": {
                                    "productThreadType": "TeamsTeam",
                                    "spaceThreadTopic": "MTS - UCFF2609CT - L2, T3",
                                    "groupId": "gid-mts",
                                },
                            },
                            {
                                "id": "19:mts_topic1@thread.tacv2",
                                "threadProperties": {
                                    "productThreadType": "TeamsStandardChannel",
                                    "topic": "Topic 1",
                                    "groupId": "gid-mts",
                                },
                            },
                            {
                                "id": "19:all_clubs@thread.tacv2",
                                "threadProperties": {
                                    "productThreadType": "TeamsTeam",
                                    "spaceThreadTopic": "All Clubs & APU Students",
                                    "groupId": "gid-clubs",
                                },
                            },
                        ]
                    }
                if "19:mts_ok@thread.tacv2/messages" in url:
                    return {
                        "messages": [
                            {
                                "id": "m1",
                                "messagetype": "RichText/Html",
                                "composetime": recent_iso,
                                "from": f"https://apac.ng.msg.teams.microsoft.com/v1/users/ME/contacts/8:orgid:{lecturer_aad}",
                                "imdisplayname": "Dr. Rahimah",
                                "content": "<p>Tomorrow lecture moved online at 09:00 AM.</p>",
                                "properties": {"subject": "Class Rescheduled!"},
                            },
                            {
                                "id": "m2",
                                "messagetype": "Text",
                                "composetime": recent_iso,
                                "from": "https://apac.ng.msg.teams.microsoft.com/v1/users/ME/contacts/8:orgid:11111111-1111-1111-1111-111111111111",
                                "imdisplayname": "Random Student",
                                "content": "Is today class online?",
                            },
                            {
                                "id": "m3",
                                "messagetype": "RichText/Html",
                                "composetime": recent_iso,
                                "from": f"https://apac.ng.msg.teams.microsoft.com/v1/users/ME/contacts/8:orgid:{lecturer_aad}",
                                "imdisplayname": "Dr. Rahimah",
                                "content": "<p>Class cancelled tomorrow</p>",
                                "properties": {"deletetime": "1794000000000"},
                            },
                            {
                                "id": "m4",
                                "messagetype": "ThreadActivity/AddMember",
                                "composetime": recent_iso,
                                "from": "19:mts_ok@thread.tacv2",
                                "content": "added member",
                            },
                            {
                                "id": "m5",
                                "messagetype": "RichText/Html",
                                "composetime": old_iso,
                                "from": f"https://apac.ng.msg.teams.microsoft.com/v1/users/ME/contacts/8:orgid:{lecturer_aad}",
                                "imdisplayname": "Dr. Rahimah",
                                "content": "<p>Class cancelled tomorrow</p>",
                            },
                            {
                                "id": "m6",
                                "messagetype": "Text",
                                "composetime": recent_iso,
                                "from": f"https://apac.ng.msg.teams.microsoft.com/v1/users/ME/contacts/8:orgid:{lecturer_aad}",
                                "imdisplayname": "Dr. Rahimah",
                                "content": "Welcome everyone!",
                            },
                        ],
                        "_metadata": {},
                    }
                raise AssertionError(f"Unexpected URL: {url}")

        scraper = MSTeamsCSAScraper(settings, repo, FakeTeamsTLS())
        cands = await scraper.fetch_recent_schedule_candidates(lookback_hours=24)

        assert scraper.last_poll_stats.channels_scanned == 1
        assert scraper.last_poll_stats.channel_names == ("MTS - UCFF2609CT - L2, T3 / General",)
        assert scraper.last_poll_stats.raw_messages == 3
        assert len(cands) == 2
        assert cands[0].is_verified_lecturer is True
        assert cands[0].sender_aad_id == lecturer_aad
        assert cands[0].clean_text.startswith("[Subject: Class Rescheduled!]")
        assert cands[1].is_verified_lecturer is False

        # Повторный вызов использует кэш skypeToken (без повторного authz) и дедуплицирует отброшенный шум m6
        authz_calls_before = sum(1 for u in called_urls if "authsvc" in u)
        cands_repeat = await scraper.fetch_recent_schedule_candidates(lookback_hours=24)
        authz_calls_after = sum(1 for u in called_urls if "authsvc" in u)
        assert authz_calls_after == authz_calls_before == 1
        assert len(cands_repeat) == 2  # m1 и m2 еще не записаны в ingested_messages_dedup до LLM
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_multi_class_day_single_alarm_and_shift_on_cancel(tmp_path: Path) -> None:
    """Проверяет: при 2+ парах подряд ставится 1 будильник на первую пару и все пары отражены в описании."""
    settings, engine, repo, _, solver, builder = await _init_repo_stack(tmp_path)
    try:
        target_d = date(2026, 11, 19)  # Четверг
        target_iso = target_d.isoformat()
        noon_epoch = int(datetime(2026, 11, 19, 12, 0, tzinfo=settings.tz_info).timestamp())

        slots = [
            TimetableSlotRow(
                slot_id="slot_1",
                intake_code="UCFF2609CT",
                module_code="BM023-4-0-DGCC-T-12",
                module_title="Digital Communication and Collaboration",
                lecturer_name="Kartikeya",
                day_of_week=target_d.isoweekday(),
                start_time_myt="08:30",
                end_time_myt="10:30",
                room_location="B-07-04",
                is_online_default=False,
            ),
            TimetableSlotRow(
                slot_id="slot_2",
                intake_code="UCFF2609CT",
                module_code="AQ005-4-0-MTS-T-3",
                module_title="Mathematics",
                lecturer_name="Dr. Rahimah",
                day_of_week=target_d.isoweekday(),
                start_time_myt="10:30",
                end_time_myt="12:30",
                room_location="S-08-05",
                is_online_default=False,
            ),
            TimetableSlotRow(
                slot_id="slot_3",
                intake_code="UCFF2609CT",
                module_code="BM012-4-0-EAP-L-13",
                module_title="English For Academic Purposes",
                lecturer_name="Leonard",
                day_of_week=target_d.isoweekday(),
                start_time_myt="14:00",
                end_time_myt="15:00",
                room_location="B-04-05",
                is_online_default=False,
            ),
        ]

        # 2 пары подряд -> один будильник под 08:30 и описание "2 пары: ..."
        await repo.replace_base_timetable_slots(slots[:2], noon_epoch - 86400, noon_epoch + 86400)
        plan_2 = await solver.solve_for_date(target_d)
        assert plan_2.has_active_alarm is True
        assert plan_2.event_start_dt.strftime("%H:%M") == "08:30"
        assert plan_2.t2_wake_hard_dt.strftime("%H:%M") == "07:20"
        assert plan_2.location_name == "APU Campus (B-07-04)"
        assert plan_2.event_title.startswith("2 пары:")
        assert "08:30–10:30 BM023-4-0-DGCC-T-12" in plan_2.event_title
        assert "10:30–12:30 AQ005-4-0-MTS-T-3" in plan_2.event_title

        m2 = await builder.build_and_persist_manifest(plan_2)
        assert verify_manifest_signature(m2, settings.hmac_shared_secret)
        assert m2["event_context"]["event_start_iso"].endswith("T08:30:00+08:00")

        # 3 пары в день -> один будильник под 08:30 и описание "3 пары: ..."
        await repo.replace_base_timetable_slots(slots, noon_epoch - 86400, noon_epoch + 86400)
        plan_3 = await solver.solve_for_date(target_d)
        assert plan_3.event_start_dt.strftime("%H:%M") == "08:30"
        assert plan_3.event_title.startswith("3 пары:")
        assert "14:00–15:00 BM012-4-0-EAP-L-13" in plan_3.event_title

        # Если первую пару (08:30) отменили, будильник сдвигается ко второй (10:30) и в описании "2 пары:"
        await repo.record_ingested_message(
            idempotency_hash="hash_cancel_slot1",
            source_type="MS_TEAMS",
            channel_or_chat_id="dgcc",
            raw_sender_id="kartikeya",
            raw_sender_name="Kartikeya",
            is_verified_lecturer=True,
            raw_content="Class cancelled",
            affects_schedule=True,
        )
        await repo.insert_schedule_override(
            ScheduleOverrideRow(
                override_id="ovr_cancel_slot1",
                target_date=target_iso,
                source_hash="hash_cancel_slot1",
                override_type="CLASS_CANCELLED",
                target_module="BM023-4-0-DGCC-T-12",
                new_event_time_myt=None,
                explicit_wake_time_myt=None,
                custom_destination_name=None,
                dest_lat=None,
                dest_lon=None,
                requires_physical_commute=False,
                priority_rank=50,
                approval_status="APPROVED",
                reasoning_summary_ru="Первая пара отменена",
                created_at=int(time.time()),
            )
        )
        plan_shifted = await solver.solve_for_date(target_d)
        assert plan_shifted.event_start_dt.strftime("%H:%M") == "10:30"
        assert plan_shifted.location_name == "APU Campus (S-08-05)"
        assert plan_shifted.event_title.startswith("2 пары:")
        assert "BM023-4-0-DGCC-T-12" not in plan_shifted.event_title
        assert "10:30–12:30 AQ005-4-0-MTS-T-3" in plan_shifted.event_title
        assert "14:00–15:00 BM012-4-0-EAP-L-13" in plan_shifted.event_title
    finally:
        await engine.close()
