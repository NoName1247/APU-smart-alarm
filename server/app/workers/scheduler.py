# ==============================================================================
# ПУТЬ: server/app/workers/scheduler.py
# НАЗНАЧЕНИЕ: Оркестратор импульсного режима работы (Duty-Cycle Scheduler).
#             Запускает сбор расписания APSpace, парсинг MS Teams через LLM и
#             расчет манифеста ровно в 12:58, 20:58 и 04:58 MYT.
# ==============================================================================
from __future__ import annotations

import html
import logging
import time
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from app.ai.guardrails import evaluate_mutation_guardrails
from app.ai.llm_router import CascadingLLMRouter
from app.ai.prompts import build_contextual_user_prompt
from app.ai.schemas import IntentType
from app.bot.keyboards import build_override_confirmation_kb
from app.bot.ops_notifier import TelegramOpsNotifier
from app.config import Settings
from app.core.exceptions import TokenExpiredOrMissingError
from app.db.repositories import ChronoRepository, ScheduleOverrideRow
from app.db.vector_rag import HybridLocationRAG
from app.scrapers.apspace_client import APSpaceTimetableClient
from app.scrapers.ms_teams_csa import MSTeamsCSAScraper, TeamsCandidateMessage, TeamsPollStats
from app.solver.manifest_builder import AlarmManifestBuilder
from app.solver.temporal_math import BackwardChainingSolver

logger = logging.getLogger("chronosentinel.worker.scheduler")


@dataclass(frozen=True, slots=True)
class TeamsSyncReport:
    stats: TeamsPollStats
    extracted_overrides: tuple[tuple[str, str, str, str, str], ...]
    ignored_count: int


class DutyCycleOrchestrator:
    """
    Управляет 3 плановыми окнами синхронизации в сутки:
    - 12:58 MYT (Дневная сверка перед окном телефона 13:00)
    - 20:58 MYT (Вечерняя фиксация будильника перед сном, окно телефона 21:00)
    - 04:58 MYT (Предрассветный дельта-контроль ночных отмен пар, окно телефона 05:00)
    """

    def __init__(
        self,
        *,
        settings: Settings,
        repo: ChronoRepository,
        rag: HybridLocationRAG,
        apspace_client: APSpaceTimetableClient,
        teams_scraper: MSTeamsCSAScraper,
        llm_router: CascadingLLMRouter,
        solver: BackwardChainingSolver,
        manifest_builder: AlarmManifestBuilder,
        ops_notifier: TelegramOpsNotifier,
    ) -> None:
        self._settings = settings
        self._repo = repo
        self._rag = rag
        self._apspace = apspace_client
        self._teams = teams_scraper
        self._llm = llm_router
        self._solver = solver
        self._builder = manifest_builder
        self._ops = ops_notifier
        self._scheduler = AsyncIOScheduler(timezone=settings.tz_info)

    def start(self) -> None:
        # 1. Дневное окно (12:58 MYT)
        self._scheduler.add_job(
            self.run_sync_window,
            CronTrigger(hour=12, minute=58, timezone=self._settings.tz_info),
            kwargs={"window_label": "13:00_DAY_SYNC"},
            id="sync_1300",
            replace_existing=True,
        )
        # 2. Вечернее окно фиксации будильника (20:58 MYT)
        self._scheduler.add_job(
            self.run_sync_window,
            CronTrigger(hour=20, minute=58, timezone=self._settings.tz_info),
            kwargs={"window_label": "21:00_NIGHT_LOCK"},
            id="sync_2100",
            replace_existing=True,
        )
        # 3. Утреннее дельта-окно (04:58 MYT)
        self._scheduler.add_job(
            self.run_sync_window,
            CronTrigger(hour=4, minute=58, timezone=self._settings.tz_info),
            kwargs={"window_label": "05:00_DAWN_DELTA"},
            id="sync_0500",
            replace_existing=True,
        )
        self._scheduler.start()
        logger.info("Duty-Cycle Scheduler started (windows: 12:58, 20:58, 04:58 MYT)")

    def shutdown(self) -> None:
        if self._scheduler.running:
            self._scheduler.shutdown(wait=False)

    async def run_teams_sync(
        self,
        *,
        lookback_hours: int = 48,
        recompute_manifest: bool = True,
        dispatch_fcm_on_approved: bool = False,
    ) -> TeamsSyncReport:
        now_myt = datetime.now(self._settings.tz_info)
        candidates = await self._teams.fetch_recent_schedule_candidates(
            lookback_hours=lookback_hours
        )
        extracted, ignored, approved_dates = await self._process_teams_candidates(
            candidates, now_myt
        )
        if recompute_manifest and approved_dates:
            for iso_d in sorted(approved_dates):
                solved = await self._solver.solve_for_date(date.fromisoformat(iso_d))
                await self._builder.build_and_persist_manifest(
                    solved, dispatch_fcm_push=dispatch_fcm_on_approved
                )
        return TeamsSyncReport(
            stats=self._teams.last_poll_stats,
            extracted_overrides=tuple(extracted),
            ignored_count=ignored,
        )

    async def run_sync_window(self, window_label: str = "MANUAL_TRIGGER") -> None:
        logger.info("=== Starting Duty-Cycle Window [%s] ===", window_label)
        now_myt = datetime.now(self._settings.tz_info)

        # Шаг 1: Синхронизация сетки расписания пар из APSpace
        try:
            await self._apspace.sync_weekly_timetable()
        except Exception as ap_exc:
            logger.warning("APSpace timetable sync warning: %s", ap_exc)

        # Целевая дата расчета (сегодня до 8 утра, иначе — завтра)
        target_d = (
            now_myt.date()
            if now_myt.hour < 8
            else (now_myt + timedelta(days=1)).date()
        )

        # Шаг 2: Опрос каналов Microsoft Teams (только по необходимости: если есть пары)
        target_slots = await self._repo.get_timetable_for_day(
            target_d.isoweekday(), int(now_myt.timestamp())
        )
        if not target_slots:
            logger.info(
                "Skipping MS Teams poll for %s: no classes scheduled (weekend / day off)",
                target_d.isoformat(),
            )
        else:
            try:
                await self.run_teams_sync(
                    lookback_hours=48,
                    recompute_manifest=False,
                )
            except TokenExpiredOrMissingError as tok_exc:
                logger.info(
                    "MS Entra token expired (%s); proceeding with base APSpace timetable",
                    tok_exc,
                )
            except Exception as teams_exc:
                logger.error("MS Teams polling error: %s", teams_exc)
                await self._ops.notify_alert_or_dlq("Ошибка опроса MS Teams", str(teams_exc))

        # Шаг 3: Математический расчет будильника на ближайшее утро
        solved_plan = await self._solver.solve_for_date(target_d)
        manifest = await self._builder.build_and_persist_manifest(solved_plan)
        await self._ops.notify_alarm_manifest_updated(manifest, window_label)
        logger.info(
            "=== Completed Duty-Cycle Window [%s]: target=%s, ver=%s ===",
            window_label,
            target_d.isoformat(),
            manifest["version"],
        )

    async def _process_teams_candidates(
        self, candidates: list[TeamsCandidateMessage], now_myt: datetime
    ) -> tuple[list[tuple[str, str, str, str, str]], int, set[str]]:
        if not candidates:
            return [], 0, set()

        today_d = now_myt.date()
        tomorrow_d = today_d + timedelta(days=1)
        today_slots = await self._repo.get_timetable_for_day(
            today_d.isoweekday(), int(now_myt.timestamp())
        )
        tomorrow_slots = await self._repo.get_timetable_for_day(
            tomorrow_d.isoweekday(), int((now_myt + timedelta(days=1)).timestamp())
        )
        today_overrides = await self._repo.get_approved_overrides_for_date(
            today_d.isoformat()
        )
        tomorrow_overrides = await self._repo.get_approved_overrides_for_date(
            tomorrow_d.isoformat()
        )
        active_overrides = [*today_overrides, *tomorrow_overrides]

        extracted: list[tuple[str, str, str, str, str]] = []
        ignored_count = 0
        approved_dates: set[str] = set()

        for cand in candidates:
            try:
                prompt = build_contextual_user_prompt(
                    source_type="MS_TEAMS",
                    sender_name=cand.sender_display_name,
                    channel_name=cand.channel_name,
                    raw_text=cand.clean_text,
                    now_myt=now_myt,
                    today_slots=today_slots,
                    tomorrow_slots=tomorrow_slots,
                    active_overrides=active_overrides,
                    matched_pois=[],
                    message_timestamp_myt=cand.created_or_edited_iso,
                )
                mutation = await self._llm.extract_schedule_mutation(prompt)
                is_past_event = mutation.target_date_iso < today_d.isoformat()
                affects = (
                    mutation.intent != IntentType.NO_SCHEDULE_IMPACT
                    and not is_past_event
                )

                await self._repo.record_ingested_message(
                    idempotency_hash=cand.idempotency_hash,
                    source_type="MS_TEAMS",
                    channel_or_chat_id=cand.channel_id,
                    raw_sender_id=cand.sender_aad_id,
                    raw_sender_name=cand.sender_display_name,
                    is_verified_lecturer=cand.is_verified_lecturer,
                    raw_content=cand.clean_text,
                    affects_schedule=affects,
                )

                if not affects:
                    ignored_count += 1
                    continue

                verdict = evaluate_mutation_guardrails(
                    mutation=mutation,
                    source_type="MS_TEAMS",
                    is_verified_lecturer=cand.is_verified_lecturer,
                    sender_name=cand.sender_display_name,
                )

                override_id = str(uuid.uuid4())
                override_row = ScheduleOverrideRow(
                    override_id=override_id,
                    target_date=mutation.target_date_iso,
                    source_hash=cand.idempotency_hash,
                    override_type=mutation.intent.value,
                    target_module=mutation.affected_module_code,
                    new_event_time_myt=mutation.new_event_start_hhmm,
                    explicit_wake_time_myt=mutation.explicit_wake_time_hhmm,
                    custom_destination_name=mutation.destination_query,
                    dest_lat=None,
                    dest_lon=None,
                    requires_physical_commute=mutation.requires_physical_commute,
                    priority_rank=50,
                    approval_status=verdict.approval_status,
                    reasoning_summary_ru=mutation.reasoning_summary_ru,
                    created_at=int(time.time()),
                )
                await self._repo.insert_schedule_override(override_row)
                if verdict.approval_status == "APPROVED":
                    approved_dates.add(mutation.target_date_iso)
                extracted.append(
                    (
                        cand.channel_name,
                        cand.sender_display_name,
                        verdict.approval_status,
                        mutation.target_date_iso,
                        mutation.reasoning_summary_ru,
                    )
                )
                await self._ops.notify_teams_extraction(
                    sender=cand.sender_display_name,
                    channel=cand.channel_name,
                    raw_text=cand.clean_text,
                    summary_ru=mutation.reasoning_summary_ru,
                    status=verdict.approval_status,
                )

                # Если сработал Guardrail (писал студент или низкий confidence) — шлем запрос с кнопками в личку
                if verdict.requires_user_confirmation_in_tg:
                    warn_txt = html.escape(verdict.warning_reason_ru or "")
                    await self._ops.send_personal_message(
                        text=(
                            f"{warn_txt}\n\n"
                            f"<b>Канал:</b> {html.escape(cand.channel_name)}\n"
                            f"<b>Предложение ИИ:</b> {html.escape(mutation.reasoning_summary_ru)}\n"
                            f"<b>Текст:</b> <i>«{html.escape(cand.clean_text[:300])}»</i>"
                        ),
                        reply_markup=build_override_confirmation_kb(override_id),
                    )
            except Exception as exc:  # noqa: BLE001
                logger.error("Failed to process Teams candidate %s: %s", cand.idempotency_hash, exc)
                await self._repo.insert_dlq_record("MS_TEAMS", cand.clean_text, str(exc))

        return extracted, ignored_count, approved_dates