"""Match progression rules, day-order validation, and category day windows."""

from __future__ import annotations

import json
import logging
from datetime import date, datetime, time

from app.domain.models import (
    Category,
    Match,
    Tournament,
    db,
)


from app.services.scheduling.common import (
    _is_bye_match,
    _is_placeholder_name,
    _match_scope,
    parse_time_str,
)

logger = logging.getLogger(__name__)
DONE_STATUSES = ("completed", "walkover", "retired", "bye", "cancelled")
ACTIVE_LOCKED_STATUSES = ("in_progress",) + DONE_STATUSES


def _is_strict_day_progression_mode(tournament: Tournament | None) -> bool:
    """Return True only when tournament uses strict 'order_of_play' day locking."""
    mode = (getattr(tournament, "order_of_play_mode", None) or "manual").strip().lower()
    return mode == "order_of_play"


def should_auto_schedule_order_of_play(tournament: Tournament | None) -> bool:
    """Return True only when Order of Play generation is enabled ('order_of_play' or 'dynamic')."""
    mode = (getattr(tournament, "order_of_play_mode", None) or "manual").strip().lower()
    return mode in ("order_of_play", "dynamic")


def detect_progression_violations(tournament_id: int) -> list[str]:
    """
    Read-only inspection of day-to-day, league-to-knockout, and scoped round violations.
    Never modifies any database rows.
    """
    tournament = db.session.get(Tournament, tournament_id)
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
    if _is_strict_day_progression_mode(tournament) and len(unique_dates) > 1:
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
    if _is_strict_day_progression_mode(tournament) and len(unique_dates) > 1:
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

    tournament = match.tournament or (
        db.session.get(Tournament, match.tournament_id) if match.tournament_id else None
    )
    if (
        match.scheduled_time
        and match.tournament_id
        and _is_strict_day_progression_mode(tournament)
    ):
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

        if _is_strict_day_progression_mode(tournament):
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
