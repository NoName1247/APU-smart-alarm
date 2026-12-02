"""Автотесты многосоставных Telegram-команд (добавление, удаление, относительное время, N действий)."""
from __future__ import annotations

import json
import time
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.ai.llm_router import CascadingLLMRouter
from app.ai.schemas import (
    TelegramActionItem,
    TelegramActionType,
    TelegramBatchPlanSchema,
)
from app.bot.router import (
    _apply_disable_day,
    _apply_telegram_action,
    _format_lessons_with_gaps,
    _format_multi_day_views,
    _format_timetable_views,
    _get_effective_day_classes,
    _load_recent_dialogue,
    _resolve_default_status_date,
    _save_dialogue_pair,
    _short_subject_name,
    DayDisplayView,
    RecentDialogueMemory,
)
from app.config import Settings
from app.core.crypto_vault import CryptoTokenVault
from app.db.engine import SQLiteSWMREngine
from app.db.repositories import ChronoRepository, TimetableSlotRow
from app.db.vector_rag import HybridLocationRAG
from app.scrapers.tls_client import ImpersonatedTLSClient
from app.solver.manifest_builder import AlarmManifestBuilder
from app.solver.routing_client import MalaysiaRoutingClient
from app.solver.temporal_math import BackwardChainingSolver


def _make_settings(db_path: Path) -> Settings:
    return Settings(
        _env_file=None,  # type: ignore[call-arg]
        env="testing",
        timezone="Asia/Kuala_Lumpur",
        sqlite_db_path=db_path,
        unix_socket_path=db_path.parent / "uvicorn.sock",
        hmac_shared_secret="test_hmac_shared_secret_at_least_32_characters_long",
        apu_intake_code="UCFF2609CT",
        morning_routine_sec=900,
        walk_to_stop_sec=420,
        stop_safety_margin_sec=180,
        campus_indoor_walk_sec=300,
        gemini_api_key="test-gemini-key",
        here_routing_api_key="",
        tg_bot_token="1234567890:AAFakePlaceholderTokenForTesting0000",
        tg_webhook_secret="test_tg_webhook_secret_123456",
        tg_allowed_user_id=1414489188,
    )


@pytest.mark.asyncio
async def test_batch_disable_tomorrow_and_set_relative_3h_alarm(tmp_path: Path) -> None:
    """Проверяет сценарий: 'убери будильник на завтра и поставь на сейчас через 3 часа'."""
    settings = _make_settings(tmp_path / "batch1.db")
    engine = SQLiteSWMREngine(settings.sqlite_db_path)
    await engine.initialize()
    try:
        vault = CryptoTokenVault(settings.load_vault_master_key_bytes())
        repo = ChronoRepository(engine, vault)
        rag = HybridLocationRAG(engine)
        routing = MalaysiaRoutingClient(settings, repo, ImpersonatedTLSClient())
        solver = BackwardChainingSolver(settings, repo, routing, rag)
        builder = AlarmManifestBuilder(settings, repo)

        now_myt = datetime(2026, 12, 2, 11, 40, tzinfo=settings.tz_info)
        tomorrow_d = (now_myt + timedelta(days=1)).date()
        tomorrow_iso = tomorrow_d.isoformat()
        noon_epoch = int(now_myt.timestamp())

        # Задаем базовую пару на завтра
        await repo.replace_base_timetable_slots(
            [
                TimetableSlotRow(
                    slot_id="slot_tmrw",
                    intake_code="UCFF2609CT",
                    module_code="CT042-3-2",
                    module_title="Algorithms",
                    lecturer_name="Dr. Lee",
                    day_of_week=tomorrow_d.isoweekday(),
                    start_time_myt="08:30",
                    end_time_myt="10:30",
                    room_location="B-05-01",
                    is_online_default=False,
                )
            ],
            valid_from=noon_epoch - 86400 * 7,
            valid_until=noon_epoch + 86400 * 14,
        )

        msg_hash = "hash_batch_disable_and_3h"
        await repo.record_ingested_message(
            idempotency_hash=msg_hash,
            source_type="TELEGRAM",
            channel_or_chat_id="1414489188",
            raw_sender_id="1414489188",
            raw_sender_name="Owner",
            is_verified_lecturer=True,
            raw_content="убери будильник на завтра и поставь на сейчас через 3 часа",
            affects_schedule=True,
        )

        actions = [
            TelegramActionItem(
                action=TelegramActionType.DISABLE_DAY_ALARM,
                target_dates_iso=[tomorrow_iso],
                label_ru="Отключить будильник на завтра",
            ),
            TelegramActionItem(
                action=TelegramActionType.SET_DIRECT_ALARM,
                relative_offset_minutes=180,
                requires_physical_commute=False,
                label_ru="Будильник через 3 часа",
            ),
        ]

        cleared: set[str] = set()
        touched: list[str] = []
        for item in actions:
            d_touched, _, notes = await _apply_telegram_action(
                item=item,
                now_myt=now_myt,
                msg_hash=msg_hash,
                settings=settings,
                repo=repo,
                rag=rag,
                batch_trip_cleared_dates=cleared,
            )
            assert notes == []
            touched.extend(d_touched)

        assert set(touched) == {tomorrow_iso, "2026-12-02"}

        # Завтра должен быть отключен
        m_tmrw = await builder.build_and_persist_manifest(await solver.solve_for_date(tomorrow_d))
        assert m_tmrw["status"] == "NO_CLASSES_OFF"

        # Сегодня должен стоять прямой будильник на 14:40
        m_today = await builder.build_and_persist_manifest(
            await solver.solve_for_date(now_myt.date())
        )
        assert m_today["status"] == "ACTIVE_ALARM"
        assert m_today["escalation_timeline"]["t2_watch_haptic_hard_max_iso"] == "2026-12-02T14:40:00+08:00"

        # Проверка что default status date видит сегодняшний предстоящий будильник после 08:30
        default_d = await _resolve_default_status_date(repo, settings, now_myt)
        assert default_d == now_myt.date()

        # А после RESTORE_TIMETABLE_DAY на завтра — возвращается утренний будильник по расписанию
        d_restored, _, _ = await _apply_telegram_action(
            item=TelegramActionItem(
                action=TelegramActionType.RESTORE_TIMETABLE_DAY,
                target_dates_iso=[tomorrow_iso],
            ),
            now_myt=now_myt,
            msg_hash=msg_hash,
            settings=settings,
            repo=repo,
            rag=rag,
            batch_trip_cleared_dates=cleared,
        )
        assert d_restored == [tomorrow_iso]
        m_restored = await builder.build_and_persist_manifest(await solver.solve_for_date(tomorrow_d))
        assert m_restored["status"] == "ACTIVE_ALARM"
        assert m_restored["event_context"]["event_start_iso"].endswith("T08:30:00+08:00")
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_batch_two_days_custom_trip_to_apu_14_00(tmp_path: Path) -> None:
    """Проверяет сценарий: 'поставь 2 будильника на завтра и послезавтра оба на 2 дня в вуз'."""
    settings = _make_settings(tmp_path / "batch2.db")
    engine = SQLiteSWMREngine(settings.sqlite_db_path)
    await engine.initialize()
    try:
        vault = CryptoTokenVault(settings.load_vault_master_key_bytes())
        repo = ChronoRepository(engine, vault)
        rag = HybridLocationRAG(engine)
        routing = MalaysiaRoutingClient(settings, repo, ImpersonatedTLSClient())
        solver = BackwardChainingSolver(settings, repo, routing, rag)
        builder = AlarmManifestBuilder(settings, repo)

        now_myt = datetime(2026, 12, 2, 11, 40, tzinfo=settings.tz_info)
        d1 = (now_myt + timedelta(days=1)).date()
        d2 = (now_myt + timedelta(days=2)).date()

        msg_hash = "hash_two_days_apu"
        await repo.record_ingested_message(
            idempotency_hash=msg_hash,
            source_type="TELEGRAM",
            channel_or_chat_id="1414489188",
            raw_sender_id="1414489188",
            raw_sender_name="Owner",
            is_verified_lecturer=True,
            raw_content="поставь 2 будильника на завтра и послезавтра оба на 2 дня в вуз",
            affects_schedule=True,
        )

        item = TelegramActionItem(
            action=TelegramActionType.SET_CUSTOM_TRIP,
            target_dates_iso=[d1.isoformat(), d2.isoformat()],
            new_event_start_hhmm="14:00",
            destination_query="APU Campus",
            requires_physical_commute=True,
            label_ru="В вуз к 14:00",
        )
        touched, _, notes = await _apply_telegram_action(
            item=item,
            now_myt=now_myt,
            msg_hash=msg_hash,
            settings=settings,
            repo=repo,
            rag=rag,
            batch_trip_cleared_dates=set(),
        )
        assert notes == []
        assert touched == [d1.isoformat(), d2.isoformat()]

        for d in (d1, d2):
            m = await builder.build_and_persist_manifest(await solver.solve_for_date(d))
            assert m["status"] == "ACTIVE_ALARM"
            assert m["event_context"]["event_start_iso"] == f"{d.isoformat()}T14:00:00+08:00"
            assert "APU" in m["event_context"]["location_name"]

        # Если затем пользователь задает на 22:30 'через 3 часа', дата переходит на 01:30 следующего дня
        late_now = datetime(2026, 12, 2, 22, 30, tzinfo=settings.tz_info)
        late_touched, _, _ = await _apply_telegram_action(
            item=TelegramActionItem(
                action=TelegramActionType.SET_DIRECT_ALARM,
                relative_offset_minutes=180,
                requires_physical_commute=False,
            ),
            now_myt=late_now,
            msg_hash=msg_hash,
            settings=settings,
            repo=repo,
            rag=rag,
            batch_trip_cleared_dates=set(),
        )
        assert late_touched == [d1.isoformat()]
        m_late = await builder.build_and_persist_manifest(await solver.solve_for_date(d1))
        assert m_late["escalation_timeline"]["t2_watch_haptic_hard_max_iso"] == f"{d1.isoformat()}T01:30:00+08:00"
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_llm_router_extract_telegram_batch_mock(tmp_path: Path) -> None:
    """Проверяет CascadingLLMRouter.extract_telegram_batch (Gemini schema + max_output_tokens)."""
    settings = _make_settings(tmp_path / "llm_batch.db")
    router = CascadingLLMRouter(settings)
    payload = TelegramBatchPlanSchema(
        actions=[
            TelegramActionItem(
                action=TelegramActionType.DISABLE_DAY_ALARM,
                target_dates_iso=["2026-12-03"],
                label_ru="Убрать будильник на завтра",
            ),
            TelegramActionItem(
                action=TelegramActionType.SET_DIRECT_ALARM,
                relative_offset_minutes=180,
                requires_physical_commute=False,
                label_ru="Поставить через 3 часа",
            ),
        ],
        confidence_score=0.97,
        reply_summary_ru="Убрал будильник на завтра и поставил на сегодня через 3 часа.",
    ).model_dump_json()

    async def fake_generate(*, model: str, contents: str, config):
        assert config.max_output_tokens == 2048
        assert config.response_schema is TelegramBatchPlanSchema
        return SimpleNamespace(text=payload)

    router._gemini_client.aio.models.generate_content = fake_generate  # type: ignore[method-assign]
    res = await router.extract_telegram_batch("убери будильник на завтра и поставь на сейчас через 3 часа")
    assert len(res.actions) == 2
    assert res.actions[0].action == TelegramActionType.DISABLE_DAY_ALARM
    assert res.actions[1].action == TelegramActionType.SET_DIRECT_ALARM
    assert res.actions[1].relative_offset_minutes == 180


def test_clean_schedule_formatting_with_gaps_and_short_names() -> None:
    """Проверяет краткий формат уроков: без кодов предметов, с 'gap' и группировкой выкл. дней."""
    assert _short_subject_name("AQ005-4-0-MTS-L-2 Mathematics") == "Mathematics"
    assert _short_subject_name("Digital Communication and Collaboration") == "Digital Comm"
    assert _short_subject_name("Personal Development and Study Skills") == "Study Skills"
    assert _short_subject_name("English For Academic Purposes") == "English"

    lesson_lines = _format_lessons_with_gaps(
        [
            ("10:15", "12:15", "Mathematics", False),
            ("13:30", "14:30", "Digital Comm", False),
        ]
    )
    assert lesson_lines == [
        "<code>10:15 - 12:15</code>  Mathematics",
        "<i>\u00a0\u00a0\u00a0\u00a0\u00a0gap</i>",
        "<code>13:30 - 14:30</code>  Digital Comm",
    ]

    # Смежные пары без окна -> gap не вставляется
    adjacent = _format_lessons_with_gaps(
        [
            ("10:00", "11:00", "Mathematics", False),
            ("11:00", "12:00", "English", True),
        ]
    )
    assert adjacent == [
        "<code>10:00 - 11:00</code>  Mathematics",
        "<code>11:00 - 12:00</code>  English (online)",
    ]

    active_manifest = {
        "status": "ACTIVE_ALARM",
        "event_context": {"source": "APSPACE_TIMETABLE"},
        "transit_plan": {
            "mode": "QUANTIZED_SHUTTLE",
            "selected_shuttle_departure_iso": "2026-12-02T07:45:00+08:00",
        },
        "escalation_timeline": {
            "t2_watch_haptic_hard_max_iso": "2026-12-02T07:20:00+08:00",
            "t4_leave_home_deadline_iso": "2026-12-02T07:43:00+08:00",
        },
    }
    off_manifest = {"status": "NO_CLASSES_OFF", "event_context": {}, "transit_plan": {}, "escalation_timeline": {}}

    day_views = [
        DayDisplayView(
            date_iso="2026-12-02",
            manifest=active_manifest,
            classes=[
                ("10:15", "12:15", "Mathematics", False),
                ("13:30", "14:30", "Digital Comm", False),
            ],
            custom_trips=[],
        ),
        DayDisplayView("2026-12-05", off_manifest, [], []),
        DayDisplayView("2026-12-06", off_manifest, [], []),
    ]

    # Расписание: без времени подъема, без шаттлов и без выключенных дней
    tt_rendered = _format_timetable_views(day_views)
    assert "07:20" not in tt_rendered
    assert "07:45" not in tt_rendered
    assert "выкл" not in tt_rendered
    assert "<blockquote>" in tt_rendered
    assert "Ср, 2 дек" in tt_rendered
    assert "gap" in tt_rendered

    # Будильники: с временем подъема и шаттла
    alarms_rendered = "\n".join(_format_multi_day_views(day_views))
    assert "AQ005" not in alarms_rendered
    assert "gap" in alarms_rendered
    assert "🔔 <code>07:20</code> · 🚌 <code>07:45</code>" in alarms_rendered
    assert "Сб–Вс, 5–6 дек" in alarms_rendered


def test_recent_dialogue_memory_5_min_ttl(tmp_path: Path) -> None:
    """Проверяет хранение истории диалога ровно за последние 5 минут (300 сек)."""
    settings = _make_settings(tmp_path / "mem.db")
    mem = RecentDialogueMemory(ttl_sec=300, max_turns=12)
    t0 = datetime(2026, 12, 2, 14, 5, 0, tzinfo=settings.tz_info)
    mem.append_turn(100, t0, "User", "постеавь мне будильник на завтра к 7")
    mem.append_turn(100, t0, "Bot", "2026-12-03: будильник 07:00")

    # Через 4 минуты — реплики еще доступны
    t_4min = t0 + timedelta(minutes=4)
    lines_4m = mem.get_recent_lines(100, t_4min.timestamp())
    assert len(lines_4m) == 2
    assert "2026-12-03: будильник 07:00" in lines_4m[1]

    # Через 5 минут 1 секунду — старые реплики автоматически удалены
    t_expired = t0 + timedelta(seconds=301)
    assert mem.get_recent_lines(100, t_expired.timestamp()) == []


@pytest.mark.asyncio
async def test_delete_manual_alarms_preserves_university_timetable(tmp_path: Path) -> None:
    """'убери 2 последних будильника что я сделал' удаляет ручные будильники, НЕ стирая пары."""
    settings = _make_settings(tmp_path / "manual_del.db")
    engine = SQLiteSWMREngine(settings.sqlite_db_path)
    await engine.initialize()
    try:
        vault = CryptoTokenVault(settings.load_vault_master_key_bytes())
        repo = ChronoRepository(engine, vault)
        rag = HybridLocationRAG(engine)
        solver = BackwardChainingSolver(settings, repo, MalaysiaRoutingClient(settings, repo, ImpersonatedTLSClient()), rag)
        builder = AlarmManifestBuilder(settings, repo)

        t_base = datetime(2026, 12, 2, 14, 5, tzinfo=settings.tz_info)
        d_today = t_base.date()
        d_tmrw = d_today + timedelta(days=1)
        noon = int(t_base.timestamp())

        await repo.replace_base_timetable_slots(
            [
                TimetableSlotRow(
                    slot_id="s1",
                    intake_code="UCFF2609CT",
                    module_code="AQ005-4-0-MTS-L-2",
                    module_title="Mathematics",
                    lecturer_name="Prof",
                    day_of_week=d_today.isoweekday(),
                    start_time_myt="10:15",
                    end_time_myt="12:15",
                    room_location="E-07-02",
                    is_online_default=False,
                ),
                TimetableSlotRow(
                    slot_id="s2",
                    intake_code="UCFF2609CT",
                    module_code="AQ005-4-0-MTS-T-3",
                    module_title="Mathematics",
                    lecturer_name="Prof",
                    day_of_week=d_tmrw.isoweekday(),
                    start_time_myt="13:45",
                    end_time_myt="15:45",
                    room_location="E-07-02",
                    is_online_default=False,
                ),
            ],
            valid_from=noon - 86400 * 7,
            valid_until=noon + 86400 * 14,
        )

        msg_hash = "h_manual_2"
        await repo.record_ingested_message(
            idempotency_hash=msg_hash,
            source_type="TELEGRAM",
            channel_or_chat_id="1",
            raw_sender_id="1",
            raw_sender_name="Owner",
            is_verified_lecturer=True,
            raw_content="set 2 alarms",
            affects_schedule=True,
        )
        # Добавляем 2 ручных будильника: на сегодня 19:00 и на завтра 07:00
        for d_iso, hhmm in ((d_today.isoformat(), "19:00"), (d_tmrw.isoformat(), "07:00")):
            await _apply_telegram_action(
                item=TelegramActionItem(
                    action=TelegramActionType.SET_DIRECT_ALARM,
                    target_dates_iso=[d_iso],
                    explicit_wake_time_hhmm=hhmm,
                    requires_physical_commute=False,
                ),
                now_myt=t_base,
                msg_hash=msg_hash,
                settings=settings,
                repo=repo,
                rag=rag,
                batch_trip_cleared_dates=set(),
            )

        # Удаляем 2 последних ручных будильника
        touched, _, notes = await _apply_telegram_action(
            item=TelegramActionItem(
                action=TelegramActionType.DELETE_MANUAL_ALARM,
                delete_last_count=2,
                requires_physical_commute=False,
            ),
            now_myt=t_base,
            msg_hash=msg_hash,
            settings=settings,
            repo=repo,
            rag=rag,
            batch_trip_cleared_dates=set(),
        )
        assert notes == []
        assert set(touched) == {d_today.isoformat(), d_tmrw.isoformat()}

        # Расписание пар сохранилось на оба дня!
        assert len(await _get_effective_day_classes(repo, settings, d_today)) == 1
        assert len(await _get_effective_day_classes(repo, settings, d_tmrw)) == 1

        # На завтра снова работает будильник под пару 13:45 (не OFF и не 07:00)
        m_tmrw = await builder.build_and_persist_manifest(await solver.solve_for_date(d_tmrw))
        assert m_tmrw["status"] == "ACTIVE_ALARM"
        assert m_tmrw["event_context"]["event_start_iso"].endswith("T13:45:00+08:00")

        # И даже если отключить будильник на день как выходной (_apply_disable_day), пары в расписании видны!
        await _apply_disable_day(
            repo=repo, settings=settings, target_iso=d_tmrw.isoformat(), msg_hash=msg_hash, reason_ru="Выходной"
        )
        assert len(await _get_effective_day_classes(repo, settings, d_tmrw)) == 1
        m_muted = await builder.build_and_persist_manifest(await solver.solve_for_date(d_tmrw))
        assert m_muted["status"] == "NO_CLASSES_OFF"
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_persistent_sqlite_dialogue_survives_restart(tmp_path: Path) -> None:
    """Проверяет сохранение 5-минутной истории в SQLite между рестартами."""
    db_path = tmp_path / "persist_mem.db"
    settings = _make_settings(db_path)
    t_save = datetime(2026, 12, 2, 14, 5, tzinfo=settings.tz_info)

    eng1 = SQLiteSWMREngine(db_path)
    await eng1.initialize()
    try:
        repo1 = ChronoRepository(eng1, CryptoTokenVault(settings.load_vault_master_key_bytes()))
        await _save_dialogue_pair(repo1, 777, t_save, "постеавь на завтра к 7", "2026-12-03: будильник 07:00")
    finally:
        await eng1.close()

    # Имитируем рестарт сервиса через 2 минуты
    eng2 = SQLiteSWMREngine(db_path)
    await eng2.initialize()
    try:
        repo2 = ChronoRepository(eng2, CryptoTokenVault(settings.load_vault_master_key_bytes()))
        recent = await _load_recent_dialogue(repo2, settings, 777, t_save + timedelta(minutes=2))
        assert len(recent) == 2
        assert "2026-12-03: будильник 07:00" in recent[1]
        expired = await _load_recent_dialogue(repo2, settings, 777, t_save + timedelta(seconds=301))
        assert expired == []
    finally:
        await eng2.close()
