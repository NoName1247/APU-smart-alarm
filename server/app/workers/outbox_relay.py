# ==============================================================================
# ПУТЬ: server/app/workers/outbox_relay.py
# НАЗНАЧЕНИЕ: Фоновый воркер вычитки Transactional Outbox из SQLite WAL.
#             Гарантирует доставку FCM-пушей и уведомлений в Telegram (At-Least-Once).
# ==============================================================================
from __future__ import annotations

import asyncio
import logging

from app.bot.ops_notifier import TelegramOpsNotifier
from app.db.repositories import ChronoRepository
from app.workers.fcm_pusher import FCMPusher

logger = logging.getLogger("chronosentinel.worker.outbox")


class TransactionalOutboxRelay:
    def __init__(
        self,
        repo: ChronoRepository,
        fcm_pusher: FCMPusher,
        ops_notifier: TelegramOpsNotifier,
    ) -> None:
        self._repo = repo
        self._fcm = fcm_pusher
        self._ops = ops_notifier
        self._running = False
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        if not self._running:
            self._running = True
            self._task = asyncio.create_task(self._loop(), name="outbox_relay_loop")

    async def stop(self) -> None:
        self._running = False
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    async def _loop(self) -> None:
        while self._running:
            try:
                events = await self._repo.fetch_pending_outbox_events(limit=10)
                for ev in events:
                    try:
                        if ev.event_type == "DISPATCH_FCM_SYNC":
                            await self._fcm.send_high_priority_sync_push(
                                target_date=ev.payload["target_date"],
                                manifest_version=int(ev.payload["version"]),
                            )
                        elif ev.event_type == "SEND_TG_ALERT":
                            await self._ops.send_personal_message(ev.payload["text"])
                        await self._repo.complete_outbox_event(ev.event_id)
                    except Exception as item_exc:
                        logger.warning(
                            "Outbox event %s (%s) failed: %s",
                            ev.event_id,
                            ev.event_type,
                            item_exc,
                        )
                        await self._repo.fail_or_retry_outbox_event(
                            ev.event_id, ev.retry_count, str(item_exc)
                        )
            except Exception as loop_exc:
                logger.error("Outbox loop error: %s", loop_exc)

            await asyncio.sleep(3.0)