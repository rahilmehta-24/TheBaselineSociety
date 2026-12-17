"""Hierarchical Tournament -> Category -> Stage -> Match scheduling window resolver."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date, time
from typing import Any

from app.domain.models import Category, Match, Tournament, db
from app.services.scheduling.common import get_court_names_list, parse_time_str
from app.services.scheduling.progression import _get_category_days


@dataclass
class SchedulingWindow:
    """Resolved scheduling constraints for a single match."""

    valid_days: list[date] = field(default_factory=list)
    daily_start: time | None = None
    daily_end: time | None = None
    allowed_courts: list[str] = field(default_factory=list)
    preferred_courts: list[str] = field(default_factory=list)
    preferred_session: str | None = None
    estimated_duration_minutes: int = 45
    stage_priority: int = 0
    error: str | None = None


def _parse_json_safe(raw: Any, default: Any) -> Any:
    if not raw:
        return default
    if isinstance(raw, (dict, list)):
        return raw
    try:
        return json.loads(raw)
    except Exception:
        return default


def resolve_match_stage_key(match: Match) -> str:
    """Normalize a match's stage key for stage-window lookup."""
    st = getattr(match, "match_stage", None)
    if st:
        return str(st).strip().lower()
    if match.match_type in ("group_stage", "round_robin"):
        return str(match.match_type)
    if match.match_type == "third_place" or match.bracket_type == "third_place":
        return "third_place"
    return "knockout"


def resolve_knockout_half_key(match: Match, max_round: int | None = None) -> str | None:
    """Return 'knockout_top_half' or 'knockout_bottom_half' for Round 1 knockout matches."""
    if match.match_type != "knockout" or (match.bracket_type or "main") == "third_place":
        return None
    if (match.round or 0) != 1:
        return None

    if max_round is None and match.category_id:
        max_round = (
            db.session.query(db.func.max(Match.round))
            .filter(
                Match.category_id == match.category_id,
                Match.match_type == "knockout",
                Match.bracket_type == (match.bracket_type or "main"),
                Match.parent_match_id.is_(None),
            )
            .scalar()
        )
    if not max_round or max_round < 2:
        return None

    matches_in_round = 2 ** (max_round - 1)
    half_cutoff = matches_in_round // 2
    if (match.match_number or 1) <= half_cutoff:
        return "knockout_top_half"
    return "knockout_bottom_half"


def get_match_scheduling_window(
    match: Match,
    category: Category | None,
    tournament: Tournament,
    tournament_days: list[date] | None = None,
    default_courts: list[str] | None = None,
    max_round: int | None = None,
) -> SchedulingWindow:
    """
    Resolve Tournament -> Category -> Stage -> Match scheduling window.
    Enforces active_days_json, blackout_periods_json, stage_windows_json,
    and validates that stage dates remain inside category & tournament bounds.
    """
    t_days = list(tournament_days or [])
    courts = list(
        default_courts or get_court_names_list(tournament.court_names, tournament.num_courts or 1)
    )

    if category:
        c_days, err = _get_category_days(category, t_days)
        if err:
            return SchedulingWindow(error=err)
    else:
        c_days = list(t_days)

    # Filter Tournament blackout dates
    blackouts = _parse_json_safe(getattr(tournament, "blackout_periods_json", None), [])
    blackout_dates: set[str] = set()
    if isinstance(blackouts, list):
        for b in blackouts:
            if isinstance(b, str):
                blackout_dates.add(b.strip())
            elif isinstance(b, dict) and b.get("date") and not b.get("start"):
                blackout_dates.add(str(b["date"]).strip())
    if blackout_dates:
        c_days = [d for d in c_days if d.strftime("%Y-%m-%d") not in blackout_dates]

    # Filter Category active_days_json (list of YYYY-MM-DD strings or weekday ints 0..6)
    if category and getattr(category, "active_days_json", None):
        active_cfg = _parse_json_safe(category.active_days_json, None)
        if isinstance(active_cfg, list) and active_cfg:
            if all(isinstance(x, int) for x in active_cfg):
                c_days = [d for d in c_days if d.weekday() in active_cfg]
            else:
                active_strs = {str(x).strip() for x in active_cfg}
                c_days = [d for d in c_days if d.strftime("%Y-%m-%d") in active_strs]

    # Allowed & preferred courts
    allowed = list(courts)
    if category and category.court_names:
        cat_c = get_court_names_list(category.court_names, category.num_courts or len(courts))
        valid_cat_c = [c for c in cat_c if c in courts]
        if valid_cat_c:
            allowed = valid_cat_c

    preferred: list[str] = []
    if category and getattr(category, "preferred_courts", None):
        pref_raw = [c.strip() for c in str(category.preferred_courts).split(",") if c.strip()]
        preferred = [c for c in pref_raw if c in allowed]

    # Duration & session defaults
    dur = (
        getattr(match, "estimated_duration_minutes", None)
        or (getattr(category, "planning_duration_minutes", None) if category else None)
        or (category.avg_match_duration if category else None)
        or tournament.avg_match_duration
        or 45
    )
    pref_session = getattr(category, "preferred_session", None) if category else None
    d_start = (
        parse_time_str(category.start_time, default=None)
        if category and category.start_time
        else None
    )
    d_end = (
        parse_time_str(category.end_time, default=None) if category and category.end_time else None
    )
    stage_prio = 0

    # Optional Stage-level window override
    if category and getattr(category, "stage_windows_json", None):
        sw_map = _parse_json_safe(category.stage_windows_json, {})
        half_key = resolve_knockout_half_key(match, max_round=max_round)
        stage_key = resolve_match_stage_key(match)
        sw = None
        if isinstance(sw_map, dict):
            if half_key and isinstance(sw_map.get(half_key), dict):
                sw = sw_map.get(half_key)
                stage_key = half_key
            else:
                sw = sw_map.get(stage_key)
        if isinstance(sw, dict):
            s_start_d = (
                date.fromisoformat(sw["start_date"])
                if isinstance(sw.get("start_date"), str) and sw.get("start_date")
                else None
            )
            s_end_d = (
                date.fromisoformat(sw["end_date"])
                if isinstance(sw.get("end_date"), str) and sw.get("end_date")
                else None
            )
            if s_start_d and category.start_date and s_start_d < category.start_date:
                return SchedulingWindow(
                    error=f"Stage '{stage_key}' start_date ({s_start_d}) precedes category start ({category.start_date})."
                )
            if s_end_d and category.end_date and s_end_d > category.end_date:
                return SchedulingWindow(
                    error=f"Stage '{stage_key}' end_date ({s_end_d}) exceeds category end ({category.end_date})."
                )
            if s_start_d:
                c_days = [d for d in c_days if d >= s_start_d]
            if s_end_d:
                c_days = [d for d in c_days if d <= s_end_d]
            if sw.get("start_time"):
                d_start = parse_time_str(sw["start_time"], default=d_start)
            if sw.get("end_time"):
                d_end = parse_time_str(sw["end_time"], default=d_end)
            if sw.get("allowed_courts"):
                sc = [
                    c.strip() for c in str(sw["allowed_courts"]).split(",") if c.strip() in allowed
                ]
                if sc:
                    allowed = sc
            if sw.get("duration_override"):
                dur = int(sw["duration_override"])
            if sw.get("preferred_session"):
                pref_session = sw["preferred_session"]
            if sw.get("priority") is not None:
                stage_prio = int(sw["priority"])

    if not c_days:
        return SchedulingWindow(
            error=f"No active scheduling days remain for '{category.name if category else 'Tournament'}'."
        )

    return SchedulingWindow(
        valid_days=c_days,
        daily_start=d_start,
        daily_end=d_end,
        allowed_courts=allowed,
        preferred_courts=preferred,
        preferred_session=pref_session,
        estimated_duration_minutes=int(dur),
        stage_priority=stage_prio,
    )
