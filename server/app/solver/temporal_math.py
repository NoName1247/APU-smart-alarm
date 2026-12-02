# ==============================================================================
# ПУТЬ: server/app/solver/temporal_math.py
# НАЗНАЧЕНИЕ: Математическое ядро обратного планирования (Backward-Chaining Solver).
#             Сливает базовое расписание пар с оверрайдами Teams/Telegram,
#             квантует время под автобусы-шаттлы APU или считает маршрут по городу.
# ==============================================================================
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from datetime import time as dt_time

from app.config import Settings
from app.db.repositories import (
    ChronoRepository,
    ScheduleOverrideRow,
    ShuttleSlotRow,
    TimetableSlotRow,
)
from app.db.vector_rag import HybridLocationRAG
from app.solver.routing_client import MalaysiaRoutingClient


@dataclass(frozen=True, slots=True)
class SolvedMorningPlan:
    target_date_iso: str
    has_active_alarm: bool
    source_tag: str
    event_title: str
    location_name: str
    dest_lat: float
    dest_lon: float
    event_start_dt: datetime
    transit_mode: str  # 'QUANTIZED_SHUTTLE' | 'DYNAMIC_ROUTING' | 'ONLINE_NO_COMMUTE' | 'DIRECT_MANUAL'
    selected_shuttle_dt: datetime | None
    next_fallback_shuttle_dt: datetime | None
    transit_duration_sec: int
    traffic_buffer_sec: int
    walk_to_stop_sec: int
    morning_routine_sec: int
    t0_watchdog_dt: datetime
    t1_wake_soft_dt: datetime
    t2_wake_hard_dt: datetime
    t3_siren_override_dt: datetime
    t4_leave_home_dt: datetime
    t5_point_of_no_return_dt: datetime


class BackwardChainingSolver:
    """
    Реализует математическую модель из Модуля 1:
    1. Сортирует оверрайды по приоритету (100 Direct TG > 80 Custom Trip TG > 50 Teams Lecturer > 10 Base APSpace).
    2. Определяет самое раннее обязательное утреннее событие (1 день = 1 будильник; при 2+ парах подряд перечисляет все пары дня).
    3. Вычисляет точные временные метки всех 5 фаз утреннего подъема (с 5-минутным окном проверки шагов).
    """

    @staticmethod
    def _plural_pairs_ru(count: int) -> str:
        mod100 = count % 100
        mod10 = count % 10
        if mod10 == 1 and mod100 != 11:
            return "пара"
        if 2 <= mod10 <= 4 and not (12 <= mod100 <= 14):
            return "пары"
        return "пар"

    def __init__(
        self,
        settings: Settings,
        repo: ChronoRepository,
        routing_client: MalaysiaRoutingClient,
        location_rag: HybridLocationRAG,
    ) -> None:
        self._settings = settings
        self._repo = repo
        self._routing = routing_client
        self._rag = location_rag

    def _combine_date_hhmm(self, target_d: date, hhmm: str) -> datetime:
        parts = hhmm.strip().split(":")
        t_obj = dt_time(hour=int(parts[0]), minute=int(parts[1]), second=0)
        return datetime.combine(target_d, t_obj, tzinfo=self._settings.tz_info)

    async def solve_for_date(self, target_d: date) -> SolvedMorningPlan:
        target_date_iso = target_d.strftime("%Y-%m-%d")
        dow = target_d.isoweekday()
        midnight_epoch = int(
            datetime.combine(target_d, dt_time(12, 0), tzinfo=self._settings.tz_info).timestamp()
        )

        base_slots = await self._repo.get_timetable_for_day(dow, midnight_epoch)
        overrides = await self._repo.get_approved_overrides_for_date(target_date_iso)

        # ----------------------------------------------------------------------
        # ПРИОРИТЕТ 1 (Rank 100): Прямая императивная установка будильника из ТГ
        # ----------------------------------------------------------------------
        for ov in overrides:
            if ov.override_type == "DIRECT_ALARM_SET" and ov.explicit_wake_time_myt:
                t2_hard = self._combine_date_hhmm(target_d, ov.explicit_wake_time_myt)
                t1_soft = t2_hard - timedelta(seconds=self._settings.haptic_ramp_sec)
                t0_wd = t1_soft - timedelta(seconds=self._settings.watchdog_lead_sec)
                t3_siren = t2_hard + timedelta(seconds=self._settings.post_ack_pow_window_sec)
                t4_leave = t2_hard + timedelta(seconds=self._settings.morning_routine_sec)
                t5_ponr = t4_leave + timedelta(seconds=180)
                return SolvedMorningPlan(
                    target_date_iso=target_date_iso,
                    has_active_alarm=True,
                    source_tag="MANUAL_TG_IMPERATIVE",
                    event_title=ov.reasoning_summary_ru or "Ручной будильник из Telegram",
                    location_name="Home / Custom",
                    dest_lat=self._settings.home_lat,
                    dest_lon=self._settings.home_lon,
                    event_start_dt=t4_leave,
                    transit_mode="DIRECT_MANUAL",
                    selected_shuttle_dt=None,
                    next_fallback_shuttle_dt=None,
                    transit_duration_sec=0,
                    traffic_buffer_sec=0,
                    walk_to_stop_sec=0,
                    morning_routine_sec=self._settings.morning_routine_sec,
                    t0_watchdog_dt=t0_wd,
                    t1_wake_soft_dt=t1_soft,
                    t2_wake_hard_dt=t2_hard,
                    t3_siren_override_dt=t3_siren,
                    t4_leave_home_dt=t4_leave,
                    t5_point_of_no_return_dt=t5_ponr,
                )

        # ----------------------------------------------------------------------
        # Сборка кандидатов утренних событий (Учебные пары + Поездки из Telegram)
        # ----------------------------------------------------------------------
        candidate_plans: list[SolvedMorningPlan] = []
        active_uni_entries: list[tuple[SolvedMorningPlan, TimetableSlotRow, str, bool]] = []

        # Применяем оверрайды преподавателей из MS Teams к слотам расписания
        # overrides отсортированы (priority_rank DESC, created_at DESC), поэтому первое значение — главное
        cancelled_modules: set[str] = set()
        online_modules: set[str] = set()
        rescheduled_map: dict[str, str] = {}

        for ov in overrides:
            mod = (ov.target_module or "").strip().upper()
            if ov.override_type == "CLASS_CANCELLED":
                if mod:
                    cancelled_modules.add(mod)
                elif base_slots:
                    # Если лектор написал "morning class cancelled" без кода, отменяем первую пару
                    cancelled_modules.add(base_slots[0].module_code.upper())
            elif ov.override_type == "CLASS_CONVERTED_ONLINE":
                if mod:
                    online_modules.add(mod)
                elif base_slots:
                    online_modules.add(base_slots[0].module_code.upper())
            elif ov.override_type == "CLASS_RESCHEDULED" and ov.new_event_time_myt:
                target_mod = mod or (base_slots[0].module_code.upper() if base_slots else "")
                if target_mod and target_mod not in rescheduled_map:
                    rescheduled_map[target_mod] = ov.new_event_time_myt

        # Строим планы для оставшихся активных учебных пар
        for slot in base_slots:
            mod_upper = slot.module_code.upper()
            if mod_upper in cancelled_modules:
                continue

            effective_start_hhmm = rescheduled_map.get(mod_upper, slot.start_time_myt)
            is_online = slot.is_online_default or (mod_upper in online_modules)
            source_label = (
                "MS_TEAMS_OVERRIDE"
                if (mod_upper in online_modules or mod_upper in rescheduled_map)
                else "APSPACE_TIMETABLE"
            )

            plan = await self._solve_university_slot(
                target_d=target_d,
                slot=slot,
                start_hhmm=effective_start_hhmm,
                is_online=is_online,
                source_tag=source_label,
            )
            candidate_plans.append(plan)
            active_uni_entries.append((plan, slot, effective_start_hhmm, is_online))

        # Строим планы для кастомных поездок из Telegram ("мне завтра к 9:00 в Sunway Pyramid")
        for ov in overrides:
            if ov.override_type == "CUSTOM_TRIP_ARRIVAL" and ov.new_event_time_myt:
                custom_plan = await self._solve_custom_trip(target_d, ov)
                candidate_plans.append(custom_plan)

        # Если на этот день вообще нет пар и поездок (выходной или все пары отменены)
        if not candidate_plans:
            default_dt = self._combine_date_hhmm(target_d, "09:00")
            return SolvedMorningPlan(
                target_date_iso=target_date_iso,
                has_active_alarm=False,
                source_tag="NO_EVENTS_TODAY",
                event_title="Нет занятий и поездок (Выходной)",
                location_name="Home",
                dest_lat=self._settings.home_lat,
                dest_lon=self._settings.home_lon,
                event_start_dt=default_dt,
                transit_mode="ONLINE_NO_COMMUTE",
                selected_shuttle_dt=None,
                next_fallback_shuttle_dt=None,
                transit_duration_sec=0,
                traffic_buffer_sec=0,
                walk_to_stop_sec=0,
                morning_routine_sec=0,
                t0_watchdog_dt=default_dt,
                t1_wake_soft_dt=default_dt,
                t2_wake_hard_dt=default_dt,
                t3_siren_override_dt=default_dt,
                t4_leave_home_dt=default_dt,
                t5_point_of_no_return_dt=default_dt,
            )

        # Выбираем ОДИН будильник на день с самым ранним временем подъема min(t2_wake_hard_dt)
        candidate_plans.sort(key=lambda p: (p.t2_wake_hard_dt, p.event_start_dt))
        winning_plan = candidate_plans[0]

        # Если в день 2 и более активных пар — отражаем в описании все пары дня (будильник при этом один, к первой)
        if len(active_uni_entries) >= 2 and winning_plan.source_tag in {
            "APSPACE_TIMETABLE",
            "MS_TEAMS_OVERRIDE",
        }:
            ordered_uni = sorted(
                active_uni_entries,
                key=lambda item: (item[0].event_start_dt, item[1].module_code),
            )
            summary_parts: list[str] = []
            for u_plan, u_slot, u_start_hhmm, u_online in ordered_uni:
                time_span = (
                    f"{u_start_hhmm}–{u_slot.end_time_myt}"
                    if u_start_hhmm == u_slot.start_time_myt
                    else u_start_hhmm
                )
                mode_prefix = "[ONLINE] " if u_online else ""
                loc_tag = "Online" if u_online else u_slot.room_location
                summary_parts.append(
                    f"{time_span} {mode_prefix}{u_slot.module_code} {u_slot.module_title} ({loc_tag})"
                )
            pair_count = len(ordered_uni)
            winning_plan = replace(
                winning_plan,
                event_title=f"{pair_count} {self._plural_pairs_ru(pair_count)}: "
                + " · ".join(summary_parts),
            )

        return winning_plan

    async def _solve_university_slot(
        self,
        *,
        target_d: date,
        slot: TimetableSlotRow,
        start_hhmm: str,
        is_online: bool,
        source_tag: str,
    ) -> SolvedMorningPlan:
        target_date_iso = target_d.strftime("%Y-%m-%d")
        event_start_dt = self._combine_date_hhmm(target_d, start_hhmm)

        # Если пара проводится онлайн в MS Teams — ехать на автобусе не нужно!
        if is_online:
            t4_leave = event_start_dt - timedelta(seconds=300)  # За 5 мин открыть ноутбук
            t2_hard = t4_leave - timedelta(seconds=self._settings.morning_routine_sec)
            t1_soft = t2_hard - timedelta(seconds=self._settings.haptic_ramp_sec)
            t0_wd = t1_soft - timedelta(seconds=self._settings.watchdog_lead_sec)
            t3_siren = t2_hard + timedelta(seconds=self._settings.post_ack_pow_window_sec)
            t5_ponr = event_start_dt
            return SolvedMorningPlan(
                target_date_iso=target_date_iso,
                has_active_alarm=True,
                source_tag=source_tag,
                event_title=f"[ONLINE] {slot.module_code} {slot.module_title}",
                location_name="Microsoft Teams (Online)",
                dest_lat=self._settings.home_lat,
                dest_lon=self._settings.home_lon,
                event_start_dt=event_start_dt,
                transit_mode="ONLINE_NO_COMMUTE",
                selected_shuttle_dt=None,
                next_fallback_shuttle_dt=None,
                transit_duration_sec=0,
                traffic_buffer_sec=0,
                walk_to_stop_sec=0,
                morning_routine_sec=self._settings.morning_routine_sec,
                t0_watchdog_dt=t0_wd,
                t1_wake_soft_dt=t1_soft,
                t2_wake_hard_dt=t2_hard,
                t3_siren_override_dt=t3_siren,
                t4_leave_home_dt=t4_leave,
                t5_point_of_no_return_dt=t5_ponr,
            )

        # Очная пара в кампусе APU -> Квантованный подбор шаттла
        arrive_deadline_dt = event_start_dt - timedelta(
            seconds=self._settings.campus_indoor_walk_sec
        )
        is_friday = target_d.isoweekday() == 5
        shuttle_rows = await self._repo.get_shuttle_departures(
            self._settings.default_shuttle_route, is_friday
        )

        traffic_eps_sec = 300  # 5 минут запас на пробки шаттла
        walk_total_sec = (
            self._settings.walk_to_stop_sec + self._settings.stop_safety_margin_sec
        )

        selected_shuttle_dt: datetime | None = None
        next_fallback_dt: datetime | None = None
        selected_duration_sec = 1500

        # Ищем самый поздний шаттл s*, который гарантирует прибытие <= arrive_deadline_dt
        # и не заставляет приезжать в кампус более чем за 120 минут до пары (интервал шаттлов Divo — 2 часа)
        max_shuttle_wait_sec = 7200
        valid_indices: list[tuple[int, datetime, ShuttleSlotRow]] = []
        for idx, sh in enumerate(shuttle_rows):
            dep_dt = self._combine_date_hhmm(target_d, sh.departure_time_myt)
            est_arrival_dt = dep_dt + timedelta(seconds=sh.est_duration_sec + traffic_eps_sec)
            wait_sec = (arrive_deadline_dt - est_arrival_dt).total_seconds()
            if 0 <= wait_sec <= max_shuttle_wait_sec:
                valid_indices.append((idx, dep_dt, sh))

        if valid_indices:
            chosen_idx, selected_shuttle_dt, chosen_row = valid_indices[-1]
            selected_duration_sec = chosen_row.est_duration_sec
            if chosen_idx + 1 < len(shuttle_rows):
                next_fallback_dt = self._combine_date_hhmm(
                    target_d, shuttle_rows[chosen_idx + 1].departure_time_myt
                )
            t4_leave = selected_shuttle_dt - timedelta(seconds=walk_total_sec)
        else:
            # Если пара раньше первого шаттла или шаттлов нет — считаем через динамический роутинг
            route_est = await self._routing.estimate_travel_time(
                orig_lat=self._settings.home_lat,
                orig_lon=self._settings.home_lon,
                dest_lat=self._settings.apu_campus_lat,
                dest_lon=self._settings.apu_campus_lon,
                arrival_dt=arrive_deadline_dt,
            )
            selected_duration_sec = route_est.duration_sec
            traffic_eps_sec = route_est.traffic_buffer_sec
            t4_leave = arrive_deadline_dt - timedelta(
                seconds=selected_duration_sec + traffic_eps_sec + walk_total_sec
            )

        t2_hard = t4_leave - timedelta(seconds=self._settings.morning_routine_sec)
        t1_soft = t2_hard - timedelta(seconds=self._settings.haptic_ramp_sec)
        t0_wd = t1_soft - timedelta(seconds=self._settings.watchdog_lead_sec)
        t3_siren = t2_hard + timedelta(seconds=self._settings.post_ack_pow_window_sec)
        t5_ponr = t4_leave + timedelta(seconds=180)

        return SolvedMorningPlan(
            target_date_iso=target_date_iso,
            has_active_alarm=True,
            source_tag=source_tag,
            event_title=f"{slot.module_code} {slot.module_title}",
            location_name=f"APU Campus ({slot.room_location})",
            dest_lat=self._settings.apu_campus_lat,
            dest_lon=self._settings.apu_campus_lon,
            event_start_dt=event_start_dt,
            transit_mode="QUANTIZED_SHUTTLE" if selected_shuttle_dt else "DYNAMIC_ROUTING",
            selected_shuttle_dt=selected_shuttle_dt,
            next_fallback_shuttle_dt=next_fallback_dt,
            transit_duration_sec=selected_duration_sec,
            traffic_buffer_sec=traffic_eps_sec,
            walk_to_stop_sec=walk_total_sec,
            morning_routine_sec=self._settings.morning_routine_sec,
            t0_watchdog_dt=t0_wd,
            t1_wake_soft_dt=t1_soft,
            t2_wake_hard_dt=t2_hard,
            t3_siren_override_dt=t3_siren,
            t4_leave_home_dt=t4_leave,
            t5_point_of_no_return_dt=t5_ponr,
        )

    async def _solve_custom_trip(
        self, target_d: date, ov: ScheduleOverrideRow
    ) -> SolvedMorningPlan:
        target_date_iso = target_d.strftime("%Y-%m-%d")
        event_start_dt = self._combine_date_hhmm(
            target_d, ov.new_event_time_myt or "09:00"
        )
        dest_query = (ov.custom_destination_name or "APU Campus").strip()

        # Проверяем, не в кампус ли APU эта кастомная поездка ("мне завтра к 8 в вуз")
        matched_pois = await self._rag.search_malaysia_poi(dest_query, top_k=1)
        if matched_pois:
            poi = matched_pois[0]
            dest_name = poi.canonical_name
            dest_lat = poi.latitude
            dest_lon = poi.longitude
            indoor_walk_sec = poi.indoor_walk_buffer_sec
        else:
            dest_name = dest_query
            dest_lat = ov.dest_lat or self._settings.apu_campus_lat
            dest_lon = ov.dest_lon or self._settings.apu_campus_lon
            indoor_walk_sec = self._settings.campus_indoor_walk_sec

        # Если поездка в кампус APU — используем логику шаттлов
        if "apu campus" in dest_name.lower():
            synthetic_slot = TimetableSlotRow(
                slot_id="custom_apu",
                intake_code=self._settings.apu_intake_code,
                module_code="APU-TRIP",
                module_title=ov.reasoning_summary_ru or "Поездка в университет",
                lecturer_name="",
                day_of_week=target_d.isoweekday(),
                start_time_myt=ov.new_event_time_myt or "08:30",
                end_time_myt="10:30",
                room_location="APU Campus",
                is_online_default=False,
            )
            return await self._solve_university_slot(
                target_d=target_d,
                slot=synthetic_slot,
                start_hhmm=synthetic_slot.start_time_myt,
                is_online=False,
                source_tag="CUSTOM_TRIP_TG",
            )

        # Поездка в произвольную локацию города (например, Sunway Pyramid) через HERE Routing API v8
        arrive_deadline_dt = event_start_dt - timedelta(seconds=indoor_walk_sec)
        route_est = await self._routing.estimate_travel_time(
            orig_lat=self._settings.home_lat,
            orig_lon=self._settings.home_lon,
            dest_lat=dest_lat,
            dest_lon=dest_lon,
            arrival_dt=arrive_deadline_dt,
        )

        walk_total_sec = self._settings.walk_to_stop_sec
        t4_leave = arrive_deadline_dt - timedelta(
            seconds=route_est.duration_sec + route_est.traffic_buffer_sec + walk_total_sec
        )
        t2_hard = t4_leave - timedelta(seconds=self._settings.morning_routine_sec)
        t1_soft = t2_hard - timedelta(seconds=self._settings.haptic_ramp_sec)
        t0_wd = t1_soft - timedelta(seconds=self._settings.watchdog_lead_sec)
        t3_siren = t2_hard + timedelta(seconds=self._settings.post_ack_pow_window_sec)
        t5_ponr = t4_leave + timedelta(seconds=180)

        return SolvedMorningPlan(
            target_date_iso=target_date_iso,
            has_active_alarm=True,
            source_tag="CUSTOM_TRIP_TG",
            event_title=ov.reasoning_summary_ru or f"Поездка: {dest_name}",
            location_name=dest_name,
            dest_lat=dest_lat,
            dest_lon=dest_lon,
            event_start_dt=event_start_dt,
            transit_mode="DYNAMIC_ROUTING",
            selected_shuttle_dt=None,
            next_fallback_shuttle_dt=None,
            transit_duration_sec=route_est.duration_sec,
            traffic_buffer_sec=route_est.traffic_buffer_sec,
            walk_to_stop_sec=walk_total_sec,
            morning_routine_sec=self._settings.morning_routine_sec,
            t0_watchdog_dt=t0_wd,
            t1_wake_soft_dt=t1_soft,
            t2_wake_hard_dt=t2_hard,
            t3_siren_override_dt=t3_siren,
            t4_leave_home_dt=t4_leave,
            t5_point_of_no_return_dt=t5_ponr,
        )