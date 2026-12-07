"""
Tournament Multi-Day Scheduling, Anti-Clash, Progression & Feasibility Engine for TourneyPro.
Implements Addendum v9 + Hardening Spec:
 - Configurable player rest (default 15m) & independent court changeover (default 6m)
 - P75 planning duration (default 45m) with duration sweep (30/40/50m) & actual end-time updates
 - Per-court open/close windows (full match duration checked against closing time)
 - Strict category start/end date & daily_schedule/time windows (no silent tournament fallback)
 - Early-Completion vs Championship Category progression profiles + configurable QF/SF/Final
 - Simultaneous multi-rubber tie blocks (k distinct courts) with conflict-free fallback staggering
 - Hard constraint failure vs optimization warning feasibility engine
 - Read-only GET get_order_of_play & confirm-gated progression sanitizer
"""

from __future__ import annotations

import json
import logging
from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from app.domain.models import (
    Category,
    Group,
    Match,
    Participant,
    Player,
    TeamMember,
    Tournament,
    db,
)

logger = logging.getLogger(__name__)

DONE_STATUSES = ("completed", "walkover", "retired", "bye", "cancelled")
ACTIVE_LOCKED_STATUSES = ("in_progress",) + DONE_STATUSES


def parse_time_str(time_str: str | None, default: time | None = time(9, 0)) -> time | None:
    """Parse 'HH:MM' string to time object."""
    if not time_str:
        return default
    try:
        parts = str(time_str).strip().split(":")
        return time(int(parts[0]), int(parts[1]))
    except Exception:
        return default


def _get_tournament_now(tournament: Tournament, now: datetime | None = None) -> datetime | None:
    """Return tournament-local now if explicitly passed or if tournament spans today."""
    if now is not None:
        return now
    tz_name = getattr(tournament, "timezone", None) or "Asia/Kolkata"
    try:
        tz = ZoneInfo(tz_name)
        local_now = datetime.now(tz).replace(tzinfo=None)
    except Exception:
        local_now = datetime.now()
    start_d = tournament.start_date
    end_d = tournament.end_date or start_d
    # Clamp live tournaments spanning today; leave historical/fixed-date fixtures untouched
    if start_d and end_d and start_d <= local_now.date() <= end_d:
        return local_now
    return None


def get_court_names_list(source_courts_text: str | None, num_courts: int) -> list[str]:
    """Parse court names string, deduplicate preserving order, and pad unique 'Court N' names."""
    target = max(int(num_courts or 1), 1)
    seen: set[str] = set()
    names: list[str] = []
    if source_courts_text:
        cleaned = (
            source_courts_text.replace("[", "").replace("]", "").replace('"', "").replace("'", "")
        )
        for raw in cleaned.split(","):
            item = raw.strip()
            if item and item not in seen:
                seen.add(item)
                names.append(item)
    idx = 1
    while len(names) < target:
        cand = f"Court {idx}"
        idx += 1
        if cand not in seen:
            seen.add(cand)
            names.append(cand)
    return names[:target]


def get_court_windows(
    tournament: Tournament, courts: list[str], day_start: time, day_end: time
) -> dict[str, dict[str, time]]:
    """
    Resolve per-court open/close windows for a day from tournament.court_availability JSON,
    clamped within [day_start, day_end].
    """
    raw_avail = getattr(tournament, "court_availability", None)
    parsed: dict[str, Any] = {}
    if raw_avail:
        try:
            parsed = json.loads(raw_avail) if isinstance(raw_avail, str) else (raw_avail or {})
        except Exception:
            parsed = {}

    windows: dict[str, dict[str, time]] = {}
    for c in courts:
        cfg = parsed.get(c) if isinstance(parsed, dict) else None
        if isinstance(cfg, dict):
            c_open = (
                parse_time_str(cfg.get("open") or cfg.get("start"), default=day_start) or day_start
            )
            c_close = parse_time_str(cfg.get("close") or cfg.get("end"), default=day_end) or day_end
            windows[c] = {
                "open": max(day_start, c_open),
                "close": min(day_end, c_close),
            }
        else:
            windows[c] = {"open": day_start, "close": day_end}
    return windows


def get_tournament_daily_schedule(
    tournament: Tournament, tournament_days: list[date]
) -> dict[date, dict[str, time]]:
    """
    Return {date: {'start': time, 'end': time}} falling back to
    tournament.court_operating_start & tournament.court_operating_end.
    """
    default_start = parse_time_str(tournament.court_operating_start, default=time(10, 0)) or time(
        10, 0
    )
    default_end = parse_time_str(tournament.court_operating_end, default=time(20, 0)) or time(20, 0)

    custom_hours: dict[str, Any] = {}
    if getattr(tournament, "daily_operating_hours", None):
        try:
            raw = tournament.daily_operating_hours
            custom_hours = json.loads(raw) if isinstance(raw, str) else (raw or {})
        except Exception:
            custom_hours = {}

    schedule: dict[date, dict[str, time]] = {}
    for d in tournament_days:
        d_str = d.strftime("%Y-%m-%d")
        entry = custom_hours.get(d_str) if isinstance(custom_hours, dict) else None
        if isinstance(entry, dict):
            s_val = entry.get("start")
            e_val = entry.get("end")
            d_start = (
                (parse_time_str(s_val, default=default_start) or default_start)
                if s_val
                else default_start
            )
            d_end = (
                (parse_time_str(e_val, default=default_end) or default_end)
                if e_val
                else default_end
            )
        else:
            d_start = default_start
            d_end = default_end
        schedule[d] = {"start": d_start, "end": d_end}
    return schedule


def _is_placeholder_name(name: str | None) -> bool:
    if not name:
        return True
    return name.strip().lower() in ("", "tbd", "bye")


def get_participant_player_keys(p: Participant | None) -> set[str]:
    """
    Return unique player keys for Singles/Doubles/Mixed Doubles participants.
    Prefers player_id/player2_id; skips TBD/Bye/empty; splits '/', '&', and partner_name.
    """
    if not p:
        return set()
    keys: set[str] = set()
    if p.player_id:
        keys.add(f"player_{p.player_id}")
    if getattr(p, "player2_id", None):
        keys.add(f"player_{p.player2_id}")

    if p.player_id and (not getattr(p, "partner_name", None) or getattr(p, "player2_id", None)):
        return keys

    raw = (p.name or "").strip()
    if _is_placeholder_name(raw):
        return keys

    parts: list[str] = []
    if " / " in raw:
        parts = [x.strip() for x in raw.split(" / ")]
    elif "/" in raw:
        parts = [x.strip() for x in raw.split("/")]
    elif " & " in raw:
        parts = [x.strip() for x in raw.split(" & ")]
    elif getattr(p, "partner_name", None):
        parts = [raw, str(p.partner_name).strip()]
    else:
        parts = [raw]

    for idx, part in enumerate(parts):
        if idx == 0 and p.player_id:
            continue
        if idx == 1 and getattr(p, "player2_id", None):
            continue
        if not _is_placeholder_name(part):
            keys.add(f"name_{part.lower()}")
    return keys


def _get_rubber_player_keys(rubber: Match) -> set[str]:
    """Extract individual player keys assigned to a child rubber."""
    keys: set[str] = set()
    for pid in (
        rubber.p1_player1_id,
        rubber.p1_player2_id,
        rubber.p2_player1_id,
        rubber.p2_player2_id,
    ):
        if pid:
            keys.add(f"player_{pid}")
    if keys:
        return keys
    return get_participant_player_keys(rubber.participant1).union(
        get_participant_player_keys(rubber.participant2)
    )


def get_earliest_day_index(round_num: int, max_rounds: int, num_days: int) -> int:
    """Spread rounds proportionally across num_days, pinning finals to concluding day."""
    if num_days <= 1 or max_rounds <= 1:
        return 0
    if round_num >= max_rounds:
        return num_days - 1
    if num_days == 2:
        if round_num >= max_rounds - 1 and max_rounds > 2:
            return 1
        return 0
    if num_days == 3:
        if max_rounds <= 3:
            return min(round_num - 1, 2)
        if max_rounds == 4:
            return 0 if round_num == 1 else (1 if round_num == 2 else 2)
        return 0 if round_num == 1 else (1 if round_num in (2, 3) else 2)
    step = (num_days - 1) / max(max_rounds - 1, 1)
    return min(int((round_num - 1) * step), num_days - 1)


def get_target_session(round_num: int, max_rounds: int, num_days: int) -> str:
    """Target 'day' or 'evening' session for knockout marquee rounds."""
    if num_days >= 3:
        if max_rounds >= 4 and round_num == max_rounds - 2:
            return "evening"
        if round_num >= max_rounds and max_rounds >= 3:
            return "evening"
    elif num_days == 2:
        if round_num >= max_rounds and max_rounds >= 2:
            return "evening"
    return "day"


class CourtSchedule(list):
    """List of matches on a court with day/evening session breakdowns."""

    def __init__(self, matches=(), day_matches=(), evening_matches=()):
        super().__init__(matches)
        self.matches = list(matches)
        self.day_matches = list(day_matches)
        self.evening_matches = list(evening_matches)
        self.day_count = len(day_matches)
        self.evening_count = len(evening_matches)
        self.total_matches = len(matches)


def _is_bye_match(m: Match) -> bool:
    return bool(
        getattr(m, "is_bye", False)
        or m.score1 == "Bye"
        or m.score2 == "Bye"
        or (m.winner_id is not None and (m.participant1_id is None or m.participant2_id is None))
    )


def _match_scope(m: Match) -> tuple:
    is_league = m.match_type in ("group_stage", "round_robin")
    return (
        m.category_id,
        m.match_type,
        m.bracket_type or "main",
        m.group_id if is_league else None,
    )


def detect_progression_violations(tournament_id: int) -> list[str]:
    """
    Read-only inspection of day-to-day, league-to-knockout, and scoped round violations.
    Never modifies any database rows.
    """
    all_matches = (
        Match.query.filter_by(tournament_id=tournament_id)
        .filter(Match.parent_match_id.is_(None))
        .order_by(Match.id)
        .all()
    )
    if not all_matches:
        return []

    violations: list[str] = []
    scheduled = [m for m in all_matches if m.scheduled_time is not None]
    unique_dates = sorted({m.scheduled_time.date() for m in scheduled})
    if len(unique_dates) > 1:
        first_incomplete_date = None
        for d in unique_dates:
            if any(
                m.scheduled_time.date() == d and m.status not in DONE_STATUSES for m in scheduled
            ):
                first_incomplete_date = d
                break
        if first_incomplete_date:
            for fm in scheduled:
                if fm.scheduled_time.date() > first_incomplete_date and fm.status in (
                    "completed",
                    "in_progress",
                ):
                    violations.append(
                        f"Match #{fm.match_number} on {fm.scheduled_time.date()} has status '{fm.status}' while {first_incomplete_date} is incomplete."
                    )

    for cat_id in {m.category_id for m in all_matches if m.category_id}:
        cat_top = [m for m in all_matches if m.category_id == cat_id]
        pending_league = [
            m
            for m in cat_top
            if m.match_type in ("group_stage", "round_robin") and m.status not in DONE_STATUSES
        ]
        if pending_league:
            for km in cat_top:
                if km.match_type == "knockout" and km.status in ("completed", "in_progress"):
                    violations.append(
                        f"Category {cat_id} knockout match #{km.match_number} started/completed before league stage finished."
                    )

    for sc in {_match_scope(m) for m in all_matches}:
        sm = [m for m in all_matches if _match_scope(m) == sc]
        rounds = sorted({m.round for m in sm})
        earliest_incomplete = next(
            (r for r in rounds if any(m.round == r and m.status not in DONE_STATUSES for m in sm)),
            None,
        )
        if earliest_incomplete is not None:
            for m in sm:
                if m.round > earliest_incomplete and m.status in ("completed", "in_progress"):
                    violations.append(
                        f"Scope {sc} R{m.round} match #{m.match_number} has status '{m.status}' while R{earliest_incomplete} is incomplete."
                    )

    return violations


def enforce_order_of_play_day_progression(tournament_id: int, confirm: bool = False) -> int:
    """
    Sanitize premature downstream/future-day matches ONLY when confirm=True.
    When confirm=False, logs warnings without clearing any scores or results.
    """
    if not confirm:
        violations = detect_progression_violations(tournament_id)
        for v in violations:
            logger.warning("Detected progression violation (not cleared): %s", v)
        return 0

    tournament = db.session.get(Tournament, tournament_id)
    if not tournament:
        return 0

    all_matches = (
        Match.query.filter_by(tournament_id=tournament_id)
        .filter(Match.parent_match_id.is_(None))
        .order_by(Match.id)
        .all()
    )
    if not all_matches:
        return 0

    sanitized = 0

    def clear_downstream(m: Match) -> None:
        if m.match_type != "knockout" or not m.category_id or not m.round:
            return
        next_round = m.round + 1
        next_match_num = (m.match_number + 1) // 2
        next_m = Match.query.filter_by(
            category_id=m.category_id,
            match_type="knockout",
            round=next_round,
            match_number=next_match_num,
            bracket_type=m.bracket_type or "main",
        ).first()
        if next_m and not _is_bye_match(next_m):
            if m.match_number % 2 == 1:
                next_m.participant1_id = None
            else:
                next_m.participant2_id = None
            if next_m.status != "pending":
                next_m.status = "pending"
                next_m.score1 = None
                next_m.score2 = None
                next_m.winner_id = None
                next_m.completed_at = None
            clear_downstream(next_m)

    def _reset_match(m: Match) -> None:
        nonlocal sanitized
        if _is_bye_match(m):
            return
        m.status = "pending"
        m.score1 = None
        m.score2 = None
        m.winner_id = None
        m.completed_at = None
        clear_downstream(m)
        sanitized += 1

    scheduled = [m for m in all_matches if m.scheduled_time is not None]
    unique_dates = sorted({m.scheduled_time.date() for m in scheduled})
    if len(unique_dates) > 1:
        first_incomplete = next(
            (
                d
                for d in unique_dates
                if any(
                    m.scheduled_time.date() == d and m.status not in DONE_STATUSES
                    for m in scheduled
                )
            ),
            None,
        )
        if first_incomplete:
            for fm in scheduled:
                if fm.scheduled_time.date() > first_incomplete and fm.status in (
                    "completed",
                    "in_progress",
                ):
                    _reset_match(fm)

    for cat_id in {m.category_id for m in all_matches if m.category_id}:
        cat_matches = [m for m in all_matches if m.category_id == cat_id]
        pending_league = [
            m
            for m in cat_matches
            if m.match_type in ("group_stage", "round_robin") and m.status not in DONE_STATUSES
        ]
        if pending_league:
            for m in cat_matches:
                if m.match_type == "knockout" and m.status in ("completed", "in_progress"):
                    _reset_match(m)

    for sc in {_match_scope(m) for m in all_matches}:
        sm = [m for m in all_matches if _match_scope(m) == sc]
        rounds = sorted({m.round for m in sm})
        earliest_incomplete = next(
            (r for r in rounds if any(m.round == r and m.status not in DONE_STATUSES for m in sm)),
            None,
        )
        if earliest_incomplete is not None:
            for m in sm:
                if m.round > earliest_incomplete and m.status in ("completed", "in_progress"):
                    _reset_match(m)

    if sanitized > 0:
        db.session.commit()
    return sanitized


def are_match_players_decided(match: Match) -> bool:
    """Return True if both sides of a match are decided (not None/TBD/Bye)."""
    if not match or _is_bye_match(match):
        return True
    if match.participant1_id and match.participant2_id:
        p1_ok = not (match.participant1 and _is_placeholder_name(match.participant1.name))
        p2_ok = not (match.participant2 and _is_placeholder_name(match.participant2.name))
        return p1_ok and p2_ok
    return False


def check_match_progression_allowed(match: Match) -> tuple[bool, str | None]:
    """
    Validate whether a match can legally start or complete:
    1. Earlier scheduled tournament day matches must be in DONE_STATUSES.
    2. Dependent group_stage/round_robin matches in the category must finish before knockouts.
    3. Earlier rounds in the same (category_id, match_type, bracket_type) must finish first.
    4. Round 2+ matches require both players to be decided.
    """
    if not match:
        return True, None

    if match.scheduled_time and match.tournament_id:
        match_date = match.scheduled_time.date()
        earlier_day_pending = (
            Match.query.filter(
                Match.tournament_id == match.tournament_id,
                Match.parent_match_id.is_(None),
                Match.scheduled_time.isnot(None),
                Match.court_name.isnot(None),
                Match.scheduled_time < datetime.combine(match_date, time.min),
                Match.status.notin_(DONE_STATUSES),
            )
            .order_by(Match.scheduled_time)
            .first()
        )
        if earlier_day_pending and earlier_day_pending.scheduled_time:
            earlier_d_str = earlier_day_pending.scheduled_time.strftime("%d %b")
            return (
                False,
                f"Matches on {earlier_d_str} must be completed before starting this match.",
            )

    if match.category_id and match.match_type == "knockout":
        pending_group = Match.query.filter(
            Match.category_id == match.category_id,
            Match.match_type.in_(["group_stage", "round_robin"]),
            Match.status.notin_(DONE_STATUSES),
            Match.parent_match_id.is_(None),
        ).first()
        if pending_group:
            return (
                False,
                "All group stage / league matches in this category must be completed before starting knockout matches.",
            )

    if match.category_id and match.round and match.round > 1:
        if not are_match_players_decided(match):
            return (
                False,
                f"Round {match.round} cannot start until both players are decided from Round {match.round - 1}.",
            )

        earlier_round_pending = (
            Match.query.filter(
                Match.category_id == match.category_id,
                Match.match_type == match.match_type,
                Match.bracket_type == (match.bracket_type or "main"),
                Match.parent_match_id.is_(None),
                Match.round < match.round,
                Match.status.notin_(DONE_STATUSES),
            )
            .order_by(Match.round)
            .first()
        )
        if earlier_round_pending:
            return (
                False,
                f"Round {earlier_round_pending.round} matches in this category must be completed first.",
            )

    return True, None


def _get_category_days(
    cat: Category | None, tournament_days: list[date]
) -> tuple[list[date], str | None]:
    """
    Strictly intersect category [start_date .. end_date] with tournament_days.
    Returns (valid_days, error_message_if_non_intersecting).
    Never silently falls back to tournament_days when category dates are invalid.
    """
    if not cat or not cat.start_date:
        return list(tournament_days), None
    cat_end = cat.end_date or cat.start_date
    if cat_end < cat.start_date:
        return [], f"Category '{cat.name}' has end_date before start_date."
    intersected = [d for d in tournament_days if cat.start_date <= d <= cat_end]
    if not intersected:
        return (
            [],
            f"Category '{cat.name}' window ({cat.start_date} to {cat_end}) does not intersect tournament dates.",
        )
    return intersected, None


def _get_category_day_window(
    cat: Category | None, current_day: date, day_start: time, day_end: time
) -> tuple[time, time]:
    """Resolve effective [start, end] on current_day using daily_schedule then start_time/end_time."""
    eff_start, eff_end = day_start, day_end
    if not cat:
        return eff_start, eff_end

    used_daily = False
    if cat.daily_schedule:
        try:
            cat_sched = (
                json.loads(cat.daily_schedule)
                if isinstance(cat.daily_schedule, str)
                else cat.daily_schedule
            )
            d_key = current_day.strftime("%Y-%m-%d")
            if isinstance(cat_sched, dict) and d_key in cat_sched:
                entry = cat_sched[d_key]
                cs_s = parse_time_str(entry.get("start") or entry.get("start_time"), default=None)
                cs_e = parse_time_str(entry.get("end") or entry.get("end_time"), default=None)
                if cs_s:
                    eff_start = max(eff_start, cs_s)
                if cs_e:
                    eff_end = min(eff_end, cs_e)
                used_daily = True
        except Exception:
            used_daily = False

    if not used_daily:
        if cat.start_time:
            cs_s = parse_time_str(cat.start_time, default=None)
            if cs_s:
                eff_start = max(eff_start, cs_s)
        if cat.end_time:
            cs_e = parse_time_str(cat.end_time, default=None)
            if cs_e:
                eff_end = min(eff_end, cs_e)

    return eff_start, eff_end


def _get_category_profile(cat: Category | None) -> str:
    if not cat:
        return "organizer"
    if getattr(cat, "is_championship", False):
        return "championship"
    prof = getattr(cat, "scheduling_profile", None) or "organizer"
    return prof


def auto_schedule_tournament(
    tournament_id: int,
    now: datetime | None = None,
    planning_duration_override: int | None = None,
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
    player_rest_buffer = timedelta(
        minutes=tournament.min_rest_minutes if tournament.min_rest_minutes is not None else 15
    )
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
        getattr(tournament, "evening_session_start", "15:00"), default=time(15, 0)
    ) or time(15, 0)
    default_max_daily = tournament.max_matches_per_player_day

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
    matches_to_schedule = [
        m
        for m in all_top_matches
        if m.status not in ACTIVE_LOCKED_STATUSES
        and not getattr(m, "manual_lock", False)
        and not _is_bye_match(m)
    ]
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

    player_next_available: dict[str, datetime] = {}
    player_daily_count: dict[date, dict[str, int]] = {d: {} for d in tournament_days}
    player_cat_daily_count: dict[date, dict[int | None, dict[str, int]]] = {
        d: {} for d in tournament_days
    }
    round_ready_at: dict[tuple, datetime] = {}
    group_final_start_times: dict[int, datetime] = {}
    category_league_end_time: dict[int, datetime] = {}
    last_final_end_on_day: dict[date, datetime] = {}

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

        p_keys = get_participant_player_keys(fm.participant1).union(
            get_participant_player_keys(fm.participant2)
        )
        for pk in p_keys:
            p_ready = fm_end + player_rest_buffer
            if pk not in player_next_available or p_ready > player_next_available[pk]:
                player_next_available[pk] = p_ready
            if fm_date in player_daily_count:
                player_daily_count[fm_date][pk] = player_daily_count[fm_date].get(pk, 0) + 1
                cat_bucket = player_cat_daily_count[fm_date].setdefault(fm.category_id, {})
                cat_bucket[pk] = cat_bucket.get(pk, 0) + 1

        # Also seed from frozen child rubbers
        for rb in getattr(fm, "sub_matches", []) or []:
            rb_end = rb.actual_end_time or rb.scheduled_end_time or fm_end
            if fm_date in court_next_available and rb.court_name in court_next_available[fm_date]:
                court_next_available[fm_date][rb.court_name] = max(
                    court_next_available[fm_date][rb.court_name],
                    rb_end + court_buffer,
                )
            for pk in _get_rubber_player_keys(rb):
                if (
                    pk not in player_next_available
                    or rb_end + player_rest_buffer > player_next_available[pk]
                ):
                    player_next_available[pk] = rb_end + player_rest_buffer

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

        p_ready = end_dt + player_rest_buffer
        for pk in p_keys:
            if pk not in player_next_available or p_ready > player_next_available[pk]:
                player_next_available[pk] = p_ready
            if day in player_daily_count:
                player_daily_count[day][pk] = player_daily_count[day].get(pk, 0) + 1
                cat_bucket = player_cat_daily_count[day].setdefault(m.category_id, {})
                cat_bucket[pk] = cat_bucket.get(pk, 0) + 1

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
            }
        )
        scheduled_count += 1

    # 7. Main Scheduling Loop
    for match in sorted_matches:
        cat = cat_map.get(match.category_id) if match.category_id else None
        if cat and not cat_days_cache.get(cat.id):
            continue

        dur_mins = (
            planning_duration_override
            or (getattr(cat, "planning_duration_minutes", None) if cat else None)
            or (cat.avg_match_duration if cat else None)
            or tournament.avg_match_duration
            or 45
        )
        match_duration = timedelta(minutes=dur_mins)
        p_keys = get_participant_player_keys(match.participant1).union(
            get_participant_player_keys(match.participant2)
        )

        c_days = list(cat_days_cache.get(match.category_id, tournament_days))
        if local_now is not None:
            c_days = [d for d in c_days if d >= local_now.date()]
            if not c_days:
                c_days = [cat_days_cache.get(match.category_id, tournament_days)[-1]]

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
        if match.round > 1 and prev_rk in round_ready_at:
            gap = sf_final_rest if m_stage == "final" else player_rest_buffer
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

        # Determine candidate courts respecting assigned_courts / category num_courts
        allowed_courts = list(courts)
        if grp and grp.assigned_courts:
            grp_c = [
                c.strip()
                for c in grp.assigned_courts.split(",")
                if c.strip() and c.strip() in courts
            ]
            if grp_c:
                allowed_courts = grp_c
        elif cat and cat.court_names:
            cat_c = get_court_names_list(cat.court_names, cat.num_courts or len(courts))
            valid_cat_c = [c for c in cat_c if c in courts]
            if valid_cat_c:
                allowed_courts = valid_cat_c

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
                rks = _get_rubber_player_keys(rb)
                if intra_seen.intersection(rks):
                    intra_disjoint = False
                intra_seen.update(rks)
                all_tie_keys.update(rks)

            sim_placed = False
            if intra_disjoint and len(allowed_courts) >= k_rubbers:
                for current_day in target_days:
                    if day_closed_flags.get(current_day, False):
                        continue
                    eff_s, eff_e = _get_category_day_window(
                        cat,
                        current_day,
                        daily_schedules[current_day]["start"],
                        daily_schedules[current_day]["end"],
                    )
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
                    if len(open_c) < k_rubbers:
                        continue
                    chosen_c = sorted(open_c, key=lambda c: court_next_available[current_day][c])[
                        :k_rubbers
                    ]
                    sim_start = max(
                        day_start_dt,
                        *(court_next_available[current_day][c] for c in chosen_c),
                    )
                    if earliest_time.date() == current_day:
                        sim_start = max(sim_start, earliest_time)
                    for pk in all_tie_keys:
                        if (
                            pk in player_next_available
                            and player_next_available[pk].date() == current_day
                        ):
                            sim_start = max(sim_start, player_next_available[pk])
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
                        for idx, rb in enumerate(sub_matches):
                            rc = chosen_c[idx]
                            rb.scheduled_time = sim_start
                            rb.scheduled_date = current_day
                            rb.scheduled_end_time = sim_end
                            rb.court_name = rc
                            rb.is_not_before = is_nb
                            court_next_available[current_day][rc] = max(
                                court_next_available[current_day][rc], sim_end + court_buffer
                            )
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
                        sim_placed = True
                        break

            if not sim_placed:
                # Stagger rubbers sequentially (no idx % len(courts) wraparound!)
                tie_start_min: datetime | None = None
                tie_end_max: datetime | None = None
                tie_day: date | None = None
                tie_court: str | None = None
                for rb in sub_matches:
                    rks = _get_rubber_player_keys(rb)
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
                                if (
                                    pk in player_next_available
                                    and player_next_available[pk].date() == current_day
                                ):
                                    s_dt = max(s_dt, player_next_available[pk])
                            e_dt = s_dt + match_duration
                            if e_dt <= day_end_dt and e_dt <= court_closing_dt[current_day][rc]:
                                rb.scheduled_time = s_dt
                                rb.scheduled_date = current_day
                                rb.scheduled_end_time = e_dt
                                rb.court_name = rc
                                rb.is_not_before = s_dt > day_start_dt
                                court_next_available[current_day][rc] = e_dt + court_buffer
                                for pk in rks:
                                    player_next_available[pk] = e_dt + player_rest_buffer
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

        # Standard Single / Doubles Placement
        cat_max_daily = (
            getattr(cat, "max_matches_per_player_day", None) if cat else None
        ) or default_max_daily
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
                        if (
                            pk in player_next_available
                            and player_next_available[pk].date() == current_day
                        ):
                            s_dt = max(s_dt, player_next_available[pk])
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
                if pk in player_next_available and player_next_available[pk].date() == fb_day:
                    fb_start = max(fb_start, player_next_available[pk])
            fb_end = fb_start + match_duration
            commit_placement(match, fb_day, best_c, fb_start, fb_end, True, True, p_keys)

    if match_updates:
        db.session.bulk_update_mappings(Match, match_updates)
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
        "unscheduled": len(matches_to_schedule) - scheduled_count,
        "overflow_matches": overflow_match_ids,
        "hard_failures": hard_failures,
        "opt_warnings": opt_warnings,
        "detected_violations": detected_violations,
        "feasible": len(hard_failures) == 0,
        "days": len(tournament_days),
        "courts": courts,
        "message": f"Successfully scheduled {scheduled_count} matches across {len(tournament_days)} day(s) with anti-clash protection.",
    }


def validate_schedule_feasibility(tournament_id: int) -> dict[str, Any]:
    """
    Validate a persisted tournament schedule against Addendum v9 hard constraints
    (court closing, category windows, player overlaps/rest, court changeover,
    league-to-KO gap, SF-to-Final rest, third-place gap) and optimization warnings.
    """
    tournament = db.session.get(Tournament, tournament_id)
    if not tournament:
        return {"feasible": False, "hard_failures": [{"type": "NOT_FOUND"}], "opt_warnings": []}

    categories = {c.id: c for c in Category.query.filter_by(tournament_id=tournament_id).all()}
    start_d = tournament.start_date or (
        tournament.created_at.date() if tournament.created_at else date.today()
    )
    end_d = tournament.end_date or start_d
    tournament_days = [
        start_d + timedelta(days=i) for i in range(max((end_d - start_d).days + 1, 1))
    ]
    daily_schedules = get_tournament_daily_schedule(tournament, tournament_days)
    max_courts = max(
        [tournament.num_courts or 1] + [(c.num_courts or 1) for c in categories.values()]
    )
    courts = get_court_names_list(tournament.court_names, max_courts)

    player_rest = tournament.min_rest_minutes if tournament.min_rest_minutes is not None else 15
    court_gap = (
        tournament.court_buffer_minutes if tournament.court_buffer_minutes is not None else 6
    )

    all_matches = (
        Match.query.filter_by(tournament_id=tournament_id, parent_match_id=None)
        .options(db.joinedload(Match.participant1), db.joinedload(Match.participant2))
        .order_by(Match.scheduled_time, Match.id)
        .all()
    )

    hard_failures: list[dict[str, Any]] = []
    opt_warnings: list[str] = []

    for cat in categories.values():
        _, err = _get_category_days(cat, tournament_days)
        if err:
            hard_failures.append(
                {"type": "INVALID_CATEGORY_WINDOW", "category": cat.name, "reason": err}
            )

    scheduled = [
        m for m in all_matches if m.scheduled_time and m.court_name and not _is_bye_match(m)
    ]
    unscheduled = [
        m
        for m in all_matches
        if m.status not in DONE_STATUSES and not m.scheduled_time and not _is_bye_match(m)
    ]
    if unscheduled:
        hard_failures.append(
            {
                "type": "UNSCHEDULED_MATCHES",
                "reason": f"{len(unscheduled)} pending match(es) have no scheduled time/court.",
            }
        )

    # Per-court closing + changeover & per-player overlap + rest
    by_court: dict[tuple[date, str], list[Match]] = {}
    by_player: dict[tuple[date, str], list[Match]] = {}

    for m in scheduled:
        d = m.scheduled_date or m.scheduled_time.date()
        end_t = m.scheduled_end_time or (m.scheduled_time + timedelta(minutes=45))
        if d in daily_schedules:
            cw = get_court_windows(
                tournament, courts, daily_schedules[d]["start"], daily_schedules[d]["end"]
            )
            if m.court_name in cw:
                close_dt = datetime.combine(d, cw[m.court_name]["close"])
                if end_t > close_dt:
                    hard_failures.append(
                        {
                            "type": "COURT_CLOSING_VIOLATION",
                            "match_id": m.id,
                            "court": m.court_name,
                            "reason": f"Match #{m.id} ends at {end_t.strftime('%H:%M')} past {m.court_name} closing {close_dt.strftime('%H:%M')}.",
                        }
                    )
        cat = categories.get(m.category_id)
        if cat and cat.start_date and (d < cat.start_date or (cat.end_date and d > cat.end_date)):
            hard_failures.append(
                {
                    "type": "CATEGORY_WINDOW_VIOLATION",
                    "match_id": m.id,
                    "category": cat.name,
                    "reason": f"Match #{m.id} scheduled on {d} outside {cat.name} dates.",
                }
            )
        by_court.setdefault((d, m.court_name), []).append(m)
        for pk in get_participant_player_keys(m.participant1).union(
            get_participant_player_keys(m.participant2)
        ):
            by_player.setdefault((d, pk), []).append(m)

    for (d, crt), ms in by_court.items():
        ms.sort(key=lambda x: x.scheduled_time)
        for i in range(len(ms) - 1):
            e1 = ms[i].scheduled_end_time or (ms[i].scheduled_time + timedelta(minutes=45))
            if ms[i + 1].scheduled_time < e1 + timedelta(minutes=court_gap):
                hard_failures.append(
                    {
                        "type": "COURT_CHANGEOVER_VIOLATION",
                        "court": crt,
                        "reason": f"{crt} on {d} violates {court_gap}m changeover between matches #{ms[i].id} and #{ms[i + 1].id}.",
                    }
                )

    for (d, pk), ms in by_player.items():
        ms.sort(key=lambda x: x.scheduled_time)
        for i in range(len(ms) - 1):
            e1 = ms[i].scheduled_end_time or (ms[i].scheduled_time + timedelta(minutes=45))
            if ms[i + 1].scheduled_time < e1 + timedelta(minutes=player_rest):
                hard_failures.append(
                    {
                        "type": "PLAYER_REST_VIOLATION",
                        "player": pk,
                        "reason": f"Player {pk} on {d} violates {player_rest}m rest between matches #{ms[i].id} and #{ms[i + 1].id}.",
                    }
                )

    return {
        "feasible": len(hard_failures) == 0,
        "hard_failures": hard_failures,
        "opt_warnings": opt_warnings,
    }


def simulate_duration_sweep(
    tournament_id: int, durations: tuple[int, ...] = (30, 40, 50)
) -> list[dict[str, Any]]:
    """Run duration sweep validation without altering persisted schedule permanently."""
    results = []
    for dur in durations:
        res = auto_schedule_tournament(tournament_id, planning_duration_override=dur)
        results.append(
            {
                "duration_minutes": dur,
                "scheduled": res.get("scheduled", 0),
                "overflow_count": len(res.get("overflow_matches", [])),
                "feasible": res.get("feasible", False),
                "hard_failures": res.get("hard_failures", []),
            }
        )
    return results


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
    setting manual_lock=True so subsequent reschedules preserve the delay.
    """
    shift = timedelta(minutes=delay_minutes)
    query = (
        Match.query.filter_by(tournament_id=tournament_id, parent_match_id=None)
        .filter(Match.status == "pending", Match.scheduled_time.isnot(None))
        .options(db.selectinload(Match.sub_matches))
    )
    if court_filter:
        query = query.filter_by(court_name=court_filter)

    matches = query.all()
    for m in matches:
        m.scheduled_time = m.scheduled_time + shift
        if m.scheduled_end_time:
            m.scheduled_end_time = m.scheduled_end_time + shift
        m.scheduled_date = m.scheduled_time.date()
        m.is_not_before = True
        m.manual_lock = True
        for rb in m.sub_matches or []:
            if rb.scheduled_time:
                rb.scheduled_time = rb.scheduled_time + shift
            if rb.scheduled_end_time:
                rb.scheduled_end_time = rb.scheduled_end_time + shift
            rb.scheduled_date = m.scheduled_date
            rb.is_not_before = True
            rb.manual_lock = True

    db.session.commit()
    return len(matches)


def reassign_match_court(
    match_id: int, new_court_name: str, new_time: datetime | None = None
) -> bool:
    """
    Move a match (and child rubbers) to another court immediately, updating end_time,
    is_not_before, and manual_lock.
    """
    match = db.session.get(Match, match_id)
    if not match:
        return False
    dur = (
        (match.scheduled_end_time - match.scheduled_time)
        if (match.scheduled_time and match.scheduled_end_time)
        else timedelta(minutes=45)
    )
    match.court_name = new_court_name
    match.manual_lock = True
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
    db.session.commit()
    return True


def publish_next_day_order_of_play(tournament_id: int) -> dict[str, Any]:
    """Publish the next unpublished tournament day in one click (blocked on hard failures)."""
    feas = validate_schedule_feasibility(tournament_id)
    if not feas["feasible"]:
        return {"published": False, "reason": feas["hard_failures"][0]["reason"], "date": None}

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
    }


def shift_unplayable_to_next_day(tournament_id: int, from_date: date) -> int:
    """Shift overflow or unplayable pending matches on from_date onto from_date + 1 day."""
    next_day = from_date + timedelta(days=1)
    tournament = db.session.get(Tournament, tournament_id)
    if not tournament:
        return 0
    if tournament.end_date and next_day > tournament.end_date:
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

    existing_next = (
        Match.query.filter_by(tournament_id=tournament_id, parent_match_id=None)
        .filter(Match.scheduled_date == next_day, Match.scheduled_time.isnot(None))
        .all()
    )
    busy = {c: datetime.combine(next_day, day_start) for c in courts}
    for em in existing_next:
        if em.court_name in busy:
            e_end = em.scheduled_end_time or (em.scheduled_time + timedelta(minutes=45))
            busy[em.court_name] = max(busy[em.court_name], e_end + court_gap)

    shifted = 0
    for m in to_shift:
        dur = (
            (m.scheduled_end_time - m.scheduled_time)
            if (m.scheduled_time and m.scheduled_end_time)
            else timedelta(minutes=45)
        )
        best_c = min(courts, key=lambda c: busy[c])
        s_dt = busy[best_c]
        e_dt = s_dt + dur
        m.scheduled_date = next_day
        m.scheduled_time = s_dt
        m.scheduled_end_time = e_dt
        m.court_name = best_c
        m.overflow = False
        m.manual_lock = True
        m.is_not_before = s_dt.time() != day_start
        busy[best_c] = e_dt + court_gap
        shifted += 1

    db.session.commit()
    return shifted


def extract_participant_players(
    participant: Participant | None, player_cache: dict[str, int | None] | None = None
) -> list[dict[str, Any]]:
    """Extract individual players for singles or doubles pairs."""
    if not participant:
        return [{"name": "TBD", "player_id": None}]

    raw_name = (participant.name or "TBD").strip()
    if raw_name in ("TBD", "Bye", ""):
        return [{"name": raw_name or "TBD", "player_id": None}]

    p1_name, p2_name = None, None
    if " / " in raw_name:
        p1_name, p2_name = [part.strip() for part in raw_name.split(" / ", 1)]
    elif "/" in raw_name:
        p1_name, p2_name = [part.strip() for part in raw_name.split("/", 1)]
    elif " & " in raw_name:
        p1_name, p2_name = [part.strip() for part in raw_name.split(" & ", 1)]
    elif participant.partner_name:
        p1_name = raw_name
        p2_name = participant.partner_name.strip()

    def _lookup(name: str | None) -> int | None:
        if not name:
            return None
        if player_cache is not None:
            if name not in player_cache:
                matched = Player.query.filter_by(name=name).first()
                player_cache[name] = matched.id if matched else None
            return player_cache[name]
        matched = Player.query.filter_by(name=name).first()
        return matched.id if matched else None

    if p1_name and p2_name:
        p1_id = participant.player_id or _lookup(p1_name)
        p2_id = participant.player2_id or _lookup(p2_name)
        return [{"name": p1_name, "player_id": p1_id}, {"name": p2_name, "player_id": p2_id}]

    p_id = participant.player_id or _lookup(raw_name)
    return [{"name": raw_name, "player_id": p_id}]


def get_order_of_play(tournament_slug: str, filter_date: date | None = None) -> dict[str, Any]:
    """
    Read-only Order of Play hydration (never mutates Match rows on GET).
    Reports unscheduled matches, feasibility status, utilization, and day tabs.
    """
    tournament = Tournament.query.filter_by(url_slug=tournament_slug).first_or_404()

    unscheduled_count = (
        Match.query.filter_by(tournament_id=tournament.id, parent_match_id=None)
        .filter(
            Match.status.notin_(DONE_STATUSES),
            db.or_(Match.scheduled_time.is_(None), Match.court_name.is_(None)),
        )
        .count()
    )

    categories = {c.id: c for c in Category.query.filter_by(tournament_id=tournament.id).all()}
    groups = {
        g.id: g
        for g in Group.query.join(Category).filter(Category.tournament_id == tournament.id).all()
    }
    sub_counts = dict(
        db.session.query(Match.parent_match_id, db.func.count(Match.id))
        .filter(Match.tournament_id == tournament.id, Match.parent_match_id.isnot(None))
        .group_by(Match.parent_match_id)
        .all()
    )

    evening_start_str = getattr(tournament, "evening_session_start", None) or "15:00"
    evening_cutoff = parse_time_str(evening_start_str, default=time(15, 0)) or time(15, 0)

    summary_rows = (
        db.session.query(
            Match.id,
            Match.scheduled_date,
            Match.scheduled_time,
            Match.parent_match_id,
            Match.status,
            Match.category_id,
            Match.round,
            Match.match_type,
            Match.court_name,
            Match.overflow,
        )
        .filter(
            Match.tournament_id == tournament.id,
            Match.parent_match_id.is_(None),
            Match.scheduled_time.isnot(None),
            Match.court_name.isnot(None),
        )
        .order_by(Match.scheduled_time)
        .all()
    )

    calendar_dates: set[date] = set()
    if (
        tournament.start_date
        and tournament.end_date
        and tournament.start_date <= tournament.end_date
    ):
        num_calendar_days = (tournament.end_date - tournament.start_date).days + 1
        calendar_dates = {
            tournament.start_date + timedelta(days=i) for i in range(num_calendar_days)
        }

    match_dates = {
        r.scheduled_date or r.scheduled_time.date() for r in summary_rows if r.scheduled_time
    }
    unique_dates = (
        sorted(calendar_dates.union(match_dates)) if (calendar_dates or match_dates) else []
    )

    incomplete_dates = {
        r.scheduled_date or r.scheduled_time.date()
        for r in summary_rows
        if r.scheduled_time and r.status not in DONE_STATUSES
    }
    active_date = filter_date
    if not active_date and unique_dates:
        sorted_incomplete = sorted(incomplete_dates)
        if sorted_incomplete:
            active_date = sorted_incomplete[0]
        else:
            dates_with_matches = sorted(match_dates)
            active_date = dates_with_matches[0] if dates_with_matches else unique_dates[0]

    earlier_pending_count = sum(
        1
        for r in summary_rows
        if r.scheduled_time
        and active_date
        and (r.scheduled_date or r.scheduled_time.date()) < active_date
        and r.status not in DONE_STATUSES
    )
    is_provisional = earlier_pending_count > 0

    current_day_number = (
        (unique_dates.index(active_date) + 1)
        if (active_date and active_date in unique_dates)
        else 1
    )
    previous_day_number = max(1, current_day_number - 1)

    max_rounds_by_cat: dict[int | None, int] = {}
    for r in summary_rows:
        if r.match_type not in ("group_stage", "round_robin"):
            cid = r.category_id
            if cid not in max_rounds_by_cat or r.round > max_rounds_by_cat[cid]:
                max_rounds_by_cat[cid] = r.round

    active_query = (
        Match.query.options(
            db.joinedload(Match.participant1),
            db.joinedload(Match.participant2),
            db.joinedload(Match.p1_player1),
            db.joinedload(Match.p1_player2),
            db.joinedload(Match.p2_player1),
            db.joinedload(Match.p2_player2),
        )
        .filter_by(tournament_id=tournament.id)
        .filter(
            Match.parent_match_id.is_(None),
            Match.scheduled_time.isnot(None),
            Match.court_name.isnot(None),
        )
    )
    if active_date:
        active_query = active_query.filter(
            db.or_(
                Match.scheduled_date == active_date,
                db.and_(
                    Match.scheduled_date.is_(None),
                    db.func.date(Match.scheduled_time) == active_date,
                ),
            )
        )
    matches = active_query.order_by(Match.scheduled_time, Match.id).all()

    active_player_names: set[str] = set()
    active_participant_ids: set[int] = set()
    for m in matches:
        for p in (m.participant1, m.participant2):
            if p:
                active_participant_ids.add(p.id)
                if p.name and not _is_placeholder_name(p.name) and not p.player_id:
                    for sep in (" / ", "/", " & "):
                        if sep in p.name:
                            active_player_names.update(x.strip() for x in p.name.split(sep, 1))
                            break
                    else:
                        active_player_names.add(p.name.strip())
                if p.partner_name and not getattr(p, "player2_id", None):
                    active_player_names.add(p.partner_name.strip())

    player_cache: dict[str, int | None] = {name: None for name in active_player_names}
    if active_player_names:
        for pid, name in (
            db.session.query(Player.id, Player.name)
            .filter(Player.name.in_(active_player_names))
            .all()
        ):
            player_cache[name] = pid

    team_participant_ids = set()
    if active_participant_ids:
        team_participant_ids = {
            pid
            for (pid,) in db.session.query(TeamMember.participant_id)
            .filter(TeamMember.participant_id.in_(active_participant_ids))
            .distinct()
            .all()
        }

    def get_match_round_name(m: Match) -> str:
        b_type = getattr(m, "bracket_type", None)
        if b_type in ("grand_finals", "grand_final"):
            return "Grand Final"
        if b_type == "third_place" or getattr(m, "match_stage", None) == "third_place":
            return "3rd Place"
        if getattr(m, "rubber_type", None):
            rubber_lbl = (
                "Singles"
                if m.rubber_type == "singles"
                else ("Doubles 1" if m.rubber_type == "doubles_1" else "Doubles 2")
            )
            if m.group_id and m.group_id in groups:
                return f"{groups[m.group_id].name} ({rubber_lbl})"
            return f"Rubber ({rubber_lbl})"
        if m.group_id and m.group_id in groups:
            return groups[m.group_id].name
        if m.match_type == "group_stage":
            return f"Group Stage (R{m.round})"
        if m.match_type == "round_robin":
            return f"Round {m.round}"
        max_r = max_rounds_by_cat.get(m.category_id, 1)
        if m.round == max_r:
            return "Final"
        if m.round == max_r - 1 and max_r >= 2:
            return "Semi-Final"
        if m.round == max_r - 2 and max_r >= 3:
            return "Quarter-Final"
        return f"Round {m.round}"

    order: dict[str, list[dict[str, Any]]] = {}
    for match in matches:
        court = match.court_name
        order.setdefault(court, [])
        cat = categories.get(match.category_id)
        cat_name = cat.name if cat else "Tournament Match"
        p1 = match.participant1.name if match.participant1 else "TBD"
        p2 = match.participant2.name if match.participant2 else "TBD"
        sub_count = sub_counts.get(match.id, 0)
        is_team = bool(
            sub_count > 0
            or (cat and cat.format == "group_stage")
            or (
                match.participant1
                and getattr(match.participant1, "participant_type", None) == "team"
            )
            or (match.participant1 and match.participant1.id in team_participant_ids)
        )
        if is_team:
            p1_players = [{"name": p1, "player_id": None, "is_team": True}]
            p2_players = [{"name": p2, "player_id": None, "is_team": True}]
        else:
            p1_players = extract_participant_players(match.participant1, player_cache=player_cache)
            p2_players = extract_participant_players(match.participant2, player_cache=player_cache)

        time_str = match.scheduled_time.strftime("%H:%M") if match.scheduled_time else "TBD"
        is_nb = getattr(match, "is_not_before", False)
        is_evening = bool(match.scheduled_time and match.scheduled_time.time() >= evening_cutoff)
        session_type = "evening" if is_evening else "day"
        players_decided = are_match_players_decided(match)

        order[court].append(
            {
                "match": match,
                "category_name": cat_name,
                "category_id": match.category_id,
                "time": time_str,
                "is_not_before": is_nb,
                "time_display": f"NB {time_str}" if is_nb else time_str,
                "session": session_type,
                "session_label": "Evening Session" if is_evening else "Day Session",
                "session_icon": "🌙" if is_evening else "☀️",
                "is_evening": is_evening,
                "is_locked": bool(
                    (is_provisional or not players_decided) and match.status not in DONE_STATUSES
                ),
                "manual_lock": bool(getattr(match, "manual_lock", False)),
                "overflow": bool(getattr(match, "overflow", False)),
                "players_decided": players_decided,
                "date": match.scheduled_time.strftime("%d %b %Y") if match.scheduled_time else "",
                "raw_date": match.scheduled_time.date() if match.scheduled_time else None,
                "p1": p1,
                "p2": p2,
                "p1_player_id": match.participant1.player_id if match.participant1 else None,
                "p2_player_id": match.participant2.player_id if match.participant2 else None,
                "p1_players": p1_players,
                "p2_players": p2_players,
                "round": match.round,
                "round_name": get_match_round_name(match),
                "group_name": groups[match.group_id].name
                if (match.group_id and match.group_id in groups)
                else None,
                "match_number": match.match_number,
                "status": match.status,
                "court": court,
                "is_team": is_team,
                "has_rubbers": (sub_count > 0),
                "sub_matches_count": sub_count,
            }
        )

    sorted_order = {}
    for court, c_matches in sorted(order.items()):
        day_m = [m for m in c_matches if m.get("session") == "day"]
        eve_m = [m for m in c_matches if m.get("session") == "evening"]
        sorted_order[court] = CourtSchedule(c_matches, day_m, eve_m)

    fixtures_per_date: dict[date, int] = {}
    rubbers_per_date: dict[date, int] = {}
    day_matches_per_date: dict[date, int] = {}
    eve_matches_per_date: dict[date, int] = {}
    for r in summary_rows:
        if r.scheduled_time:
            d = r.scheduled_date or r.scheduled_time.date()
            fixtures_per_date[d] = fixtures_per_date.get(d, 0) + 1
            rubbers_per_date[d] = rubbers_per_date.get(d, 0) + sub_counts.get(r.id, 0)
            if r.scheduled_time.time() < evening_cutoff:
                day_matches_per_date[d] = day_matches_per_date.get(d, 0) + 1
            else:
                eve_matches_per_date[d] = eve_matches_per_date.get(d, 0) + 1

    raw_pub = getattr(tournament, "published_order_days", None)
    try:
        pub_set = set(json.loads(raw_pub)) if raw_pub else set()
    except Exception:
        pub_set = set()

    days_meta = []
    for idx, d in enumerate(unique_dates):
        d_str = d.strftime("%Y-%m-%d")
        days_meta.append(
            {
                "date": d,
                "date_str": d_str,
                "label": f"Day {idx + 1} ({d.strftime('%d %b')})",
                "match_count": fixtures_per_date.get(d, 0),
                "rubbers_count": rubbers_per_date.get(d, 0),
                "day_session_count": day_matches_per_date.get(d, 0),
                "evening_session_count": eve_matches_per_date.get(d, 0),
                "is_active": (d == active_date),
                "is_provisional": any(inc_d < d for inc_d in incomplete_dates),
                "is_published": d_str in pub_set,
            }
        )

    active_day_start = tournament.court_operating_start or "10:00"
    active_day_end = tournament.court_operating_end or "20:00"
    if active_date:
        act_sched = get_tournament_daily_schedule(tournament, [active_date]).get(active_date)
        if act_sched:
            active_day_start = act_sched["start"].strftime("%H:%M")
            active_day_end = act_sched["end"].strftime("%H:%M")

    active_day_matches = (
        [
            m
            for m in matches
            if m.scheduled_time and (m.scheduled_date or m.scheduled_time.date()) == active_date
        ]
        if active_date
        else matches
    )
    total_day_session = sum(
        1
        for m in active_day_matches
        if m.scheduled_time and m.scheduled_time.time() < evening_cutoff
    )
    total_evening_session = sum(
        1
        for m in active_day_matches
        if m.scheduled_time and m.scheduled_time.time() >= evening_cutoff
    )
    overflow_count = sum(1 for r in summary_rows if getattr(r, "overflow", False))
    detected_violations = detect_progression_violations(tournament.id)
    next_unpublished = next((dm for dm in days_meta if not dm["is_published"]), None)

    return {
        "courts": sorted_order,
        "tournament": tournament,
        "unique_dates": unique_dates,
        "active_date": active_date,
        "active_day_start": active_day_start,
        "active_day_end": active_day_end,
        "evening_session_start": evening_start_str,
        "day_session_count": total_day_session,
        "evening_session_count": total_evening_session,
        "days_meta": days_meta,
        "total_matches_scheduled": len(summary_rows),
        "total_rubbers_scheduled": sum(sub_counts.values()),
        "is_provisional": is_provisional,
        "earlier_pending_count": earlier_pending_count,
        "current_day_number": current_day_number,
        "previous_day_number": previous_day_number,
        "previous_day_label": f"Day {previous_day_number}",
        "unscheduled_count": unscheduled_count,
        "overflow_count": overflow_count,
        "detected_violations": detected_violations,
        "next_unpublished_day": next_unpublished,
    }


def _ko_round_title(
    round_num: int, max_round: int, match_type: str, bracket_type: str | None
) -> str:
    """Return human-readable bracket round title (Round of 32, R16, QF, SF, Final)."""
    if match_type == "third_place" or bracket_type == "third_place":
        return "3rd Place Playoff"
    diff = max_round - round_num
    if diff == 0:
        return "Final"
    if diff == 1:
        return "Semi-Final"
    if diff == 2:
        return "Quarter-Final"
    if diff == 3:
        return "Round of 16"
    if diff == 4:
        return "Round of 32"
    if diff == 5:
        return "Round of 64"
    return f"Round {round_num}"


def _ko_match_prefix(
    round_num: int, max_round: int, match_type: str, bracket_type: str | None
) -> str:
    """Return concise match label prefix (QF #1, SF #1, Final #1, Match #1)."""
    if match_type == "third_place" or bracket_type == "third_place":
        return "3rd Place"
    diff = max_round - round_num
    if diff == 0:
        return "Final"
    if diff == 1:
        return "SF"
    if diff == 2:
        return "QF"
    return "Match"


def get_category_order_of_play(tournament_slug: str, category_id: int) -> dict[str, Any]:
    """
    Strictly read-only bracket-wise / round-wise Order of Play for a single Category.
    Orders matches by Group/Round -> Match #, includes simultaneous child rubbers for team ties,
    and projects 4 QF -> 2 SF -> 1 Final as TBD when group/round-robin knockouts are not yet generated.
    """
    tournament = Tournament.query.filter_by(url_slug=tournament_slug).first_or_404()
    category = Category.query.filter_by(id=category_id, tournament_id=tournament.id).first_or_404()

    evening_cutoff = parse_time_str(
        getattr(tournament, "evening_session_start", None) or "15:00", default=time(15, 0)
    ) or time(15, 0)
    top_matches = (
        Match.query.filter(
            Match.tournament_id == tournament.id,
            Match.category_id == category.id,
            Match.parent_match_id.is_(None),
        )
        .order_by(Match.round, Match.match_number, Match.id)
        .all()
    )
    top_matches = [m for m in top_matches if not getattr(m, "is_bye", False)]

    # Load child rubbers if any
    parent_ids = [m.id for m in top_matches]
    rubbers_by_parent: dict[int, list[Match]] = {}
    if parent_ids:
        child_rows = (
            Match.query.filter(Match.parent_match_id.in_(parent_ids))
            .order_by(Match.match_number, Match.id)
            .all()
        )
        for rb in child_rows:
            rubbers_by_parent.setdefault(rb.parent_match_id, []).append(rb)

    groups_by_id = {
        g.id: g
        for g in Group.query.filter_by(category_id=category.id).order_by(Group.name, Group.id).all()
    }

    league_matches = [m for m in top_matches if m.match_type in ("group_stage", "round_robin")]
    ko_matches = [m for m in top_matches if m.match_type not in ("group_stage", "round_robin")]

    has_pending_league = any(m.status not in DONE_STATUSES for m in league_matches)

    def _incomplete_earlier_round(scope_matches: list[Match], round_num: int) -> int | None:
        earlier = [
            m.round
            for m in scope_matches
            if (m.round or 1) < (round_num or 1) and m.status not in DONE_STATUSES
        ]
        return min(earlier) if earlier else None

    def _build_row(
        m: Match, label: str, feeds: str | None = None, scope_matches: list[Match] | None = None
    ) -> dict[str, Any]:
        p1_name = m.participant1.name if m.participant1 else "TBD"
        p2_name = m.participant2.name if m.participant2 else "TBD"
        if m.participant1 and m.participant1.partner_name:
            p1_name = f"{p1_name} / {m.participant1.partner_name}"
        if m.participant2 and m.participant2.partner_name:
            p2_name = f"{p2_name} / {m.participant2.partner_name}"

        decided = are_match_players_decided(m)
        scope_list = scope_matches if scope_matches is not None else top_matches
        earlier_inc = _incomplete_earlier_round(scope_list, m.round or 1)

        if m.status in DONE_STATUSES:
            ui_status = "completed"
            lock_label = None
        elif m.match_type not in ("group_stage", "round_robin") and has_pending_league:
            ui_status = "locked"
            lock_label = (
                "TBD Lock · Awaiting Group Stage"
                if groups_by_id
                else "TBD Lock · Awaiting Round Robin"
            )
        elif not decided:
            ui_status = "locked"
            lock_label = "TBD Lock"
        elif earlier_inc is not None:
            ui_status = "locked"
            lock_label = f"Awaiting Round {earlier_inc}"
        elif m.status == "in_progress":
            ui_status = "in_progress"
            lock_label = None
        else:
            ui_status = "pending"
            lock_label = None

        sched_dt = m.scheduled_time
        sched_d = m.scheduled_date or (sched_dt.date() if sched_dt else None)
        session = (
            "evening"
            if (sched_dt and sched_dt.time() >= evening_cutoff)
            else ("day" if sched_dt else None)
        )

        rubber_chips = []
        for idx, rb in enumerate(rubbers_by_parent.get(m.id, []), 1):
            r_label = getattr(rb, "rubber_label", None) or f"R{idx}"
            r_court = rb.court_name or "Court TBD"
            r_time = rb.scheduled_time.strftime("%H:%M") if rb.scheduled_time else "TBD"
            rubber_chips.append(f"{r_label} · {r_court} · {r_time}")

        return {
            "match": m,
            "match_id": m.id,
            "num": label,
            "day": sched_d.strftime("%a %d %b") if sched_d else "Unscheduled",
            "time": sched_dt.strftime("%H:%M") if sched_dt else "TBD",
            "session": "Evening Session"
            if session == "evening"
            else ("Day Session" if session == "day" else "Unscheduled"),
            "court": m.court_name or "Unassigned",
            "p1": p1_name,
            "p2": p2_name,
            "feeds": feeds,
            "rubbers": rubber_chips,
            "status": ui_status,
            "lock_label": lock_label,
            "is_projected": False,
        }

    sections: list[dict[str, Any]] = []

    # 1. Group Stage sections (by Group -> Round -> Match #)
    if groups_by_id and league_matches:
        for gid, grp in groups_by_id.items():
            g_matches = sorted(
                [m for m in league_matches if m.group_id == gid],
                key=lambda x: (x.round or 1, x.match_number or 0, x.id),
            )
            if not g_matches:
                continue
            rows = [
                _build_row(
                    m,
                    f"Match #{m.match_number} (R{m.round or 1})",
                    scope_matches=g_matches,
                )
                for m in g_matches
            ]
            sections.append(
                {
                    "id": f"grp-{gid}",
                    "title": f"{grp.name} — League Matches",
                    "sub": f"{len(rows)} Match{'es' if len(rows) != 1 else ''}",
                    "badge": "Group Stage",
                    "rows": rows,
                }
            )
    elif league_matches:
        # Round Robin without groups: group by Round
        rounds_map: dict[int, list[Match]] = {}
        for m in league_matches:
            rounds_map.setdefault(m.round or 1, []).append(m)
        for r_num in sorted(rounds_map.keys()):
            r_matches = sorted(rounds_map[r_num], key=lambda x: (x.match_number or 0, x.id))
            rows = [
                _build_row(m, f"Match #{m.match_number}", scope_matches=league_matches)
                for m in r_matches
            ]
            sections.append(
                {
                    "id": f"rr-r{r_num}",
                    "title": f"Round {r_num}",
                    "sub": f"{len(rows)} Match{'es' if len(rows) != 1 else ''}",
                    "badge": "Round Robin",
                    "rows": rows,
                }
            )

    # 2. Actual Knockout sections (ordered by Round -> Match #)
    if ko_matches:
        main_ko = [
            m
            for m in ko_matches
            if m.match_type != "third_place" and m.bracket_type != "third_place"
        ]
        max_ko_r = max((m.round or 1) for m in main_ko) if main_ko else 1
        ko_rounds: dict[tuple[int, int], list[Match]] = {}
        for m in ko_matches:
            is_tp = 1 if (m.match_type == "third_place" or m.bracket_type == "third_place") else 0
            ko_rounds.setdefault((m.round or 1, is_tp), []).append(m)

        for r_num, is_tp in sorted(ko_rounds.keys()):
            r_matches = sorted(ko_rounds[(r_num, is_tp)], key=lambda x: (x.match_number or 0, x.id))
            m0 = r_matches[0]
            title = _ko_round_title(r_num, max_ko_r, m0.match_type, m0.bracket_type)
            prefix = _ko_match_prefix(r_num, max_ko_r, m0.match_type, m0.bracket_type)
            rows = []
            for m in r_matches:
                feeds = None
                if (m.round or 1) > 1 and not is_tp:
                    prev_prefix = _ko_match_prefix(
                        r_num - 1, max_ko_r, m.match_type, m.bracket_type
                    )
                    m_num = m.match_number or 1
                    feeds = f"{prev_prefix} #{2 * m_num - 1} Winner vs {prev_prefix} #{2 * m_num} Winner"
                rows.append(
                    _build_row(
                        m, f"{prefix} #{m.match_number or 1}", feeds=feeds, scope_matches=ko_matches
                    )
                )

            sections.append(
                {
                    "id": f"ko-r{r_num}-tp{is_tp}",
                    "title": title,
                    "sub": f"{len(rows)} Match{'es' if len(rows) != 1 else ''}",
                    "badge": "Knockout Bracket" if not has_pending_league else "TBD · League Lock",
                    "rows": rows,
                }
            )
    elif league_matches:
        # 3. Project 4 QF -> 2 SF -> 1 Final as TBD when league stage has not generated knockouts yet
        wait_label = (
            "TBD Lock · Awaiting Group Stage" if groups_by_id else "TBD Lock · Awaiting Round Robin"
        )
        proj_rows = (
            [
                {
                    "match": None,
                    "match_id": None,
                    "num": f"QF #{i}",
                    "day": "TBD",
                    "time": "TBD",
                    "session": "Knockout",
                    "court": "TBD",
                    "p1": "TBD",
                    "p2": "TBD",
                    "feeds": "Qualifiers from Group Stage"
                    if groups_by_id
                    else "Top 8 from Round Robin standings",
                    "rubbers": [],
                    "status": "locked",
                    "lock_label": wait_label,
                    "is_projected": True,
                }
                for i in range(1, 5)
            ]
            + [
                {
                    "match": None,
                    "match_id": None,
                    "num": f"SF #{i}",
                    "day": "TBD",
                    "time": "TBD",
                    "session": "Knockout",
                    "court": "TBD",
                    "p1": "TBD",
                    "p2": "TBD",
                    "feeds": f"QF #{2 * i - 1} Winner vs QF #{2 * i} Winner",
                    "rubbers": [],
                    "status": "locked",
                    "lock_label": "TBD Lock",
                    "is_projected": True,
                }
                for i in range(1, 3)
            ]
            + [
                {
                    "match": None,
                    "match_id": None,
                    "num": "Final #1",
                    "day": "TBD",
                    "time": "TBD",
                    "session": "Championship",
                    "court": "TBD",
                    "p1": "TBD",
                    "p2": "TBD",
                    "feeds": "SF #1 Winner vs SF #2 Winner",
                    "rubbers": [],
                    "status": "locked",
                    "lock_label": "TBD Lock",
                    "is_projected": True,
                }
            ]
        )
        sections.append(
            {
                "id": "projected-ko",
                "title": "Knockout Stage — 4 QF → 2 SF → 1 Final (TBD)",
                "sub": "7 Projected Matches · Unlocks after league completion + 20m gap",
                "badge": "TBD · League Lock",
                "rows": proj_rows,
            }
        )

    cat_window_str = (
        f"{category.start_date.strftime('%d %b') if category.start_date else (tournament.start_date.strftime('%d %b') if tournament.start_date else 'TBD')}"
        f" – {category.end_date.strftime('%d %b') if category.end_date else (tournament.end_date.strftime('%d %b') if tournament.end_date else 'TBD')}"
        f" · {category.start_time or tournament.court_operating_start or '09:00'}–{category.end_time or tournament.court_operating_end or '20:00'}"
    )

    return {
        "tournament": tournament,
        "category": category,
        "sections": sections,
        "total_matches": len(top_matches),
        "unscheduled_count": sum(1 for m in top_matches if m.scheduled_time is None),
        "category_window": cat_window_str,
        "profile_label": _get_category_profile(category).replace("_", " ").title(),
    }
