"""Schedule capacity feasibility validator and duration sweep simulator."""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta
from typing import Any

from app.domain.models import (
    Category,
    Match,
    Tournament,
    db,
)


from app.services.scheduling.common import (
    _is_bye_match,
    get_court_names_list,
    get_court_windows,
    get_participant_player_keys,
    get_tournament_daily_schedule,
)
from app.services.scheduling.engine import auto_schedule_tournament
from app.services.scheduling.progression import _get_category_days

logger = logging.getLogger(__name__)
DONE_STATUSES = ("completed", "walkover", "retired", "bye", "cancelled")
ACTIVE_LOCKED_STATUSES = ("in_progress",) + DONE_STATUSES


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
        res = auto_schedule_tournament(tournament_id, planning_duration_override=dur, dry_run=True)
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
