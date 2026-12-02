# ==============================================================================
# ПУТЬ: server/app/main.py
# НАЗНАЧЕНИЕ: Главная точка входа FastAPI, инициализация всех подсистем в lifespan
#             и обработчик вебхука Telegram за туннелем Cloudflared.
# ==============================================================================
from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from typing import AsyncIterator

from aiogram import Bot, Dispatcher
from aiogram.types import Update
from fastapi import FastAPI, Header, HTTPException, Request, status

from app.ai.llm_router import CascadingLLMRouter
from app.api.pata_routes import pata_router
from app.api.sync_routes import sync_router
from app.bot.ops_notifier import TelegramOpsNotifier
from app.bot.router import create_telegram_router
from app.config import get_settings
from app.core.crypto_vault import CryptoTokenVault
from app.core.security import verify_telegram_webhook_secret
from app.db.engine import SQLiteSWMREngine
from app.db.repositories import ChronoRepository
from app.db.vector_rag import HybridLocationRAG
from app.scrapers.apspace_client import APSpaceTimetableClient
from app.scrapers.ms_teams_csa import MSTeamsCSAScraper
from app.scrapers.tls_client import ImpersonatedTLSClient
from app.solver.manifest_builder import AlarmManifestBuilder
from app.solver.routing_client import MalaysiaRoutingClient
from app.solver.temporal_math import BackwardChainingSolver
from app.workers.fcm_pusher import FCMPusher
from app.workers.outbox_relay import TransactionalOutboxRelay
from app.workers.scheduler import DutyCycleOrchestrator

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("chronosentinel.main")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()

    # 1. Инициализация крипто-сейфа и движка SQLite 3 (WAL Mode)
    vault = CryptoTokenVault(settings.load_vault_master_key_bytes())
    db_engine = SQLiteSWMREngine(settings.sqlite_db_path, reader_pool_size=3)
    await db_engine.initialize()

    repo = ChronoRepository(db_engine, vault)
    rag = HybridLocationRAG(db_engine)
    tls_client = ImpersonatedTLSClient()

    # 2. Инициализация скраперов, ИИ и математического солвера
    apspace_client = APSpaceTimetableClient(settings, repo, tls_client)
    teams_scraper = MSTeamsCSAScraper(settings, repo, tls_client)
    llm_router = CascadingLLMRouter(settings)
    routing_client = MalaysiaRoutingClient(settings, repo, tls_client)
    solver = BackwardChainingSolver(settings, repo, routing_client, rag)
    manifest_builder = AlarmManifestBuilder(settings, repo)

    # 3. Инициализация оркестратора, Telegram-бота и нотификатора
    bot = Bot(token=settings.tg_bot_token)
    dp = Dispatcher()
    ops_notifier = TelegramOpsNotifier(settings, bot)
    orchestrator = DutyCycleOrchestrator(
        settings=settings,
        repo=repo,
        rag=rag,
        apspace_client=apspace_client,
        teams_scraper=teams_scraper,
        llm_router=llm_router,
        solver=solver,
        manifest_builder=manifest_builder,
        ops_notifier=ops_notifier,
    )
    tg_router = create_telegram_router(
        settings=settings,
        repo=repo,
        rag=rag,
        llm_router=llm_router,
        solver=solver,
        manifest_builder=manifest_builder,
        ops_notifier=ops_notifier,
        apspace_client=apspace_client,
        teams_orchestrator=orchestrator,
    )
    dp.include_router(tg_router)

    # 4. Запуск фоновых воркеров (Transactional Outbox + Duty-Cycle Scheduler)
    fcm_pusher = FCMPusher(settings, tls_client)
    outbox_relay = TransactionalOutboxRelay(repo, fcm_pusher, ops_notifier)

    app.state.settings = settings
    app.state.repo = repo
    app.state.solver = solver
    app.state.manifest_builder = manifest_builder
    app.state.ops_notifier = ops_notifier
    app.state.bot = bot
    app.state.dp = dp
    app.state.orchestrator = orchestrator

    if settings.env != "testing":
        try:
            await apspace_client.sync_weekly_timetable()
        except Exception as exc:
            logger.warning("Initial APSpace timetable sync on startup failed: %s", exc)

    outbox_relay.start()
    orchestrator.start()
    logger.info("ChronoSentinel Core Engine is UP and ready.")

    try:
        yield
    finally:
        orchestrator.shutdown()
        await outbox_relay.stop()
        await bot.session.close()
        await db_engine.close()


app = FastAPI(
    title="ChronoSentinel Core Engine",
    version="1.0.0",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
    lifespan=lifespan,
)

app.include_router(sync_router)
app.include_router(pata_router)


@app.post("/webhook/telegram")
async def telegram_webhook_endpoint(
    request: Request,
    x_telegram_bot_api_secret_token: str | None = Header(default=None),
) -> dict[str, bool]:
    settings = request.app.state.settings
    if not verify_telegram_webhook_secret(
        x_telegram_bot_api_secret_token, settings.tg_webhook_secret
    ):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Invalid secret token")

    payload = await request.json()
    update = Update.model_validate(payload, context={"bot": request.app.state.bot})
    await request.app.state.dp.feed_update(request.app.state.bot, update)
    return {"ok": True}


@app.get("/healthz")
async def healthcheck() -> dict[str, str]:
    return {"status": "healthy"}