"""Read-only Order of Play builders for tournaments and categories."""

from __future__ import annotations

import json
import logging
from datetime import date, time, timedelta
from typing import Any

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


from app.services.scheduling.common import (
    CourtSchedule,
    _is_placeholder_name,
    get_tournament_daily_schedule,
    parse_time_str,
)
from app.services.scheduling.progression import (
    _get_category_profile,
    are_match_players_decided,
    detect_progression_violations,
)

logger = logging.getLogger(__name__)
DONE_STATUSES = ("completed", "walkover", "retired", "bye", "cancelled")
ACTIVE_LOCKED_STATUSES = ("in_progress",) + DONE_STATUSES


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
        from app.services.utils.validation import normalize_player_name

        norm_name = normalize_player_name(name) or name
        if player_cache is not None:
            if norm_name not in player_cache:
                matched = Player.query.filter_by(name=norm_name).first()
                player_cache[norm_name] = matched.id if matched else None
            return player_cache[norm_name]
        matched = Player.query.filter_by(name=norm_name).first()
        return matched.id if matched else None

    if p1_name and p2_name:
        p1_id = participant.player_id or _lookup(p1_name)
        p2_id = participant.player2_id or _lookup(p2_name)
        return [{"name": p1_name, "player_id": p1_id}, {"name": p2_name, "player_id": p2_id}]

    p_id = participant.player_id or _lookup(raw_name)
    return [{"name": raw_name, "player_id": p_id}]


def get_order_of_play(
    tournament_slug: str, filter_date: date | None = None, include_unpublished: bool = False
) -> dict[str, Any]:
    """
    Read-only Order of Play hydration (never mutates Match rows on GET).
    Reports unscheduled matches, feasibility status, utilization, and day tabs.
    """
    tournament = Tournament.query.filter_by(url_slug=tournament_slug).first_or_404()

    all_cats = Category.query.filter_by(tournament_id=tournament.id).all()
    categories = {
        c.id: c for c in all_cats if include_unpublished or getattr(c, "draw_published", False)
    }
    configured_cat_ids = {
        cid
        for cid, c in categories.items()
        if getattr(c, "start_date", None) and getattr(c, "start_time", None)
    }

    unscheduled_count = (
        Match.query.filter_by(tournament_id=tournament.id, parent_match_id=None)
        .filter(
            Match.category_id.in_(configured_cat_ids) if configured_cat_ids else db.false(),
            Match.status.notin_(DONE_STATUSES),
            db.or_(Match.scheduled_time.is_(None), Match.court_name.is_(None)),
        )
        .count()
    )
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

    evening_start_str = getattr(tournament, "evening_session_start", None) or "16:00"
    evening_cutoff = parse_time_str(evening_start_str, default=time(16, 0)) or time(16, 0)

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
            Match.bracket_type,
            Match.court_name,
            Match.overflow,
        )
        .filter(
            Match.tournament_id == tournament.id,
            Match.category_id.in_(configured_cat_ids) if configured_cat_ids else db.false(),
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

    max_rounds_by_scope: dict[tuple[int | None, str, str], int] = {}
    for r in summary_rows:
        if r.match_type not in ("group_stage", "round_robin"):
            sk = (r.category_id, r.match_type, getattr(r, "bracket_type", None) or "main")
            if sk not in max_rounds_by_scope or r.round > max_rounds_by_scope[sk]:
                max_rounds_by_scope[sk] = r.round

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
            Match.category_id.in_(configured_cat_ids) if configured_cat_ids else db.false(),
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
        sk = (m.category_id, m.match_type, getattr(m, "bracket_type", None) or "main")
        max_r = max_rounds_by_scope.get(sk, 1)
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
        dur_mins = (
            getattr(match, "estimated_duration_minutes", None)
            or (getattr(cat, "planning_duration_minutes", None) if cat else None)
            or (cat.avg_match_duration if cat else None)
            or (tournament.avg_match_duration if tournament else None)
            or 45
        )
        start_minutes = (
            match.scheduled_time.hour * 60 + match.scheduled_time.minute
            if match.scheduled_time
            else 0
        )
        end_dt = (
            match.scheduled_end_time
            or (match.scheduled_time + timedelta(minutes=dur_mins))
            if match.scheduled_time
            else None
        )
        end_minutes = (
            end_dt.hour * 60 + end_dt.minute
            if end_dt
            else start_minutes + dur_mins
        )
        if end_minutes <= start_minutes:
            end_minutes = start_minutes + dur_mins

        order[court].append(
            {
                "match": match,
                "category_name": cat_name,
                "category_id": match.category_id,
                "time": time_str,
                "end_time": end_dt.strftime("%H:%M") if end_dt else "",
                "start_minutes": start_minutes,
                "end_minutes": end_minutes,
                "duration_minutes": max(20, end_minutes - start_minutes),
                "is_not_before": is_nb,
                "is_opener": False,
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
                "lane_track": 0,
            }
        )

    active_day_start = tournament.court_operating_start or "10:00"
    active_day_end = tournament.court_operating_end or "20:00"
    if active_date:
        act_sched = get_tournament_daily_schedule(tournament, [active_date]).get(active_date)
        if act_sched:
            active_day_start = act_sched["start"].strftime("%H:%M")
            active_day_end = act_sched["end"].strftime("%H:%M")

    # Mark day/court openers and assign non-overlapping lane tracks for Court Lanes view
    court_lane_tracks: dict[str, int] = {}
    sorted_order = {}
    timeline_matches: list[dict[str, Any]] = []
    for court, c_matches in sorted(order.items()):
        c_matches_sorted = sorted(
            c_matches, key=lambda item: (item["start_minutes"], item["match"].id)
        )
        min_start = c_matches_sorted[0]["start_minutes"] if c_matches_sorted else None
        track_ends: list[int] = []
        for item in c_matches_sorted:
            if item["time"] == active_day_start or (
                min_start is not None and item["start_minutes"] == min_start
            ):
                item["is_opener"] = True
                item["is_not_before"] = False
                item["time_display"] = item["time"]

            assigned_track = None
            for idx, t_end in enumerate(track_ends):
                if item["start_minutes"] >= t_end:
                    assigned_track = idx
                    track_ends[idx] = item["end_minutes"]
                    break
            if assigned_track is None:
                assigned_track = len(track_ends)
                track_ends.append(item["end_minutes"])
            item["lane_track"] = assigned_track

        court_lane_tracks[court] = max(len(track_ends), 1)
        day_m = [m for m in c_matches_sorted if m.get("session") == "day"]
        eve_m = [m for m in c_matches_sorted if m.get("session") == "evening"]
        sorted_order[court] = CourtSchedule(c_matches_sorted, day_m, eve_m)
        timeline_matches.extend(c_matches_sorted)

    timeline_matches.sort(key=lambda item: (item["start_minutes"], item["court"], item["match"].id))

    start_t = parse_time_str(active_day_start, default=time(8, 0)) or time(8, 0)
    end_t = parse_time_str(active_day_end, default=time(20, 0)) or time(20, 0)
    min_hour = start_t.hour
    max_hour = end_t.hour + (1 if end_t.minute > 0 else 0)
    if timeline_matches:
        min_m_hour = min(item["start_minutes"] // 60 for item in timeline_matches)
        max_m_hour = max((item["end_minutes"] + 59) // 60 for item in timeline_matches)
        min_hour = max(0, min(min_hour, min_m_hour))
        max_hour = min(24, max(max_hour, max_m_hour))
    if max_hour <= min_hour:
        max_hour = min(24, min_hour + 12)
    lane_ticks = [
        {"hour": h, "label": f"{h:02d}:00", "minutes": h * 60}
        for h in range(min_hour, max_hour + 1, 2)
    ]
    lane_bounds = {
        "min_hour": min_hour,
        "max_hour": max_hour,
        "start_minutes": min_hour * 60,
        "end_minutes": max_hour * 60,
        "total_minutes": max(60, (max_hour - min_hour) * 60),
        "ticks": lane_ticks,
    }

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
    active_day_overflow_count = sum(
        1 for item in timeline_matches if item["overflow"] and item["status"] == "pending"
    )
    total_team_ties_scheduled = sum(1 for r in summary_rows if sub_counts.get(r.id, 0) > 0)
    active_day_matches_count = len(timeline_matches)
    active_day_team_ties_count = sum(1 for item in timeline_matches if item["has_rubbers"])
    active_day_rubbers_count = sum(item["sub_matches_count"] for item in timeline_matches)
    detected_violations = detect_progression_violations(tournament.id)
    next_unpublished = next((dm for dm in days_meta if not dm["is_published"]), None)

    return {
        "courts": sorted_order,
        "timeline_matches": timeline_matches,
        "court_lane_tracks": court_lane_tracks,
        "lane_bounds": lane_bounds,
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
        "total_team_ties_scheduled": total_team_ties_scheduled,
        "total_rubbers_scheduled": sum(sub_counts.values()),
        "active_day_matches_count": active_day_matches_count,
        "active_day_team_ties_count": active_day_team_ties_count,
        "active_day_rubbers_count": active_day_rubbers_count,
        "is_provisional": is_provisional,
        "earlier_pending_count": earlier_pending_count,
        "current_day_number": current_day_number,
        "previous_day_number": previous_day_number,
        "previous_day_label": f"Day {previous_day_number}",
        "unscheduled_count": unscheduled_count,
        "overflow_count": overflow_count,
        "active_day_overflow_count": active_day_overflow_count,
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
        getattr(tournament, "evening_session_start", None) or "16:00", default=time(16, 0)
    ) or time(16, 0)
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

        winner_id = getattr(m, "winner_id", None) if ui_status == "completed" else None
        p1_is_winner = bool(winner_id and m.participant1_id and winner_id == m.participant1_id)
        p2_is_winner = bool(winner_id and m.participant2_id and winner_id == m.participant2_id)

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
            "p1_is_winner": p1_is_winner,
            "p2_is_winner": p2_is_winner,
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
