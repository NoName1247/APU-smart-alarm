# ==============================================================================
# ПУТЬ: server/app/scrapers/ms_teams_csa.py
# НАЗНАНИЕ: Бессессионный протокольный парсер Microsoft Teams через authsvc
#             (обмен Bearer -> skypeToken) и региональный Chat Service API.
# ==============================================================================
from __future__ import annotations

import hashlib
import logging
import re
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from app.config import Settings
from app.core.exceptions import TokenExpiredOrMissingError
from app.db.repositories import ChronoRepository
from app.scrapers.regex_tier0 import (
    mask_sensitive_pii,
    passes_tier0_schedule_filter,
    strip_html_and_normalize,
)
from app.scrapers.tls_client import ImpersonatedTLSClient

logger = logging.getLogger("chronosentinel.scraper.teams")

AAD_ORGID_REGEX = re.compile(r"8:orgid:([0-9a-f-]{8,64})", re.IGNORECASE)
ALLOWED_MESSAGE_TYPES = frozenset({"RichText/Html", "Text"})


@dataclass(frozen=True, slots=True)
class TeamsCandidateMessage:
    idempotency_hash: str
    channel_id: str
    channel_name: str
    sender_aad_id: str
    sender_display_name: str
    is_verified_lecturer: bool
    clean_text: str
    created_or_edited_iso: str


@dataclass(frozen=True, slots=True)
class TeamsPollStats:
    channels_scanned: int
    channel_names: tuple[str, ...]
    raw_messages: int
    new_messages: int
    tier0_candidates: int


class MSTeamsCSAScraper:
    """
    Забирает сообщения из целевых каналов Microsoft Teams напрямую по JSON API:
    1. Обменивает Entra Bearer-токен (aud=api.spaces.skype.com) через authsvc
       на skypeToken и региональный URL chatService.
    2. Опрашивает разделы General отслеживаемых предметных команд и проверяет
       хэш дедупликации + Tier-0 Regex фильтр.
    """

    AUTHZ_URL = "https://teams.microsoft.com/api/authsvc/v1.0/authz"
    DEFAULT_CHAT_SERVICE_URL = "https://apac.ng.msg.teams.microsoft.com"
    MAX_PAGES_PER_CHANNEL = 3

    def __init__(
        self,
        settings: Settings,
        repo: ChronoRepository,
        tls_client: ImpersonatedTLSClient,
    ) -> None:
        self._settings = settings
        self._repo = repo
        self._tls = tls_client
        self._verified_lecturers = {
            uid.strip().lower()
            for uid in settings.verified_lecturer_aad_ids
            if uid.strip()
        }
        self._watched_channels = {
            name.strip().lower()
            for name in settings.teams_watched_channels
            if name.strip()
        }
        # Кэш обмена (sha256(access_token), skype_token, chat_service_base, expires_epoch)
        self._cached_skype_session: tuple[str, str, str, float] | None = None
        self.last_poll_stats = TeamsPollStats(
            channels_scanned=0,
            channel_names=(),
            raw_messages=0,
            new_messages=0,
            tier0_candidates=0,
        )

    @staticmethod
    def compute_message_idempotency_hash(
        channel_id: str, message_id: str, last_modified_ts: str
    ) -> str:
        raw = f"MS_TEAMS:{channel_id}:{message_id}:{last_modified_ts}"
        return hashlib.sha256(raw.encode()).hexdigest()

    @staticmethod
    def _extract_aad_guid(raw_from: str) -> str:
        match = AAD_ORGID_REGEX.search(raw_from or "")
        if match:
            return match.group(1).lower()
        return (raw_from or "unknown_sender").strip().lower()

    @staticmethod
    def _parse_iso_or_epoch_utc(raw_val: Any) -> datetime | None:
        if raw_val is None:
            return None
        s = str(raw_val).strip()
        if not s:
            return None
        if s.isdigit():
            num = int(s)
            if num > 10_000_000_000:
                return datetime.fromtimestamp(num / 1000.0, tz=UTC)
            return datetime.fromtimestamp(float(num), tz=UTC)
        try:
            dt = datetime.fromisoformat(s)
            if dt.tzinfo is None:
                return dt.replace(tzinfo=UTC)
            return dt.astimezone(UTC)
        except ValueError:
            return None

    async def _get_skype_session(
        self, *, force_refresh: bool = False
    ) -> tuple[str, str]:
        token_bundle = await self._repo.get_valid_token_bundle("ms_entra")
        tok_hash = hashlib.sha256(token_bundle.access_token.encode()).hexdigest()
        now_ts = time.time()

        if (
            not force_refresh
            and self._cached_skype_session is not None
            and self._cached_skype_session[0] == tok_hash
            and self._cached_skype_session[3] > now_ts + 60
        ):
            return self._cached_skype_session[1], self._cached_skype_session[2]

        authz_headers = {
            "Authorization": f"Bearer {token_bundle.access_token}",
            "Origin": "https://teams.microsoft.com",
            "Referer": "https://teams.microsoft.com/",
            "Content-Type": "application/json",
        }
        payload = await self._tls.request_json(
            "POST",
            self.AUTHZ_URL,
            headers=authz_headers,
            provider_id_for_auth_error="ms_entra",
        )
        tokens = payload.get("tokens") or {}
        skype_token = str(tokens.get("skypeToken") or "").strip()
        if not skype_token:
            raise TokenExpiredOrMissingError(
                "ms_entra", "Teams authz response did not contain skypeToken"
            )

        gtms = payload.get("regionGtms") or {}
        chat_svc = str(
            gtms.get("chatService") or self.DEFAULT_CHAT_SERVICE_URL
        ).rstrip("/")
        expires_in = int(tokens.get("expiresIn") or 3600)
        cache_until = now_ts + min(max(expires_in - 300, 60), 3600)
        self._cached_skype_session = (tok_hash, skype_token, chat_svc, cache_until)
        return skype_token, chat_svc

    def _select_target_channels(
        self, conversations: list[dict[str, Any]]
    ) -> list[tuple[str, str, dict[str, Any]]]:
        """
        Выбирает активные разделы General отслеживаемых команд (`TeamsTeam`),
        а также приватные каналы внутри тех же команд (`TeamsPrivateChannel`).
        """
        selected: list[tuple[str, str, dict[str, Any]]] = []
        seen_ids: set[str] = set()
        watched_group_names: dict[str, str] = {}

        # Проход 1: TeamsTeam (в протоколе ChatSvc — это основной канал General команды)
        for conv in conversations:
            tp = conv.get("threadProperties") or {}
            if tp.get("productThreadType") != "TeamsTeam":
                continue
            if tp.get("isdeleted"):
                continue
            leave_ts = tp.get("lastleaveat")
            join_ts = tp.get("lastjoinat")
            if leave_ts and (not join_ts or str(join_ts) <= str(leave_ts)):
                continue

            conv_id = str(conv.get("id") or "").strip()
            team_name = str(tp.get("spaceThreadTopic") or "").strip()
            if not conv_id or not team_name:
                continue

            if self._watched_channels and team_name.lower() not in self._watched_channels:
                continue

            group_id = str(tp.get("groupId") or "").strip()
            if group_id:
                watched_group_names[group_id] = team_name

            seen_ids.add(conv_id)
            selected.append((conv_id, f"{team_name} / General", tp))

        # Проход 2: Приватные подканалы тех же команд (например, Workshop внутри FSec-SS)
        # либо подканалы, указанные в teams_watched_channels напрямую
        for conv in conversations:
            conv_id = str(conv.get("id") or "").strip()
            if not conv_id or conv_id in seen_ids:
                continue
            tp = conv.get("threadProperties") or {}
            if tp.get("isdeleted"):
                continue
            ptt = tp.get("productThreadType")
            channel_topic = str(
                tp.get("spaceThreadTopic") or tp.get("topic") or ""
            ).strip()
            group_id = str(tp.get("groupId") or "").strip()

            include = False
            display_name = channel_topic or conv_id
            if ptt == "TeamsPrivateChannel" and group_id in watched_group_names:
                include = True
                display_name = f"{watched_group_names[group_id]} / {channel_topic}"
            elif (
                self._watched_channels
                and channel_topic
                and channel_topic.lower() in self._watched_channels
            ):
                include = True
                parent_name = watched_group_names.get(group_id)
                display_name = f"{parent_name} / {channel_topic}" if parent_name else channel_topic

            if include:
                seen_ids.add(conv_id)
                selected.append((conv_id, display_name, tp))

        return selected

    async def _fetch_conversations(
        self, skype_token: str, chat_service_base: str
    ) -> list[dict[str, Any]]:
        headers = {
            "Authentication": f"skypetoken={skype_token}",
            "Origin": "https://teams.microsoft.com",
            "Referer": "https://teams.microsoft.com/v2/",
        }
        payload = await self._tls.request_json(
            "GET",
            f"{chat_service_base}/v1/users/ME/conversations",
            headers=headers,
            params={
                "view": "msnp24Equivalent|supportsMessageProperties",
                "pageSize": "200",
            },
            provider_id_for_auth_error="ms_entra",
        )
        return list(payload.get("conversations") or [])

    async def _fetch_channel_messages(
        self,
        *,
        skype_token: str,
        chat_service_base: str,
        channel_id: str,
        cutoff_dt: datetime,
    ) -> list[dict[str, Any]]:
        headers = {
            "Authentication": f"skypetoken={skype_token}",
            "Origin": "https://teams.microsoft.com",
            "Referer": "https://teams.microsoft.com/v2/",
        }
        url: str | None = f"{chat_service_base}/v1/users/ME/conversations/{channel_id}/messages"
        params: dict[str, Any] | None = {
            "view": "msnp24Equivalent|supportsMessageProperties",
            "pageSize": "100",
        }
        collected: list[dict[str, Any]] = []

        for _ in range(self.MAX_PAGES_PER_CHANNEL):
            if not url:
                break
            payload = await self._tls.request_json(
                "GET",
                url,
                headers=headers,
                params=params,
                provider_id_for_auth_error="ms_entra",
            )
            params = None  # backwardLink уже включает все query-параметры
            page_msgs = list(payload.get("messages") or [])
            if not page_msgs:
                break
            collected.extend(page_msgs)

            has_recent = False
            for m in page_msgs:
                props = m.get("properties") or {}
                eff_dt = self._parse_iso_or_epoch_utc(
                    props.get("edittime")
                    or m.get("composetime")
                    or m.get("originalarrivaltime")
                )
                if eff_dt is None or eff_dt >= cutoff_dt:
                    has_recent = True
                    break
            if not has_recent:
                break

            backward_link = (payload.get("_metadata") or {}).get("backwardLink")
            url = str(backward_link).strip() if backward_link else None

        return collected

    async def fetch_recent_schedule_candidates(
        self, lookback_hours: int = 24
    ) -> list[TeamsCandidateMessage]:
        """
        Опрашивает каналы MS Teams с использованием сохраненного PATA-токена ('ms_entra').
        Возвращает только НОВЫЕ (или отредактированные) сообщения за последние lookback_hours,
        прошедшие лексический фильтр Tier-0.
        """
        skype_token, chat_service_base = await self._get_skype_session()
        try:
            conversations = await self._fetch_conversations(skype_token, chat_service_base)
        except TokenExpiredOrMissingError:
            self._cached_skype_session = None
            skype_token, chat_service_base = await self._get_skype_session(
                force_refresh=True
            )
            conversations = await self._fetch_conversations(skype_token, chat_service_base)

        target_channels = self._select_target_channels(conversations)
        cutoff_dt = datetime.now(UTC) - timedelta(hours=lookback_hours)

        raw_items: list[TeamsCandidateMessage] = []
        for conv_id, channel_name, thread_props in target_channels:
            raw_msgs = await self._fetch_channel_messages(
                skype_token=skype_token,
                chat_service_base=chat_service_base,
                channel_id=conv_id,
                cutoff_dt=cutoff_dt,
            )
            raw_items.extend(
                self._extract_messages_from_channel(
                    channel_id=conv_id,
                    channel_name=channel_name,
                    thread_props=thread_props,
                    messages=raw_msgs,
                    cutoff_dt=cutoff_dt,
                )
            )

        if not raw_items:
            self.last_poll_stats = TeamsPollStats(
                channels_scanned=len(target_channels),
                channel_names=tuple(name for _, name, _ in target_channels),
                raw_messages=0,
                new_messages=0,
                tier0_candidates=0,
            )
            logger.info(
                "MS Teams poll finished across %d channels: 0 messages within %dh lookback",
                len(target_channels),
                lookback_hours,
            )
            return []

        # Сверка хэшей в SQLite WAL (отбрасываем уже обработанные сообщения)
        all_hashes = [item.idempotency_hash for item in raw_items]
        new_hashes_set = await self._repo.filter_new_message_hashes(all_hashes)

        candidates_for_llm: list[TeamsCandidateMessage] = []
        for item in raw_items:
            if item.idempotency_hash not in new_hashes_set:
                continue

            if passes_tier0_schedule_filter(item.clean_text):
                candidates_for_llm.append(item)
            else:
                await self._repo.record_ingested_message(
                    idempotency_hash=item.idempotency_hash,
                    source_type="MS_TEAMS",
                    channel_or_chat_id=item.channel_id,
                    raw_sender_id=item.sender_aad_id,
                    raw_sender_name=item.sender_display_name,
                    is_verified_lecturer=item.is_verified_lecturer,
                    raw_content=item.clean_text[:500],
                    affects_schedule=False,
                )

        self.last_poll_stats = TeamsPollStats(
            channels_scanned=len(target_channels),
            channel_names=tuple(name for _, name, _ in target_channels),
            raw_messages=len(raw_items),
            new_messages=len(new_hashes_set),
            tier0_candidates=len(candidates_for_llm),
        )
        logger.info(
            "MS Teams poll (%d channels): %d recent msgs -> %d new -> %d passed Tier-0 filter",
            len(target_channels),
            len(raw_items),
            len(new_hashes_set),
            len(candidates_for_llm),
        )
        return candidates_for_llm

    def _extract_messages_from_channel(
        self,
        *,
        channel_id: str,
        channel_name: str,
        thread_props: dict[str, Any],
        messages: list[dict[str, Any]],
        cutoff_dt: datetime,
    ) -> list[TeamsCandidateMessage]:
        results: list[TeamsCandidateMessage] = []
        seen_hashes: set[str] = set()
        is_moderated = thread_props.get("isModerated") in (True, "true", "True")

        for msg in messages:
            msg_type = str(msg.get("messagetype") or "")
            if msg_type not in ALLOWED_MESSAGE_TYPES:
                continue

            props = msg.get("properties") or {}
            if props.get("deletetime"):
                continue

            msg_id = str(msg.get("id") or msg.get("sequenceId") or "").strip()
            if not msg_id:
                continue

            edit_raw = props.get("edittime")
            compose_raw = msg.get("composetime") or msg.get("originalarrivaltime")
            eff_dt = self._parse_iso_or_epoch_utc(edit_raw or compose_raw)
            if eff_dt is not None and eff_dt < cutoff_dt:
                continue

            raw_from = str(msg.get("from") or "")
            if "28:app:" in raw_from or raw_from.startswith("28:"):
                continue

            subject = strip_html_and_normalize(str(props.get("subject") or ""))
            body = strip_html_and_normalize(str(msg.get("content") or ""))
            combined = (
                f"[Subject: {subject}] {body}"
                if subject and body
                else (subject or body)
            )
            clean_text = mask_sensitive_pii(combined)
            if len(clean_text) < 6:
                continue

            sender_aad_id = self._extract_aad_guid(raw_from)
            sender_name = str(
                msg.get("imdisplayname") or msg.get("fromGivenName") or "APU User"
            ).strip()
            is_lecturer = (sender_aad_id in self._verified_lecturers) or is_moderated

            last_modified_key = str(edit_raw or compose_raw or clean_text[:32])
            idem_hash = self.compute_message_idempotency_hash(
                channel_id=channel_id,
                message_id=msg_id,
                last_modified_ts=last_modified_key,
            )
            if idem_hash in seen_hashes:
                continue
            seen_hashes.add(idem_hash)

            sent_iso_myt = (
                eff_dt.astimezone(self._settings.tz_info).isoformat()
                if eff_dt is not None
                else str(compose_raw or "")
            )
            results.append(
                TeamsCandidateMessage(
                    idempotency_hash=idem_hash,
                    channel_id=channel_id,
                    channel_name=channel_name,
                    sender_aad_id=sender_aad_id,
                    sender_display_name=sender_name,
                    is_verified_lecturer=is_lecturer,
                    clean_text=clean_text,
                    created_or_edited_iso=sent_iso_myt,
                )
            )
        return results