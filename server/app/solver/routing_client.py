# ==============================================================================
# ПУТЬ: server/app/solver/routing_client.py
# НАЗНАЧЕНИЕ: Трехуровневый клиент расчета маршрутов и пробок по Малайзии:
#             1. Primary: HERE Routing API v8 (250 000 бесплатных вызовов/мес)
#             2. Fallback 1: Google Maps Internal RPC через curl_cffi (без браузера)
#             3. Fallback 2: SQLite Historical Route Cache (L2) + формула Гаверсинуса
# ==============================================================================
from __future__ import annotations

import asyncio
import hashlib
import logging
import math
import re
from dataclasses import dataclass
from datetime import datetime

from app.config import Settings
from app.db.repositories import ChronoRepository
from app.scrapers.tls_client import ImpersonatedTLSClient

logger = logging.getLogger("chronosentinel.solver.routing")


@dataclass(frozen=True, slots=True)
class TransitRouteEstimate:
    duration_sec: int
    traffic_buffer_sec: int
    provider_used: str


class MalaysiaRoutingClient:
    """
    Рассчитывает время в пути от дома до любой точки Куала-Лумпура (напр. Sunway Pyramid)
    к заданному времени прибытия (arrivalTime) с защитой от Cache Stampede (Singleflight).
    """

    HERE_ROUTES_V8_URL = "https://router.hereapi.com/v8/routes"
    GMAPS_DIRECTIONS_RPC_URL = "https://www.google.com/maps/preview/directions"

    def __init__(
        self,
        settings: Settings,
        repo: ChronoRepository,
        tls_client: ImpersonatedTLSClient,
    ) -> None:
        self._settings = settings
        self._repo = repo
        self._tls = tls_client
        self._inflight_locks: dict[str, asyncio.Future[TransitRouteEstimate]] = {}

    @staticmethod
    def compute_route_cache_key(
        orig_lat: float,
        orig_lon: float,
        dest_lat: float,
        dest_lon: float,
        arrival_dt: datetime,
    ) -> str:
        """
        Генерирует ключ кэша с квантованием времени прибытия по 15-минутным слотам
        и типу дня недели (будни vs пятница vs выходные).
        """
        dow = arrival_dt.isoweekday()
        day_type = "WEEKEND" if dow in (6, 7) else ("FRI" if dow == 5 else "MON_THU")
        minute_of_day = arrival_dt.hour * 60 + arrival_dt.minute
        bucket_15m = minute_of_day // 15
        raw = (
            f"{orig_lat:.3f}:{orig_lon:.3f}->"
            f"{dest_lat:.3f}:{dest_lon:.3f}:{day_type}:{bucket_15m}"
        )
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]

    async def estimate_travel_time(
        self,
        *,
        orig_lat: float,
        orig_lon: float,
        dest_lat: float,
        dest_lon: float,
        arrival_dt: datetime,
    ) -> TransitRouteEstimate:
        cache_key = self.compute_route_cache_key(
            orig_lat, orig_lon, dest_lat, dest_lon, arrival_dt
        )

        # Защита от Cache Stampede (Singleflight Coalescing)
        if cache_key in self._inflight_locks:
            return await self._inflight_locks[cache_key]

        loop = asyncio.get_running_loop()
        fut: asyncio.Future[TransitRouteEstimate] = loop.create_future()
        self._inflight_locks[cache_key] = fut

        try:
            result = await self._resolve_route_cascade(
                cache_key, orig_lat, orig_lon, dest_lat, dest_lon, arrival_dt
            )
            fut.set_result(result)
            return result
        except Exception as exc:
            fut.set_exception(exc)
            raise
        finally:
            self._inflight_locks.pop(cache_key, None)

    async def _resolve_route_cascade(
        self,
        cache_key: str,
        orig_lat: float,
        orig_lon: float,
        dest_lat: float,
        dest_lon: float,
        arrival_dt: datetime,
    ) -> TransitRouteEstimate:
        # Уровень 1: Официальный HERE Routing API v8 (с учетом пробок Малайзии)
        try:
            here_est = await self._query_here_v8(
                orig_lat, orig_lon, dest_lat, dest_lon, arrival_dt
            )
            await self._repo.upsert_cached_route(
                route_cache_key=cache_key,
                origin_coords=f"{orig_lat:.5f},{orig_lon:.5f}",
                dest_coords=f"{dest_lat:.5f},{dest_lon:.5f}",
                duration_sec=here_est.duration_sec,
                traffic_delay_sec=here_est.traffic_buffer_sec,
                provider_used="HERE_V8",
            )
            return here_est
        except Exception as here_exc:
            logger.warning("HERE Routing v8 failed (%s), falling back to Google Maps RPC", here_exc)

        # Уровень 2: Бессессионный запрос к внутреннему RPC Google Maps через curl_cffi
        try:
            gmaps_est = await self._query_google_maps_rpc(
                orig_lat, orig_lon, dest_lat, dest_lon
            )
            await self._repo.upsert_cached_route(
                route_cache_key=cache_key,
                origin_coords=f"{orig_lat:.5f},{orig_lon:.5f}",
                dest_coords=f"{dest_lat:.5f},{dest_lon:.5f}",
                duration_sec=gmaps_est.duration_sec,
                traffic_delay_sec=gmaps_est.traffic_buffer_sec,
                provider_used="GMAPS_RPC",
            )
            return gmaps_est
        except Exception as gmaps_exc:
            logger.warning("Google Maps RPC fallback failed (%s), checking SQLite L2 cache", gmaps_exc)

        # Уровень 3: Персистентный кэш исторических маршрутов в SQLite + защитный буфер 10 минут
        cached = await self._repo.get_cached_route(cache_key)
        if cached is not None:
            dur_sec, traffic_sec = cached
            return TransitRouteEstimate(
                duration_sec=dur_sec,
                traffic_buffer_sec=max(traffic_sec, 600),
                provider_used="SQLITE_HISTORICAL_CACHE",
            )

        # Уровень 4 (Абсолютный оффлайн фоллбэк): Геодезическое расстояние * городской коэффициент КЛ
        haversine_sec = self._estimate_kl_urban_fallback_sec(
            orig_lat, orig_lon, dest_lat, dest_lon
        )
        return TransitRouteEstimate(
            duration_sec=haversine_sec,
            traffic_buffer_sec=600,
            provider_used="HAVERSINE_KL_FALLBACK",
        )

    async def _query_here_v8(
        self,
        orig_lat: float,
        orig_lon: float,
        dest_lat: float,
        dest_lon: float,
        arrival_dt: datetime,
    ) -> TransitRouteEstimate:
        params = {
            "transportMode": "car",
            "origin": f"{orig_lat:.6f},{orig_lon:.6f}",
            "destination": f"{dest_lat:.6f},{dest_lon:.6f}",
            "arrivalTime": arrival_dt.isoformat(),
            "return": "summary",
            "apiKey": self._settings.here_routing_api_key,
        }
        data = await self._tls.request_json("GET", self.HERE_ROUTES_V8_URL, params=params)
        routes = data.get("routes", [])
        if not routes:
            raise ValueError("HERE API returned empty routes list")

        sections = routes[0].get("sections", [])
        total_duration = sum(int(s.get("summary", {}).get("duration", 0)) for s in sections)
        base_duration = sum(
            int(s.get("summary", {}).get("baseDuration", total_duration)) for s in sections
        )
        if total_duration <= 0:
            raise ValueError("Invalid duration from HERE API")

        traffic_delay = max(0, total_duration - base_duration)
        # Адаптивный буфер погрешности: clamp(15% от времени в пути, 5 мин, 15 мин)
        dynamic_buffer = max(300, min(900, int(total_duration * 0.15) + traffic_delay // 2))
        return TransitRouteEstimate(
            duration_sec=total_duration,
            traffic_buffer_sec=dynamic_buffer,
            provider_used="HERE_V8",
        )

    async def _query_google_maps_rpc(
        self,
        orig_lat: float,
        orig_lon: float,
        dest_lat: float,
        dest_lon: float,
    ) -> TransitRouteEstimate:
        """
        Обращается к легковесному RPC-предпросмотру маршрутов Google Maps без запуска браузера
        и извлекает время поездки в секундах из вложенного массива.
        """
        pb_param = (
            f"!1m12!1m3!1d15000!2d{orig_lon:.5f}!3d{orig_lat:.5f}"
            f"!2m3!1f0!2f0!3f0!3m2!1i1024!2i768!4f13.1"
            f"!4m13!3e0!4m5!1s0x0:0x0!2s{orig_lat:.5f},{orig_lon:.5f}!3m2!1d{orig_lat:.5f}!2d{orig_lon:.5f}"
            f"!4m5!1s0x0:0x0!2s{dest_lat:.5f},{dest_lon:.5f}!3m2!1d{dest_lat:.5f}!2d{dest_lon:.5f}"
        )
        raw_text = await self._tls.request_text(
            "GET",
            self.GMAPS_DIRECTIONS_RPC_URL,
            params={"authuser": "0", "hl": "en", "gl": "my", "pb": pb_param},
        )
        # Ищем паттерн длительности в секундах рядом с текстовой меткой 'min'
        matches = re.findall(r"\[(\d{3,5}),\"(\d+)\s*min", raw_text)
        if not matches:
            raise ValueError("Could not parse duration from Google Maps RPC payload")

        duration_sec = int(matches[0][0])
        dynamic_buffer = max(300, min(900, int(duration_sec * 0.15)))
        return TransitRouteEstimate(
            duration_sec=duration_sec,
            traffic_buffer_sec=dynamic_buffer,
            provider_used="GMAPS_RPC",
        )

    @staticmethod
    def _estimate_kl_urban_fallback_sec(
        lat1: float, lon1: float, lat2: float, lon2: float
    ) -> int:
        """Оценка времени поездки по Куала-Лумпуру по формуле Гаверсинуса (средняя скорость 26 км/ч с извилистостью 1.35)."""
        r_earth_km = 6371.0
        dlat = math.radians(lat2 - lat1)
        dlon = math.radians(lon2 - lon1)
        a = (
            math.sin(dlat / 2) ** 2
            + math.cos(math.radians(lat1))
            * math.cos(math.radians(lat2))
            * math.sin(dlon / 2) ** 2
        )
        c = 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))
        road_dist_km = r_earth_km * c * 1.35
        est_sec = int((road_dist_km / 26.0) * 3600)
        return max(600, min(5400, est_sec))