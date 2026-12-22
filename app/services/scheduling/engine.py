"""Core multi-day tournament auto-scheduler and live court/weather adjustment engine."""

from __future__ import annotations

import json
import logging
from datetime import date, datetime, time, timedelta
from typing import Any

from app.domain.models import (
    Category,
    Group,
    Match,
    Participant,
    TeamMember,
    Tournament,
    db,
)


from app.services.scheduling.common import (
    _get_rubber_player_keys,
    _get_tournament_now,
    _is_bye_match,
    get_court_names_list,
    get_court_windows,
    get_earliest_day_index,
    get_participant_player_keys,
    get_target_session,
    get_tournament_daily_schedule,
    parse_time_str,
)
from app.services.scheduling.progression import (
    _get_category_day_window,
    _get_category_days,
    _get_category_profile,
    detect_progression_violations,
)
from app.services.scheduling.recovery import calculate_player_recovery
from app.services.scheduling.window_resolver import get_match_scheduling_window

logger = logging.getLogger(__name__)
DONE_STATUSES = ("completed", "walkover", "retired", "bye", "cancelled")
ACTIVE_LOCKED_STATUSES = ("in_progress",) + DONE_STATUSES


def auto_schedule_tournament(
    tournament_id: int,
    now: datetime | None = None,
    planning_duration_override: int | None = None,
    dry_run: bool = False,
    strict_boundaries: bool = False,
    skip_tbd: bool = False,
) -> dict[str, Any]:
    """
    Globally schedule all pending top-level matches & rubbers in a tournament.
    Deterministic, non-destructive, respects per-court windows, per-category
    windows, progression profiles, independent rest & changeover gaps, and
    reports hard failures & optimization warnings.
    """
    detected_violations = detect_progression_violations(tournament_id)
    for v in detected_violations:
        logger.warning("Scheduler detected progression violation: %s", v)

    tournament = db.session.get(Tournament, tournament_id)
    if not tournament:
        return {"scheduled": 0, "hard_failures": [{"type": "NOT_FOUND"}], "feasible": False}

    categories = Category.query.filter_by(tournament_id=tournament_id).order_by(Category.id).all()
    if not categories and tournament.has_categories:
        return {
            "scheduled": 0,
            "hard_failures": [],
            "opt_warnings": [],
            "detected_violations": detected_violations,
            "feasible": True,
            "message": "No categories found",
        }

    # 1. Tournament Calendar Days
    start_d = tournament.start_date or (
        tournament.created_at.date() if tournament.created_at else date.today()
    )
    end_d = tournament.end_date or start_d
    if end_d < start_d:
        end_d = start_d
    tournament_days = [start_d + timedelta(days=i) for i in range((end_d - start_d).days + 1)]
    local_now = _get_tournament_now(tournament, now=now)

    # 2. Courts & Independent Gaps (zero hardcoded 45m rest floor!)
    daily_schedules = get_tournament_daily_schedule(tournament, tournament_days)
    max_courts = tournament.num_courts or 1
    for cat in categories:
        if (cat.num_courts or 1) > max_courts:
            max_courts = cat.num_courts or 1
    courts = get_court_names_list(tournament.court_names, max_courts)

    court_buffer = timedelta(
        minutes=tournament.court_buffer_minutes
        if tournament.court_buffer_minutes is not None
        else 6
    )
    player_rest_buffer = timedelta(0)
    league_ko_gap = timedelta(
        minutes=getattr(tournament, "league_ko_gap_minutes", None)
        if getattr(tournament, "league_ko_gap_minutes", None) is not None
        else 20
    )
    sf_final_rest = timedelta(
        minutes=getattr(tournament, "sf_final_rest_minutes", None)
        if getattr(tournament, "sf_final_rest_minutes", None) is not None
        else 30
    )
    third_place_gap = timedelta(
        minutes=getattr(tournament, "third_place_gap_minutes", None)
        if getattr(tournament, "third_place_gap_minutes", None) is not None
        else 30
    )
    presentation_gap = timedelta(
        minutes=getattr(tournament, "presentation_gap_minutes", None)
        if getattr(tournament, "presentation_gap_minutes", None) is not None
        else 15
    )
    evening_start_time = parse_time_str(
        getattr(tournament, "evening_session_start", "16:00"), default=time(16, 0)
    ) or time(16, 0)
    default_max_daily = None

    # 3. Validate Category Hard Windows & Championship Final-Day Feasibility
    cat_map: dict[int, Category] = {c.id: c for c in categories}
    hard_failures: list[dict[str, Any]] = []
    opt_warnings: list[str] = []
    cat_days_cache: dict[int | None, list[date]] = {None: list(tournament_days)}

    for cat in categories:
        c_days, err = _get_category_days(cat, tournament_days)
        if err:
            hard_failures.append(
                {
                    "type": "INVALID_CATEGORY_WINDOW",
                    "tournament_id": tournament_id,
                    "category": cat.name,
                    "reason": err,
                    "suggested_resolution": "Align category start_date/end_date with tournament dates.",
                }
            )
            cat_days_cache[cat.id] = []
            continue
        cat_days_cache[cat.id] = c_days
        profile = _get_category_profile(cat)
        if (
            profile == "championship"
            and (getattr(cat, "sf_final_day", False) or getattr(cat, "finals_final_day", True))
            and tournament_days[-1] not in c_days
        ):
            hard_failures.append(
                {
                    "type": "CHAMPIONSHIP_FINAL_DAY_CONFLICT",
                    "tournament_id": tournament_id,
                    "category": cat.name,
                    "reason": f"Championship category '{cat.name}' requires final-day ({tournament_days[-1]}) matches but ends on {c_days[-1]}.",
                    "suggested_resolution": "Extend category end_date to the final tournament day or switch profile.",
                }
            )

    # 4. Query Matches Deterministically (.order_by(Match.id))
    groups = {
        g.id: g
        for g in Group.query.join(Category).filter(Category.tournament_id == tournament_id).all()
    }
    all_top_matches = (
        Match.query.filter_by(tournament_id=tournament_id)
        .filter(Match.parent_match_id.is_(None))
        .options(
            db.joinedload(Match.participant1),
            db.joinedload(Match.participant2),
            db.selectinload(Match.sub_matches).joinedload(Match.participant1),
            db.selectinload(Match.sub_matches).joinedload(Match.participant2),
        )
        .order_by(Match.id)
        .all()
    )

    # Exclude DONE_STATUSES, in_progress, manual_lock, and completed/bye rows with NULL scheduled_time
    configured_cat_ids = {
        c.id for c in categories if getattr(c, "start_date", None) and getattr(c, "start_time", None)
    }
    skipped_unconfigured_cats: set[str] = set()
    unscheduled_details: list[dict[str, Any]] = []
    unscheduled_mappings: list[dict[str, Any]] = []
    matches_to_schedule = []
    for m in all_top_matches:
        if (
            m.status in ACTIVE_LOCKED_STATUSES
            or getattr(m, "manual_lock", False)
            or _is_bye_match(m)
        ):
            continue
        if m.category_id and m.category_id not in configured_cat_ids:
            cat_obj = cat_map.get(m.category_id)
            if cat_obj:
                skipped_unconfigured_cats.add(cat_obj.name)
            continue
        if (
            skip_tbd
            and m.match_type == "knockout"
            and (m.participant1_id is None or m.participant2_id is None)
        ):
            reason_tbd = "Awaiting confirmed participants from earlier round."
            m.unscheduled_reason = reason_tbd
            unscheduled_details.append({"match_id": m.id, "reason": reason_tbd})
            unscheduled_mappings.append({"id": m.id, "unscheduled_reason": reason_tbd})
            continue
        matches_to_schedule.append(m)
    if skipped_unconfigured_cats:
        opt_warnings.append(
            "Skipped categories without Start Date & Start Time: "
            + ", ".join(sorted(skipped_unconfigured_cats))
        )
    frozen_matches = [
        m
        for m in all_top_matches
        if (m.status in ACTIVE_LOCKED_STATUSES or getattr(m, "manual_lock", False))
        and m.scheduled_time is not None
        and m.court_name is not None
    ]

    if not matches_to_schedule:
        return {
            "scheduled": 0,
            "unscheduled": 0,
            "overflow_matches": [],
            "hard_failures": hard_failures,
            "opt_warnings": opt_warnings,
            "detected_violations": detected_violations,
            "feasible": len(hard_failures) == 0,
            "days": len(tournament_days),
            "courts": courts,
            "message": "No uncompleted unlocked matches to schedule",
        }

    # 5. Scoped max_rounds per (category_id, match_type, bracket_type)
    max_rounds_by_scope: dict[tuple, int] = {}
    for m in all_top_matches:
        sk = (m.category_id, m.match_type, m.bracket_type or "main")
        if sk not in max_rounds_by_scope or m.round > max_rounds_by_scope[sk]:
            max_rounds_by_scope[sk] = m.round

    def _is_final_like(m: Match) -> bool:
        sk = (m.category_id, m.match_type, m.bracket_type or "main")
        max_r = max_rounds_by_scope.get(sk, 1)
        return m.match_type == "knockout" and (
            getattr(m, "match_stage", None) in ("final", "semifinal", "third_place")
            or (max_r >= 2 and m.round >= max_r - 1)
        )

    def match_priority_key(m: Match) -> tuple:
        cat = cat_map.get(m.category_id)
        profile = _get_category_profile(cat)
        c_days = cat_days_cache.get(m.category_id, tournament_days) or tournament_days
        sk = (m.category_id, m.match_type, m.bracket_type or "main")
        max_r = max_rounds_by_scope.get(sk, 1)

        # Profile priority: Early Completion first -> Standard -> Championship SFs/Finals last
        if profile == "championship" and _is_final_like(m):
            prof_prio = 2
        elif profile == "early_completion":
            prof_prio = 0
        else:
            prof_prio = 1

        type_prio = 0 if m.match_type in ("group_stage", "round_robin") else 1
        target_day_idx = (
            get_earliest_day_index(m.round, max_r, len(c_days)) if m.match_type == "knockout" else 0
        )
        is_doubles = 1 if (cat and "doubles" in (cat.format or "")) else 0
        # 3rd-place must precede Final within the same round
        is_tp = (
            getattr(m, "match_stage", None) == "third_place"
            or m.match_type == "third_place"
            or m.bracket_type == "third_place"
        )
        stage_sub = -1 if is_tp else 0
        return (
            prof_prio,
            target_day_idx,
            m.category_id or 0,
            type_prio,
            m.round,
            stage_sub,
            m.group_id or 0,
            is_doubles,
            m.match_number,
            m.id,
        )

    sorted_matches = sorted(matches_to_schedule, key=match_priority_key)

    # 6. Scheduling State Tables
    court_next_available: dict[date, dict[str, datetime]] = {}
    court_closing_dt: dict[date, dict[str, datetime]] = {}
    day_closed_flags: dict[date, bool] = {}

    for d in tournament_days:
        d_start = daily_schedules[d]["start"]
        d_end = daily_schedules[d]["end"]
        if d_start >= d_end:
            logger.warning(
                "Tournament day %s has start %s >= end %s; treating as closed.", d, d_start, d_end
            )
            day_closed_flags[d] = True
        else:
            day_closed_flags[d] = False

        cw = get_court_windows(tournament, courts, d_start, d_end)
        court_next_available[d] = {}
        court_closing_dt[d] = {}
        for c in courts:
            c_open = cw[c]["open"]
            c_close = cw[c]["close"]
            court_next_available[d][c] = datetime.combine(d, c_open)
            court_closing_dt[d][c] = datetime.combine(d, c_close)

    player_next_available: dict[tuple[date, str], datetime] = {}
    player_match_history: dict[str, list[dict[str, Any]]] = {}

    def _set_player_ready(day: date, pk: str, ready_dt: datetime) -> None:
        prev = player_next_available.get((day, pk))
        if prev is None or ready_dt > prev:
            player_next_available[(day, pk)] = ready_dt
        if ready_dt.date() > day:
            prev_next = player_next_available.get((ready_dt.date(), pk))
            if prev_next is None or ready_dt > prev_next:
                player_next_available[(ready_dt.date(), pk)] = ready_dt
    team_next_available: dict[int, datetime] = {}
    player_daily_count: dict[date, dict[str, int]] = {d: {} for d in tournament_days}
    player_cat_daily_count: dict[date, dict[int | None, dict[str, int]]] = {
        d: {} for d in tournament_days
    }
    round_ready_at: dict[tuple, datetime] = {}
    group_final_start_times: dict[int, datetime] = {}
    category_league_end_time: dict[int, datetime] = {}
    last_final_end_on_day: dict[date, datetime] = {}

    recovery_policy: dict[str, Any] = {
        "base_rest_minutes": tournament.min_rest_minutes
        if tournament.min_rest_minutes is not None
        else 15,
        "sf_final_rest_minutes": getattr(tournament, "sf_final_rest_minutes", None) or 30,
    }

    team_members_map: dict[int, list[int]] = {}
    for pid, part_id in (
        db.session.query(TeamMember.player_id, TeamMember.participant_id)
        .join(Participant, TeamMember.participant_id == Participant.id)
        .filter(Participant.tournament_id == tournament_id, TeamMember.player_id.isnot(None))
        .all()
    ):
        team_members_map.setdefault(part_id, []).append(pid)

    # Seed from frozen matches (completed + in_progress + manual_lock) using actual_end_time when set
    for fm in frozen_matches:
        fm_date = fm.scheduled_date or fm.scheduled_time.date()
        fm_cat = cat_map.get(fm.category_id)
        fm_dur = (
            planning_duration_override
            or (getattr(fm_cat, "planning_duration_minutes", None) if fm_cat else None)
            or (fm_cat.avg_match_duration if fm_cat else None)
            or tournament.avg_match_duration
            or 45
        )
        fm_end = (
            fm.actual_end_time
            or fm.scheduled_end_time
            or (fm.scheduled_time + timedelta(minutes=fm_dur))
        )
        if fm_date in court_next_available and fm.court_name in court_next_available[fm_date]:
            court_next_available[fm_date][fm.court_name] = max(
                court_next_available[fm_date][fm.court_name],
                fm_end + court_buffer,
            )

        p_keys = get_participant_player_keys(
            fm.participant1, team_members_map=team_members_map
        ).union(get_participant_player_keys(fm.participant2, team_members_map=team_members_map))
        for pk in p_keys:
            player_match_history.setdefault(pk, []).append(
                {
                    "actual_start_time": fm.actual_start_time or fm.scheduled_time,
                    "actual_end_time": fm.actual_end_time,
                    "scheduled_time": fm.scheduled_time,
                    "scheduled_end_time": fm_end,
                    "actual_duration_minutes": getattr(fm, "actual_duration_minutes", None),
                    "estimated_duration_minutes": fm_dur,
                    "format": (fm_cat.format if fm_cat else None),
                }
            )
            day_hist = [
                pm
                for pm in player_match_history[pk]
                if (pm.get("actual_end_time") or pm.get("scheduled_end_time")).date() == fm_date
            ]
            rec = calculate_player_recovery(
                pk,
                day_hist,
                None,
                recovery_policy,
                getattr(fm_cat, "recovery_override_json", None) if fm_cat else None,
            )
            p_ready = rec["next_eligible_time"] or (fm_end + player_rest_buffer)
            _set_player_ready(fm_date, pk, p_ready)
            if fm_date in player_daily_count:
                player_daily_count[fm_date][pk] = player_daily_count[fm_date].get(pk, 0) + 1
                cat_bucket = player_cat_daily_count[fm_date].setdefault(fm.category_id, {})
                cat_bucket[pk] = cat_bucket.get(pk, 0) + 1

        if getattr(fm, "sub_matches", None):
            for tid in (fm.participant1_id, fm.participant2_id):
                if tid:
                    t_ready = fm_end + player_rest_buffer
                    if tid not in team_next_available or t_ready > team_next_available[tid]:
                        team_next_available[tid] = t_ready

        # Also seed from frozen child rubbers
        for rb in getattr(fm, "sub_matches", []) or []:
            rb_end = rb.actual_end_time or rb.scheduled_end_time or fm_end
            if fm_date in court_next_available and rb.court_name in court_next_available[fm_date]:
                court_next_available[fm_date][rb.court_name] = max(
                    court_next_available[fm_date][rb.court_name],
                    rb_end + court_buffer,
                )
            for pk in _get_rubber_player_keys(rb, team_members_map=team_members_map):
                _set_player_ready(fm_date, pk, rb_end + player_rest_buffer)

        rk = (fm.category_id, fm.match_type, fm.bracket_type or "main", fm.round)
        round_ready_at[rk] = max(round_ready_at.get(rk, datetime.min), fm_end)

        # P1-1: Seed league end time ONLY from DONE_STATUSES league matches
        if (
            fm.category_id
            and fm.match_type in ("group_stage", "round_robin")
            and fm.status in DONE_STATUSES
        ):
            category_league_end_time[fm.category_id] = max(
                category_league_end_time.get(fm.category_id, datetime.min), fm_end
            )

    match_updates: list[dict[str, Any]] = []
    overflow_match_ids: list[int] = []
    scheduled_count = 0

    def commit_placement(
        m: Match,
        day: date,
        court_name: str,
        start_dt: datetime,
        end_dt: datetime,
        is_nb: bool,
        is_overflow: bool,
        p_keys: set[str],
    ) -> None:
        nonlocal scheduled_count
        m.scheduled_time = start_dt
        m.scheduled_date = day
        m.scheduled_end_time = end_dt
        m.court_name = court_name
        m.is_not_before = is_nb
        m.overflow = is_overflow
        m.unscheduled_reason = None

        if is_overflow:
            overflow_match_ids.append(m.id)
            logger.warning(
                "Match #%s (id=%s) placed in overflow on %s %s @ %s",
                m.match_number,
                m.id,
                day,
                court_name,
                start_dt.strftime("%H:%M"),
            )

        if day in court_next_available and court_name in court_next_available[day]:
            court_next_available[day][court_name] = max(
                court_next_available[day][court_name], end_dt + court_buffer
            )

        m_cat = cat_map.get(m.category_id)
        m_dur_est = int((end_dt - start_dt).total_seconds() // 60)
        for pk in p_keys:
            player_match_history.setdefault(pk, []).append(
                {
                    "scheduled_time": start_dt,
                    "scheduled_end_time": end_dt,
                    "estimated_duration_minutes": m_dur_est,
                    "format": (m_cat.format if m_cat else None),
                }
            )
            day_hist = [
                pm
                for pm in player_match_history[pk]
                if (pm.get("actual_end_time") or pm.get("scheduled_end_time")).date() == day
            ]
            rec = calculate_player_recovery(
                pk,
                day_hist,
                None,
                recovery_policy,
                getattr(m_cat, "recovery_override_json", None) if m_cat else None,
            )
            p_ready = rec["next_eligible_time"] or (end_dt + player_rest_buffer)
            _set_player_ready(day, pk, p_ready)
            if day in player_daily_count:
                player_daily_count[day][pk] = player_daily_count[day].get(pk, 0) + 1
                cat_bucket = player_cat_daily_count[day].setdefault(m.category_id, {})
                cat_bucket[pk] = cat_bucket.get(pk, 0) + 1

        if getattr(m, "sub_matches", None):
            for tid in (m.participant1_id, m.participant2_id):
                if tid:
                    t_ready = end_dt + player_rest_buffer
                    if tid not in team_next_available or t_ready > team_next_available[tid]:
                        team_next_available[tid] = t_ready

        rk = (m.category_id, m.match_type, m.bracket_type or "main", m.round)
        round_ready_at[rk] = max(round_ready_at.get(rk, datetime.min), end_dt)

        if (
            getattr(m, "is_final_group_round", False)
            and m.group_id
            and m.group_id not in group_final_start_times
        ):
            group_final_start_times[m.group_id] = start_dt

        if m.category_id and m.match_type in ("group_stage", "round_robin"):
            category_league_end_time[m.category_id] = max(
                category_league_end_time.get(m.category_id, datetime.min), end_dt
            )

        if getattr(m, "match_stage", None) == "final":
            last_final_end_on_day[day] = max(last_final_end_on_day.get(day, datetime.min), end_dt)

        match_updates.append(
            {
                "id": m.id,
                "scheduled_time": start_dt,
                "scheduled_date": day,
                "scheduled_end_time": end_dt,
                "court_name": court_name,
                "is_not_before": is_nb,
                "overflow": is_overflow,
                "unscheduled_reason": None,
            }
        )
        scheduled_count += 1

    # 7. Main Scheduling Loop
    for match in sorted_matches:
        cat = cat_map.get(match.category_id) if match.category_id else None
        if cat and not cat_days_cache.get(cat.id):
            continue

        sk = (match.category_id, match.match_type, match.bracket_type or "main")
        win = get_match_scheduling_window(
            match,
            cat,
            tournament,
            tournament_days=tournament_days,
            default_courts=courts,
            max_round=max_rounds_by_scope.get(sk),
        )
        if win.error:
            match.unscheduled_reason = win.error
            unscheduled_details.append({"match_id": match.id, "reason": win.error})
            continue

        dur_mins = (
            planning_duration_override
            or win.estimated_duration_minutes
            or (getattr(cat, "planning_duration_minutes", None) if cat else None)
            or (cat.avg_match_duration if cat else None)
            or tournament.avg_match_duration
            or 45
        )
        match_duration = timedelta(minutes=dur_mins)
        p_keys = get_participant_player_keys(
            match.participant1, team_members_map=team_members_map
        ).union(get_participant_player_keys(match.participant2, team_members_map=team_members_map))

        c_days = list(win.valid_days or cat_days_cache.get(match.category_id, tournament_days))
        if local_now is not None:
            c_days = [d for d in c_days if d >= local_now.date()]
            if not c_days:
                c_days = [
                    (win.valid_days or cat_days_cache.get(match.category_id, tournament_days))[-1]
                ]

        sk = (match.category_id, match.match_type, match.bracket_type or "main")
        max_r = max_rounds_by_scope.get(sk, 1)
        profile = _get_category_profile(cat)
        m_stage = getattr(match, "match_stage", None)
        if not m_stage:
            if match.match_type == "third_place" or match.bracket_type == "third_place":
                m_stage = "third_place"
            elif match.match_type == "knockout" and max_r >= 1 and match.round == max_r:
                m_stage = "final"
            elif match.match_type == "knockout" and max_r >= 2 and match.round == max_r - 1:
                m_stage = "semifinal"

        # Target days based on progression profile & format (no min_day_idx = round - 1!)
        if (
            profile == "championship"
            and (
                (m_stage == "final" and getattr(cat, "finals_final_day", True))
                or (m_stage == "semifinal" and getattr(cat, "sf_final_day", False))
                or (m_stage == "third_place" and getattr(cat, "finals_final_day", True))
            )
            and tournament_days[-1] in c_days
        ):
            target_days = [tournament_days[-1]]
        elif profile == "early_completion" and len(c_days) > 1:
            non_final = [d for d in c_days if d < tournament_days[-1]]
            fin = [d for d in c_days if d == tournament_days[-1]]
            target_days = non_final + fin
        elif len(c_days) > 1 and match.match_type == "knockout":
            min_idx = get_earliest_day_index(match.round, max_r, len(c_days))
            target_days = c_days[min_idx:]
        elif len(c_days) > 1 and match.match_type == "round_robin":
            min_idx = get_earliest_day_index(match.round, max_r, len(c_days))
            target_days = c_days[min_idx:]
        else:
            target_days = c_days

        # Earliest start floor
        earliest_time = datetime.min
        if local_now is not None:
            earliest_time = max(earliest_time, local_now)
        if cat and cat.start_date_time:
            earliest_time = max(earliest_time, cat.start_date_time)

        prev_rk = (
            match.category_id,
            match.match_type,
            match.bracket_type or "main",
            match.round - 1,
        )
        is_single_day_cat = bool(
            cat and cat.start_date and (cat.end_date or cat.start_date) == cat.start_date
        )
        if match.round > 1 and prev_rk in round_ready_at:
            gap = timedelta(0) if is_single_day_cat else (sf_final_rest if m_stage == "final" else player_rest_buffer)
            earliest_time = max(earliest_time, round_ready_at[prev_rk] + gap)

        if m_stage == "final":
            # Check if a 3rd-place match in this category has already been scheduled
            for om in all_top_matches:
                if (
                    om.category_id == match.category_id
                    and (
                        getattr(om, "match_stage", None) == "third_place"
                        or om.match_type == "third_place"
                        or om.bracket_type == "third_place"
                    )
                    and om.scheduled_end_time is not None
                ):
                    earliest_time = max(earliest_time, om.scheduled_end_time + third_place_gap)

        grp = groups.get(match.group_id) if match.group_id else None
        if grp and grp.start_time and target_days:
            gt = parse_time_str(grp.start_time, default=None)
            if gt:
                earliest_time = max(earliest_time, datetime.combine(target_days[0], gt))

        if (
            getattr(match, "is_final_group_round", False)
            and match.group_id
            and match.group_id in group_final_start_times
        ):
            earliest_time = max(earliest_time, group_final_start_times[match.group_id])

        if match.match_type == "knockout" and match.category_id in category_league_end_time:
            lg_end = category_league_end_time[match.category_id]
            earliest_time = max(earliest_time, lg_end + league_ko_gap)
            filtered_days = [d for d in target_days if d >= lg_end.date()]
            if filtered_days:
                target_days = filtered_days

        # Determine candidate courts respecting assigned_courts / stage / category num_courts
        allowed_courts = list(win.allowed_courts or courts)
        if grp and grp.assigned_courts:
            grp_c = [
                c.strip()
                for c in grp.assigned_courts.split(",")
                if c.strip() and c.strip() in courts
            ]
            if grp_c:
                allowed_courts = grp_c

        # Prefer championship_final_court (e.g. Court 1) for Finals
        champ_court = getattr(tournament, "championship_final_court", None) or "Court 1"

        # Child Rubber Block Scheduling (P1-6 + Section 8 Simultaneous Tie Scheduling)
        sub_matches = sorted(
            getattr(match, "sub_matches", []) or [], key=lambda r: (r.rubber_number or 0, r.id)
        )
        if sub_matches:
            k_rubbers = len(sub_matches)
            intra_seen: set[str] = set()
            intra_disjoint = True
            all_tie_keys: set[str] = set()
            for rb in sub_matches:
                # Check intra-tie player disjointness using explicitly allotted rubber players
                # (unallotted rubbers fall back to team captain on Participant, which would falsely collide)
                explicit_rks = {
                    f"player_{pid}"
                    for pid in (
                        rb.p1_player1_id,
                        rb.p1_player2_id,
                        rb.p2_player1_id,
                        rb.p2_player2_id,
                    )
                    if pid
                }
                if explicit_rks and intra_seen.intersection(explicit_rks):
                    intra_disjoint = False
                intra_seen.update(explicit_rks)
                all_tie_keys.update(_get_rubber_player_keys(rb, team_members_map=team_members_map))

            team_mode = (
                getattr(cat, "team_scheduling_mode", None) if cat else None
            ) or "simultaneous_preferred"
            sim_placed = False
            can_try_sim = (
                intra_disjoint
                and team_mode != "always_sequential"
                and (team_mode != "always_simultaneous" or len(allowed_courts) >= k_rubbers)
            )
            if can_try_sim:
                for current_day in target_days:
                    if day_closed_flags.get(current_day, False):
                        continue
                    eff_s, eff_e = _get_category_day_window(
                        cat,
                        current_day,
                        daily_schedules[current_day]["start"],
                        daily_schedules[current_day]["end"],
                    )
                    if win.daily_start:
                        eff_s = max(eff_s, win.daily_start)
                    if win.daily_end:
                        eff_e = min(eff_e, win.daily_end)
                    if eff_s >= eff_e:
                        continue
                    day_start_dt = datetime.combine(current_day, eff_s)
                    day_end_dt = datetime.combine(current_day, eff_e)
                    if earliest_time.date() > current_day:
                        continue

                    open_c = [
                        c
                        for c in allowed_courts
                        if court_closing_dt[current_day][c] - match_duration >= day_start_dt
                    ]
                    needed_c = (
                        k_rubbers
                        if team_mode == "always_simultaneous"
                        else min(k_rubbers, len(open_c))
                    )
                    if not open_c or len(open_c) < needed_c:
                        continue
                    chosen_c = sorted(open_c, key=lambda c: court_next_available[current_day][c])[
                        :needed_c
                    ]
                    sim_start = max(
                        day_start_dt,
                        *(court_next_available[current_day][c] for c in chosen_c),
                    )
                    if earliest_time.date() == current_day:
                        sim_start = max(sim_start, earliest_time)
                    for tid in (match.participant1_id, match.participant2_id):
                        if (
                            tid
                            and tid in team_next_available
                            and team_next_available[tid].date() == current_day
                        ):
                            sim_start = max(sim_start, team_next_available[tid])
                    for pk in all_tie_keys:
                        p_ready_dt = player_next_available.get((current_day, pk))
                        if p_ready_dt is not None:
                            sim_start = max(sim_start, p_ready_dt)
                    sim_end = sim_start + match_duration
                    if sim_end <= day_end_dt and all(
                        sim_end <= court_closing_dt[current_day][c] for c in chosen_c
                    ):
                        is_nb = sim_start > day_start_dt
                        commit_placement(
                            match,
                            current_day,
                            chosen_c[0],
                            sim_start,
                            sim_end,
                            is_nb,
                            False,
                            all_tie_keys,
                        )
                        court_rubber_counts: dict[str, int] = {}
                        for idx, rb in enumerate(sub_matches):
                            rc = chosen_c[idx % len(chosen_c)]
                            court_rubber_counts[rc] = court_rubber_counts.get(rc, 0) + 1
                            rb.scheduled_time = sim_start
                            rb.scheduled_date = current_day
                            rb.scheduled_end_time = sim_end
                            rb.court_name = rc
                            rb.is_not_before = is_nb
                            match_updates.append(
                                {
                                    "id": rb.id,
                                    "scheduled_time": sim_start,
                                    "scheduled_date": current_day,
                                    "scheduled_end_time": sim_end,
                                    "court_name": rc,
                                    "is_not_before": is_nb,
                                    "overflow": False,
                                }
                            )
                        for rc, cnt in court_rubber_counts.items():
                            next_c_dt = sim_start + cnt * (match_duration + court_buffer)
                            court_next_available[current_day][rc] = max(
                                court_next_available[current_day][rc], next_c_dt
                            )
                        sim_placed = True
                        break

            if not sim_placed and strict_boundaries and team_mode == "always_simultaneous":
                match.unscheduled_reason = (
                    "Insufficient courts or disjoint players for simultaneous team rubbers."
                )
                unscheduled_details.append(
                    {"match_id": match.id, "reason": match.unscheduled_reason}
                )
                continue

            if not sim_placed:
                # Stagger rubbers sequentially (no idx % len(courts) wraparound!)
                tie_start_min: datetime | None = None
                tie_end_max: datetime | None = None
                tie_day: date | None = None
                tie_court: str | None = None
                for rb in sub_matches:
                    rks = _get_rubber_player_keys(rb, team_members_map=team_members_map)
                    rb_placed = False
                    for current_day in target_days:
                        if day_closed_flags.get(current_day, False):
                            continue
                        eff_s, eff_e = _get_category_day_window(
                            cat,
                            current_day,
                            daily_schedules[current_day]["start"],
                            daily_schedules[current_day]["end"],
                        )
                        if win.daily_start:
                            eff_s = max(eff_s, win.daily_start)
                        if win.daily_end:
                            eff_e = min(eff_e, win.daily_end)
                        if eff_s >= eff_e or earliest_time.date() > current_day:
                            continue
                        day_start_dt = datetime.combine(current_day, eff_s)
                        day_end_dt = datetime.combine(current_day, eff_e)
                        for rc in sorted(
                            allowed_courts, key=lambda c: court_next_available[current_day][c]
                        ):
                            s_dt = max(court_next_available[current_day][rc], day_start_dt)
                            if earliest_time.date() == current_day:
                                s_dt = max(s_dt, earliest_time)
                            for pk in rks:
                                p_ready_dt = player_next_available.get((current_day, pk))
                                if p_ready_dt is not None:
                                    s_dt = max(s_dt, p_ready_dt)
                            e_dt = s_dt + match_duration
                            if e_dt <= day_end_dt and e_dt <= court_closing_dt[current_day][rc]:
                                rb.scheduled_time = s_dt
                                rb.scheduled_date = current_day
                                rb.scheduled_end_time = e_dt
                                rb.court_name = rc
                                rb.is_not_before = s_dt > day_start_dt
                                court_next_available[current_day][rc] = e_dt + court_buffer
                                for pk in rks:
                                    _set_player_ready(current_day, pk, e_dt + player_rest_buffer)
                                match_updates.append(
                                    {
                                        "id": rb.id,
                                        "scheduled_time": s_dt,
                                        "scheduled_date": current_day,
                                        "scheduled_end_time": e_dt,
                                        "court_name": rc,
                                        "is_not_before": rb.is_not_before,
                                        "overflow": False,
                                    }
                                )
                                tie_day = tie_day or current_day
                                tie_court = tie_court or rc
                                tie_start_min = min(tie_start_min, s_dt) if tie_start_min else s_dt
                                tie_end_max = max(tie_end_max, e_dt) if tie_end_max else e_dt
                                rb_placed = True
                                break
                        if rb_placed:
                            break
                    if not rb_placed:
                        fd = target_days[-1]
                        rc = allowed_courts[0]
                        s_dt = max(
                            court_next_available[fd][rc],
                            datetime.combine(fd, daily_schedules[fd]["start"]),
                        )
                        e_dt = s_dt + match_duration
                        rb.scheduled_time = s_dt
                        rb.scheduled_date = fd
                        rb.scheduled_end_time = e_dt
                        rb.court_name = rc
                        rb.is_not_before = True
                        rb.overflow = True
                        court_next_available[fd][rc] = e_dt + court_buffer
                        tie_day = tie_day or fd
                        tie_court = tie_court or rc
                        tie_start_min = min(tie_start_min, s_dt) if tie_start_min else s_dt
                        tie_end_max = max(tie_end_max, e_dt) if tie_end_max else e_dt
                        match_updates.append(
                            {
                                "id": rb.id,
                                "scheduled_time": s_dt,
                                "scheduled_date": fd,
                                "scheduled_end_time": e_dt,
                                "court_name": rc,
                                "is_not_before": True,
                                "overflow": True,
                            }
                        )
                if tie_day and tie_start_min and tie_end_max and tie_court:
                    commit_placement(
                        match,
                        tie_day,
                        tie_court,
                        tie_start_min,
                        tie_end_max,
                        True,
                        any(getattr(r, "overflow", False) for r in sub_matches),
                        set(),
                    )
            continue

        # Standard Single / Doubles Placement (max_matches_per_player_day restriction removed)
        cat_max_daily = None
        assigned = False
        target_session = (
            get_target_session(match.round, max_r, len(c_days))
            if match.match_type == "knockout"
            else "day"
        )

        for current_day in target_days:
            if day_closed_flags.get(current_day, False):
                continue
            if earliest_time.date() > current_day:
                continue

            if p_keys:
                if default_max_daily is not None and any(
                    player_daily_count[current_day].get(pk, 0) >= default_max_daily for pk in p_keys
                ):
                    continue
                if cat_max_daily is not None:
                    c_bucket = player_cat_daily_count[current_day].get(match.category_id, {})
                    if any(c_bucket.get(pk, 0) >= cat_max_daily for pk in p_keys):
                        continue

            eff_s, eff_e = _get_category_day_window(
                cat,
                current_day,
                daily_schedules[current_day]["start"],
                daily_schedules[current_day]["end"],
            )
            if win.daily_start:
                eff_s = max(eff_s, win.daily_start)
            if win.daily_end:
                eff_e = min(eff_e, win.daily_end)
            if eff_s >= eff_e:
                continue
            day_start_dt = datetime.combine(current_day, eff_s)
            day_end_dt = datetime.combine(current_day, eff_e)
            eve_start_dt = datetime.combine(current_day, evening_start_time)

            # Court preference: Court 1 for Championship Finals, else best-fit / earliest free
            if m_stage == "final" and profile == "championship" and champ_court in allowed_courts:
                sorted_courts = sorted(
                    allowed_courts,
                    key=lambda c: (
                        0 if c == champ_court else 1,
                        court_next_available[current_day][c],
                    ),
                )
            else:
                sorted_courts = sorted(
                    allowed_courts, key=lambda c: court_next_available[current_day][c]
                )

            prefer_evening = (
                target_session == "evening"
                and earliest_time <= eve_start_dt
                and eve_start_dt + match_duration <= day_end_dt
            )
            session_floors = [eve_start_dt, day_start_dt] if prefer_evening else [day_start_dt]

            for floor_dt in session_floors:
                # Best-fit court selection: prefer court whose ready time is closest to floor_dt without exceeding
                for court_name in sorted_courts:
                    s_dt = max(court_next_available[current_day][court_name], floor_dt)
                    if earliest_time.date() == current_day:
                        s_dt = max(s_dt, earliest_time)
                    if m_stage == "final" and current_day in last_final_end_on_day:
                        s_dt = max(s_dt, last_final_end_on_day[current_day] + presentation_gap)
                    for pk in p_keys:
                        p_ready_dt = player_next_available.get((current_day, pk))
                        if p_ready_dt is not None:
                            s_dt = max(s_dt, p_ready_dt)
                    e_dt = s_dt + match_duration
                    if e_dt <= day_end_dt and e_dt <= court_closing_dt[current_day][court_name]:
                        is_nb = s_dt > day_start_dt
                        commit_placement(
                            match, current_day, court_name, s_dt, e_dt, is_nb, False, p_keys
                        )
                        assigned = True
                        break
                if assigned:
                    break
            if assigned:
                break

        if not assigned:
            if strict_boundaries:
                reason = (
                    f"No valid slot within '{cat.name if cat else 'Tournament'}' window "
                    f"({target_days[0]}..{target_days[-1]})."
                )
                match.scheduled_time = None
                match.scheduled_date = None
                match.scheduled_end_time = None
                match.court_name = None
                match.unscheduled_reason = reason
                unscheduled_details.append({"match_id": match.id, "reason": reason})
                unscheduled_mappings.append(
                    {
                        "id": match.id,
                        "scheduled_time": None,
                        "scheduled_date": None,
                        "scheduled_end_time": None,
                        "court_name": None,
                        "unscheduled_reason": reason,
                    }
                )
                continue
            # Constraint-aware fallback (P1-5)
            fb_day = (
                max(target_days[-1], earliest_time.date())
                if earliest_time != datetime.min
                else target_days[-1]
            )
            if fb_day not in court_next_available:
                fb_day = target_days[-1]
            best_c = min(allowed_courts, key=lambda c: court_next_available[fb_day][c])
            fb_start = max(
                court_next_available[fb_day][best_c],
                datetime.combine(fb_day, daily_schedules[fb_day]["start"]),
            )
            if earliest_time.date() == fb_day:
                fb_start = max(fb_start, earliest_time)
            for pk in p_keys:
                p_ready_dt = player_next_available.get((fb_day, pk))
                if p_ready_dt is not None:
                    fb_start = max(fb_start, p_ready_dt)
            if not p_keys and getattr(match, "sub_matches", None):
                pass
            fb_end = fb_start + match_duration
            commit_placement(match, fb_day, best_c, fb_start, fb_end, True, True, p_keys)

    if dry_run:
        db.session.rollback()
    else:
        if match_updates:
            db.session.bulk_update_mappings(Match, match_updates)
        if unscheduled_mappings:
            db.session.bulk_update_mappings(Match, unscheduled_mappings)
        tournament.schedule_version = (getattr(tournament, "schedule_version", 1) or 1) + 1
        db.session.expire_all()
        db.session.commit()

    # Check early completion warnings
    for cat in categories:
        if _get_category_profile(cat) == "early_completion" and len(tournament_days) > 1:
            if any(
                m.category_id == cat.id and m.scheduled_date == tournament_days[-1]
                for m in matches_to_schedule
            ):
                opt_warnings.append(
                    f"Early-completion category '{cat.name}' has matches on final day {tournament_days[-1]}."
                )

    return {
        "scheduled": scheduled_count,
        "unscheduled": len(matches_to_schedule) - scheduled_count + len(unscheduled_details),
        "unscheduled_details": unscheduled_details,
        "overflow_matches": overflow_match_ids,
        "hard_failures": hard_failures,
        "opt_warnings": opt_warnings,
        "detected_violations": detected_violations,
        "feasible": len(hard_failures) == 0 and (not strict_boundaries or not unscheduled_details),
        "days": len(tournament_days),
        "courts": courts,
        "schedule_version": getattr(tournament, "schedule_version", 1),
        "message": f"Successfully scheduled {scheduled_count} matches across {len(tournament_days)} day(s) with anti-clash protection.",
    }


def auto_schedule_category(category_id: int) -> dict[str, Any]:
    """Trigger global tournament scheduling for a category's parent tournament."""
    category = db.session.get(Category, category_id)
    if not category:
        return {"scheduled": 0, "message": "Category not found"}
    return auto_schedule_tournament(category.tournament_id)


def apply_weather_delay(
    tournament_id: int, delay_minutes: int, court_filter: str | None = None
) -> int:
    """
    Shift pending (non-in_progress, non-done) matches and their child rubbers by +delay_minutes,
    setting manual_lock=True so subsequent reschedules preserve the delay, and marking
    overflow=True if shifted past the court closing time.
    """
    tourn = db.session.get(Tournament, tournament_id)
    shift = timedelta(minutes=delay_minutes)
    query = (
        Match.query.filter_by(tournament_id=tournament_id, parent_match_id=None)
        .filter(Match.status == "pending", Match.scheduled_time.isnot(None))
        .options(db.selectinload(Match.sub_matches))
    )
    if court_filter:
        query = query.filter_by(court_name=court_filter)

    matches = query.all()
    daily_cache: dict[date, datetime] = {}
    for m in matches:
        m.scheduled_time = m.scheduled_time + shift
        if m.scheduled_end_time:
            m.scheduled_end_time = m.scheduled_end_time + shift
        m.scheduled_date = m.scheduled_time.date()
        m.is_not_before = True
        m.manual_lock = True

        # Mark overflow if shifted past court closing time
        m_end = m.scheduled_end_time or (m.scheduled_time + timedelta(minutes=45))
        if tourn and m.scheduled_date not in daily_cache:
            d_sched = get_tournament_daily_schedule(tourn, [m.scheduled_date]).get(m.scheduled_date)
            if d_sched:
                daily_cache[m.scheduled_date] = datetime.combine(m.scheduled_date, d_sched["end"])
        close_dt = daily_cache.get(m.scheduled_date)
        is_ov = bool(close_dt and m_end > close_dt)
        if is_ov:
            m.overflow = True

        for rb in m.sub_matches or []:
            if rb.scheduled_time:
                rb.scheduled_time = rb.scheduled_time + shift
            if rb.scheduled_end_time:
                rb.scheduled_end_time = rb.scheduled_end_time + shift
            rb.scheduled_date = m.scheduled_date
            rb.is_not_before = True
            rb.manual_lock = True
            if is_ov:
                rb.overflow = True

    if tourn:
        tourn.schedule_version = (getattr(tourn, "schedule_version", 1) or 1) + 1
    db.session.commit()
    return len(matches)


def reassign_match_court(
    match_id: int,
    new_court_name: str,
    new_time: datetime | None = None,
    validate: bool = False,
) -> bool:
    """
    Move a match (and child rubbers) to another court immediately, updating end_time,
    is_not_before, and manual_lock. When validate=True, rejects court/player overlaps
    respecting court_buffer_minutes and min_rest_minutes.
    """
    match = db.session.get(Match, match_id)
    if not match:
        return False
    dur = (
        (match.scheduled_end_time - match.scheduled_time)
        if (match.scheduled_time and match.scheduled_end_time)
        else timedelta(minutes=45)
    )
    target_time = new_time or match.scheduled_time
    if validate and target_time and match.tournament_id:
        tourn = db.session.get(Tournament, match.tournament_id)
        court_buf = timedelta(
            minutes=tourn.court_buffer_minutes
            if (tourn and tourn.court_buffer_minutes is not None)
            else 6
        )
        rest_buf = timedelta(
            minutes=tourn.min_rest_minutes
            if (tourn and tourn.min_rest_minutes is not None)
            else 15
        )
        target_end = target_time + dur
        target_date = target_time.date()
        others = (
            Match.query.filter_by(tournament_id=match.tournament_id, parent_match_id=None)
            .filter(Match.id != match.id, Match.scheduled_time.isnot(None))
            .all()
        )
        my_keys = get_participant_player_keys(match.participant1).union(
            get_participant_player_keys(match.participant2)
        )
        for om in others:
            if (om.scheduled_date or om.scheduled_time.date()) != target_date:
                continue
            om_end = om.scheduled_end_time or (om.scheduled_time + dur)
            if (
                om.court_name == new_court_name
                and target_time < om_end + court_buf
                and target_end + court_buf > om.scheduled_time
            ):
                return False
            if my_keys:
                om_keys = get_participant_player_keys(om.participant1).union(
                    get_participant_player_keys(om.participant2)
                )
                if (
                    my_keys.intersection(om_keys)
                    and target_time < om_end + rest_buf
                    and target_end + rest_buf > om.scheduled_time
                ):
                    return False

    match.court_name = new_court_name
    match.manual_lock = True
    match.unscheduled_reason = None
    if new_time:
        match.scheduled_time = new_time
        match.scheduled_date = new_time.date()
        match.scheduled_end_time = new_time + dur
        match.is_not_before = True
    for rb in getattr(match, "sub_matches", []) or []:
        rb.court_name = new_court_name
        rb.manual_lock = True
        if new_time:
            rb.scheduled_time = new_time
            rb.scheduled_date = new_time.date()
            rb.scheduled_end_time = new_time + dur
            rb.is_not_before = True
    if match.tournament_id:
        tourn = db.session.get(Tournament, match.tournament_id)
        if tourn:
            tourn.schedule_version = (getattr(tourn, "schedule_version", 1) or 1) + 1
    db.session.commit()
    return True


def publish_next_day_order_of_play(tournament_id: int) -> dict[str, Any]:
    """Publish the next unpublished tournament day in one click, returning any feasibility warnings."""
    from app.services.scheduling.feasibility import validate_schedule_feasibility

    feas = validate_schedule_feasibility(tournament_id)
    warnings = [hf["reason"] for hf in feas.get("hard_failures", []) if hf.get("reason")]

    tournament = db.session.get(Tournament, tournament_id)
    if not tournament:
        return {"published": False, "reason": "Tournament not found", "date": None}

    rows = (
        db.session.query(Match.scheduled_date, Match.scheduled_time)
        .filter(
            Match.tournament_id == tournament_id,
            Match.parent_match_id.is_(None),
            Match.scheduled_time.isnot(None),
        )
        .all()
    )
    all_dates = sorted({r.scheduled_date or r.scheduled_time.date() for r in rows})
    if (
        not all_dates
        and tournament.start_date
        and tournament.end_date
        and tournament.start_date <= tournament.end_date
    ):
        all_dates = [
            tournament.start_date + timedelta(days=i)
            for i in range((tournament.end_date - tournament.start_date).days + 1)
        ]
    raw_pub = getattr(tournament, "published_order_days", None)
    try:
        pub_list = json.loads(raw_pub) if raw_pub else []
    except Exception:
        pub_list = []

    pub_set = set(pub_list)

    next_date = next((d for d in all_dates if d.strftime("%Y-%m-%d") not in pub_set), None)
    if not next_date:
        return {
            "published": False,
            "reason": "All scheduled days are already published.",
            "date": None,
        }

    pub_set.add(next_date.strftime("%Y-%m-%d"))
    tournament.published_order_days = json.dumps(sorted(pub_set))
    db.session.commit()
    return {
        "published": True,
        "date": next_date.strftime("%Y-%m-%d"),
        "label": next_date.strftime("%d %b"),
        "warnings": warnings,
    }


def shift_unplayable_to_next_day(
    tournament_id: int, from_date: date, allow_extend: bool = True
) -> int:
    """Shift overflow or unplayable pending matches on from_date onto from_date + 1 day."""
    next_day = from_date + timedelta(days=1)
    tournament = db.session.get(Tournament, tournament_id)
    if not tournament:
        return 0
    if tournament.end_date and next_day > tournament.end_date:
        if not allow_extend:
            return 0
        tournament.end_date = next_day

    candidates = (
        Match.query.filter_by(tournament_id=tournament_id, parent_match_id=None)
        .filter(
            Match.status == "pending",
            Match.scheduled_time.isnot(None),
            db.or_(
                Match.scheduled_date == from_date,
                db.func.date(Match.scheduled_time) == from_date,
            ),
        )
        .order_by(Match.overflow.desc(), Match.scheduled_time.desc(), Match.id)
        .all()
    )
    overflow_only = [m for m in candidates if getattr(m, "overflow", False)]
    to_shift = overflow_only or candidates
    if not to_shift:
        return 0

    day_start = parse_time_str(tournament.court_operating_start, default=time(10, 0)) or time(10, 0)
    courts = get_court_names_list(tournament.court_names, tournament.num_courts or 1)
    court_gap = timedelta(
        minutes=tournament.court_buffer_minutes
        if tournament.court_buffer_minutes is not None
        else 6
    )
    rest_gap = timedelta(
        minutes=tournament.min_rest_minutes if tournament.min_rest_minutes is not None else 15
    )

    existing_next = (
        Match.query.filter_by(tournament_id=tournament_id, parent_match_id=None)
        .filter(Match.scheduled_date == next_day, Match.scheduled_time.isnot(None))
        .all()
    )
    busy = {c: datetime.combine(next_day, day_start) for c in courts}
    player_busy: dict[str, datetime] = {}
    for em in existing_next:
        e_end = em.scheduled_end_time or (em.scheduled_time + timedelta(minutes=45))
        if em.court_name in busy:
            busy[em.court_name] = max(busy[em.court_name], e_end + court_gap)
        for pk in get_participant_player_keys(em.participant1).union(
            get_participant_player_keys(em.participant2)
        ):
            player_busy[pk] = max(player_busy.get(pk, datetime.min), e_end + rest_gap)

    shifted = 0
    for m in to_shift:
        dur = (
            (m.scheduled_end_time - m.scheduled_time)
            if (m.scheduled_time and m.scheduled_end_time)
            else timedelta(minutes=45)
        )
        m_keys = get_participant_player_keys(m.participant1).union(
            get_participant_player_keys(m.participant2)
        )
        best_c = min(courts, key=lambda c: busy[c])
        s_dt = busy[best_c]
        for pk in m_keys:
            if pk in player_busy:
                s_dt = max(s_dt, player_busy[pk])
        e_dt = s_dt + dur
        m.scheduled_date = next_day
        m.scheduled_time = s_dt
        m.scheduled_end_time = e_dt
        m.court_name = best_c
        m.overflow = False
        m.manual_lock = True
        m.unscheduled_reason = None
        m.is_not_before = s_dt.time() != day_start
        for rb in getattr(m, "sub_matches", []) or []:
            rb.scheduled_date = next_day
            rb.scheduled_time = s_dt
            rb.scheduled_end_time = e_dt
            rb.court_name = best_c
            rb.overflow = False
            rb.manual_lock = True
            rb.is_not_before = m.is_not_before
        busy[best_c] = e_dt + court_gap
        for pk in m_keys:
            player_busy[pk] = e_dt + rest_gap
        shifted += 1

    db.session.commit()
    return shifted
