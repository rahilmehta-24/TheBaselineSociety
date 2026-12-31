"""Player analytics aggregation service for public portfolios and player dashboards."""

import re
from datetime import datetime
from typing import Any, Dict, List, Optional, Set, Tuple

from sqlalchemy.orm import joinedload

from app.domain.models import (
    Academy,
    AcademyMember,
    Match,
    Participant,
    Player,
    TeamMember,
    db,
)
from app.services.leaderboard import get_qualified_leaderboard_query
from app.services.utils.time_utils import format_datetime_ist


def _is_placeholder_match(match: Match) -> bool:
    """Return True if a match is a bye or missing either participant."""
    if getattr(match, "is_bye", False):
        return True
    if not match.participant1_id or not match.participant2_id:
        return True
    if getattr(match, "no_draw_reason", None):
        return True
    return False


def _determine_player_side(
    match: Match, player_id: int, direct_participant_ids: Set[int]
) -> Optional[int]:
    """Return 1 if player is on side 1, 2 if on side 2, or None if not directly in match."""
    if match.parent_match_id is not None:
        if player_id in (match.p1_player1_id, match.p1_player2_id):
            return 1
        if player_id in (match.p2_player1_id, match.p2_player2_id):
            return 2
        return None
    if match.participant1_id in direct_participant_ids:
        return 1
    if match.participant2_id in direct_participant_ids:
        return 2
    return None


def _is_doubles_match(match: Match, side: int) -> bool:
    """Infer whether a match is doubles from category, rubber type, or participant2."""
    if match.rubber_type in ("doubles_1", "doubles_2", "doubles"):
        return True
    if match.rubber_type == "singles":
        return False
    cat = getattr(match, "category", None)
    if cat is not None and getattr(cat, "is_doubles", False):
        return True
    part = match.participant1 if side == 1 else match.participant2
    if part is not None and (part.player2_id or part.partner_name):
        return True
    return False


def _is_group_stage_match(match: Match) -> bool:
    """Return True if match belongs to group stage or round robin."""
    return (match.match_type in ("round_robin", "group_stage")) or (match.group_id is not None)


def _format_round_label(match: Match) -> str:
    """Return a human-readable round label for a match."""
    if match.match_stage:
        stage_map = {
            "group": "Group Stage",
            "quarterfinal": "Quarter-Final",
            "semifinal": "Semi-Final",
            "final": "Final",
            "third_place": "3rd Place",
        }
        if match.match_stage in stage_map:
            return stage_map[match.match_stage]
    if _is_group_stage_match(match):
        if getattr(match, "group", None) and getattr(match.group, "name", None):
            return f"Group {match.group.name}"
        return "Group Stage"
    if match.match_type == "third_place" or match.bracket_type == "third_place":
        return "3rd Place"
    return f"Round {match.round or 1}"


def _parse_score_for_side(
    match: Match, side: int, is_win: bool
) -> Dict[str, Any]:
    """Parse match scoreline from the perspective of `side` (1 or 2)."""
    s1_raw = str(match.score1 or "").strip()
    s2_raw = str(match.score2 or "").strip()
    combined_lower = f"{s1_raw} {s2_raw}".lower()

    is_wo_ret = any(tok in combined_lower for tok in ("w/o", "walkover", "ret", "retired", "default"))

    cat = getattr(match, "category", None)
    fmt = (
        getattr(match, "scoring_format", None)
        or (getattr(cat, "scoring_format", None) if cat else None)
        or ""
    ).lower()

    # Format display score from player's perspective
    if s1_raw and s2_raw and s1_raw.isdigit() and s2_raw.isdigit():
        p1_pts, p2_pts = int(s1_raw), int(s2_raw)
        my_pts, opp_pts = (p1_pts, p2_pts) if side == 1 else (p2_pts, p1_pts)
        return {
            "format": "points",
            "games_won": 0,
            "games_lost": 0,
            "sets_won": 1 if is_win else 0,
            "sets_lost": 0 if is_win else 1,
            "tiebreaks_played": 0,
            "tiebreaks_won": 0,
            "bagels_won": 0,
            "breadsticks_won": 0,
            "is_wo_ret": is_wo_ret,
            "intensity": _classify_points_intensity(my_pts, opp_pts, is_wo_ret),
            "display_score": f"{my_pts}–{opp_pts}",
        }

    # Single-string points format like "21-17"
    if fmt == "points" and s1_raw and "," not in s1_raw:
        m_pts = re.search(r"(\d+)\s*[-:]\s*(\d+)", s1_raw)
        if m_pts:
            p1_pts, p2_pts = int(m_pts.group(1)), int(m_pts.group(2))
            my_pts, opp_pts = (p1_pts, p2_pts) if side == 1 else (p2_pts, p1_pts)
            return {
                "format": "points",
                "games_won": 0,
                "games_lost": 0,
                "sets_won": 1 if is_win else 0,
                "sets_lost": 0 if is_win else 1,
                "tiebreaks_played": 0,
                "tiebreaks_won": 0,
                "bagels_won": 0,
                "breadsticks_won": 0,
                "is_wo_ret": is_wo_ret,
                "intensity": _classify_points_intensity(my_pts, opp_pts, is_wo_ret),
                "display_score": f"{my_pts}–{opp_pts}",
            }

    # Games/sets format (e.g. "6-4, 4-6, [10-7]" or "7-6(4), 6-2")
    raw_line = s1_raw or s2_raw
    sets_won = 0
    sets_lost = 0
    games_won = 0
    games_lost = 0
    tiebreaks_played = 0
    tiebreaks_won = 0
    bagels_won = 0
    breadsticks_won = 0
    flipped_parts = []

    if raw_line and not is_wo_ret:
        for token in raw_line.split(","):
            part = token.strip()
            if not part or "-" not in part:
                if part:
                    flipped_parts.append(part)
                continue
            is_super_tb = part.startswith("[") and part.endswith("]")
            clean_part = part.strip("[]")
            left_raw, right_raw = clean_part.split("-", 1)
            tb_match = re.search(r"\((\d+)\)", clean_part)
            left_num = re.sub(r"\(.*?\)", "", left_raw).strip()
            right_num = re.sub(r"\(.*?\)", "", right_raw).strip()

            if left_num.isdigit() and right_num.isdigit():
                g1, g2 = int(left_num), int(right_num)
                my_g, opp_g = (g1, g2) if side == 1 else (g2, g1)
                if not is_super_tb:
                    games_won += my_g
                    games_lost += opp_g
                if my_g > opp_g:
                    sets_won += 1
                elif opp_g > my_g:
                    sets_lost += 1

                if is_super_tb or tb_match or (my_g >= 7 and opp_g >= 6) or (opp_g >= 7 and my_g >= 6):
                    tiebreaks_played += 1
                    if my_g > opp_g:
                        tiebreaks_won += 1

                if not is_super_tb:
                    if my_g == 6 and opp_g == 0:
                        bagels_won += 1
                    elif my_g == 6 and opp_g == 1:
                        breadsticks_won += 1

                tb_suffix = f"({tb_match.group(1)})" if tb_match else ""
                formatted_tok = f"[{my_g}-{opp_g}]" if is_super_tb else f"{my_g}-{opp_g}{tb_suffix}"
                flipped_parts.append(formatted_tok)
            else:
                flipped_parts.append(part)

    display_score = ", ".join(flipped_parts) if flipped_parts else (raw_line or ("W/O" if is_wo_ret else "—"))
    intensity = _classify_games_intensity(
        sets_won, sets_lost, games_won, games_lost, tiebreaks_played, is_wo_ret
    )

    return {
        "format": "games",
        "games_won": games_won,
        "games_lost": games_lost,
        "sets_won": sets_won,
        "sets_lost": sets_lost,
        "tiebreaks_played": tiebreaks_played,
        "tiebreaks_won": tiebreaks_won,
        "bagels_won": bagels_won,
        "breadsticks_won": breadsticks_won,
        "is_wo_ret": is_wo_ret,
        "intensity": intensity,
        "display_score": display_score,
    }


def _classify_points_intensity(my_pts: int, opp_pts: int, is_wo_ret: bool) -> str:
    if is_wo_ret or (my_pts == 0 and opp_pts == 0):
        return "competitive"
    diff = abs(my_pts - opp_pts)
    if diff <= 3:
        return "thriller"
    if diff >= 8:
        return "dominant"
    return "competitive"


def _classify_games_intensity(
    sets_won: int,
    sets_lost: int,
    games_won: int,
    games_lost: int,
    tiebreaks_played: int,
    is_wo_ret: bool,
) -> str:
    if is_wo_ret or (sets_won == 0 and sets_lost == 0):
        return "competitive"
    if (sets_won > 0 and sets_lost > 0) or tiebreaks_played > 0:
        return "thriller"
    if abs(games_won - games_lost) >= 4:
        return "dominant"
    return "competitive"


def _resolve_opponent_info(match: Match, side: int) -> Tuple[str, Optional[int]]:
    """Return (opponent_display_name, opponent_player_id) for the given side."""
    if match.parent_match_id is not None:
        opp_p1 = match.p2_player1 if side == 1 else match.p1_player1
        opp_p2 = match.p2_player2 if side == 1 else match.p1_player2
        names = [p.name for p in (opp_p1, opp_p2) if p and p.name]
        if names:
            return " & ".join(names), opp_p1.id if opp_p1 else None

    opp_part = match.participant2 if side == 1 else match.participant1
    if opp_part:
        return opp_part.name or "Opponent", opp_part.player_id
    return "Opponent", None


def _compute_streaks(chronological_results: List[bool]) -> Tuple[Dict[str, Any], int]:
    """Compute current streak dict and best win streak from chronological booleans."""
    if not chronological_results:
        return {"type": None, "count": 0, "label": "—"}, 0

    best_win = 0
    running_win = 0
    for won in chronological_results:
        if won:
            running_win += 1
            if running_win > best_win:
                best_win = running_win
        else:
            running_win = 0

    last_res = chronological_results[-1]
    curr_count = 0
    for won in reversed(chronological_results):
        if won == last_res:
            curr_count += 1
        else:
            break

    stype = "W" if last_res else "L"
    return {"type": stype, "count": curr_count, "label": f"{stype}{curr_count}"}, best_win


def _compute_leaderboard_rank(player: Player) -> Dict[str, Any]:
    """Return player's overall and age-category rank on the qualified leaderboard."""
    overall_players = get_qualified_leaderboard_query().with_entities(Player.id).all()
    overall_ids = [row[0] for row in overall_players]
    overall_total = len(overall_ids)
    overall_rank = (overall_ids.index(player.id) + 1) if player.id in overall_ids else None

    category_rank = None
    category_total = 0
    if player.age_category:
        cat_players = (
            get_qualified_leaderboard_query(category_filter=player.age_category)
            .with_entities(Player.id)
            .all()
        )
        cat_ids = [row[0] for row in cat_players]
        category_total = len(cat_ids)
        if player.id in cat_ids:
            category_rank = cat_ids.index(player.id) + 1

    return {
        "overall_rank": overall_rank,
        "overall_total": overall_total,
        "category_rank": category_rank,
        "category_total": category_total,
    }


def _resolve_verified_academy(player: Player) -> Optional[str]:
    """Return player's academy string or active AcademyMember academy name."""
    if player.academy and player.academy.strip():
        return player.academy.strip()
    if player.user_id:
        row = (
            db.session.query(Academy.name)
            .join(AcademyMember, AcademyMember.academy_id == Academy.id)
            .filter(
                AcademyMember.user_id == player.user_id,
                AcademyMember.membership_status == "ACTIVE",
            )
            .first()
        )
        if row and row[0]:
            return row[0].strip()
    return None


def _build_split_stat(wins: int, losses: int) -> Dict[str, Any]:
    played = wins + losses
    win_rate = round((wins / played) * 100.0, 1) if played > 0 else 0.0
    return {"played": played, "wins": wins, "losses": losses, "win_rate": win_rate}


def build_player_analytics(player: Player) -> Dict[str, Any]:
    """
    Build a comprehensive analytics payload for a player's public profile and dashboard.
    """
    direct_participants = Participant.query.filter(
        db.or_(Participant.player_id == player.id, Participant.player2_id == player.id)
    ).all()
    direct_participant_ids: Set[int] = {p.id for p in direct_participants}

    team_memberships = TeamMember.query.filter_by(player_id=player.id).all()
    team_participant_ids = [tm.participant_id for tm in team_memberships if tm.participant_id]
    all_participant_ids: Set[int] = direct_participant_ids | set(team_participant_ids)

    assigned_teams = []
    for tm in team_memberships:
        team = tm.participant
        if team:
            assigned_teams.append(
                {
                    "team": team,
                    "tournament": team.tournament,
                    "category": team.category,
                    "group": team.group,
                    "tier": tm.tier,
                    "role": "Captain"
                    if team.player_id == player.id
                    else (f"Tier {tm.tier}" if tm.tier else "Player"),
                    "teammates": team.team_members,
                }
            )

    # Fetch matches involving player directly or via team rubber
    match_filters = [
        Match.p1_player1_id == player.id,
        Match.p1_player2_id == player.id,
        Match.p2_player1_id == player.id,
        Match.p2_player2_id == player.id,
    ]
    if direct_participant_ids:
        match_filters.append(Match.participant1_id.in_(direct_participant_ids))
        match_filters.append(Match.participant2_id.in_(direct_participant_ids))

    raw_matches = (
        Match.query.options(
            joinedload(Match.tournament),
            joinedload(Match.category),
            joinedload(Match.group),
            joinedload(Match.participant1),
            joinedload(Match.participant2),
            joinedload(Match.p1_player1),
            joinedload(Match.p1_player2),
            joinedload(Match.p2_player1),
            joinedload(Match.p2_player2),
        )
        .filter(db.or_(*match_filters))
        .all()
    )

    # Identify parent team-tie match IDs that have sub-matches so we don't double-count
    parent_ids_with_rubbers = {m.parent_match_id for m in raw_matches if m.parent_match_id}

    upcoming_matches: List[Match] = []
    completed_entries: List[Tuple[Match, int]] = []

    for m in raw_matches:
        if _is_placeholder_match(m):
            continue
        if m.id in parent_ids_with_rubbers:
            continue
        side = _determine_player_side(m, player.id, direct_participant_ids)
        if side is None:
            continue
        if m.status in ("pending", "in_progress"):
            upcoming_matches.append(m)
        elif m.status == "completed":
            completed_entries.append((m, side))

    upcoming_matches.sort(key=lambda m: (m.scheduled_time is None, m.scheduled_time or datetime.max))

    # Sort completed chronologically for form/streak calculation
    completed_entries.sort(
        key=lambda item: (
            item[0].completed_at or item[0].scheduled_time or datetime.min,
            item[0].id,
        )
    )

    wins = 0
    losses = 0
    singles_w = singles_l = 0
    doubles_w = doubles_l = 0
    group_w = group_l = 0
    ko_w = ko_l = 0

    games_won = games_lost = 0
    sets_won = sets_lost = 0
    tiebreaks_played = tiebreaks_won = 0
    bagels_won = breadsticks_won = 0
    walkovers_ret = 0
    intensity_counts = {"dominant": 0, "competitive": 0, "thriller": 0}

    chronological_results: List[bool] = []
    match_log: List[Dict[str, Any]] = []

    for m, side in completed_entries:
        my_part_id = m.participant1_id if side == 1 else m.participant2_id
        is_win = bool(m.winner_id and my_part_id and m.winner_id == my_part_id)

        if is_win:
            wins += 1
        else:
            losses += 1
        chronological_results.append(is_win)

        is_dbl = _is_doubles_match(m, side)
        if is_dbl:
            if is_win:
                doubles_w += 1
            else:
                doubles_l += 1
        else:
            if is_win:
                singles_w += 1
            else:
                singles_l += 1

        if _is_group_stage_match(m):
            if is_win:
                group_w += 1
            else:
                group_l += 1
        else:
            if is_win:
                ko_w += 1
            else:
                ko_l += 1

        parsed = _parse_score_for_side(m, side, is_win)
        games_won += parsed["games_won"]
        games_lost += parsed["games_lost"]
        sets_won += parsed["sets_won"]
        sets_lost += parsed["sets_lost"]
        tiebreaks_played += parsed["tiebreaks_played"]
        tiebreaks_won += parsed["tiebreaks_won"]
        bagels_won += parsed["bagels_won"]
        breadsticks_won += parsed["breadsticks_won"]
        if parsed["is_wo_ret"]:
            walkovers_ret += 1
        intensity_counts[parsed["intensity"]] = intensity_counts.get(parsed["intensity"], 0) + 1

        opp_name, opp_player_id = _resolve_opponent_info(m, side)
        dt_val = m.completed_at or m.scheduled_time
        date_display = format_datetime_ist(dt_val, "%b %d, %Y") if dt_val else "—"

        match_log.append(
            {
                "match_id": m.id,
                "match": m,
                "is_win": is_win,
                "result": "W" if is_win else "L",
                "format_label": "Doubles" if is_dbl else "Singles",
                "stage_label": "Group" if _is_group_stage_match(m) else "Knockout",
                "round_label": _format_round_label(m),
                "opponent_name": opp_name,
                "opponent_player_id": opp_player_id,
                "score_display": parsed["display_score"],
                "tournament_name": m.tournament.name if m.tournament else "Tournament",
                "tournament_slug": m.tournament.url_slug if m.tournament else None,
                "category_name": m.category.name if m.category else "",
                "court_name": m.court_name or "",
                "date_display": date_display,
                "intensity": parsed["intensity"],
            }
        )

    # Fallback to stored player counters if no Match rows exist yet
    matches_played = wins + losses
    if matches_played == 0 and (player.matches_played or 0) > 0:
        matches_played = int(player.matches_played or 0)
        wins = int(player.matches_won or 0)
        losses = int(player.matches_lost or max(0, matches_played - wins))

    win_rate = round((wins / matches_played) * 100.0, 1) if matches_played > 0 else 0.0

    # Newest first for match_log display
    match_log_desc = list(reversed(match_log))
    recent_form = list(reversed(match_log[-10:]))  # up to last 10, newest or chronological
    recent_form_chrono = match_log[-10:]

    current_streak, best_win_streak = _compute_streaks(chronological_results)
    last5 = chronological_results[-5:]
    recent_win_rate = round((sum(1 for r in last5 if r) / len(last5)) * 100.0, 1) if last5 else 0.0
    form_delta = round(recent_win_rate - win_rate, 1) if last5 else 0.0

    # Tournament records & points trend
    records = sorted(
        list(player.tournament_records or []),
        key=lambda r: r.date_recorded or datetime.min,
    )
    titles_count = sum(1 for r in records if (r.round_reached or "").strip().lower() == "winner")
    finals_count = sum(
        1 for r in records if (r.round_reached or "").strip().lower() in ("winner", "runner-up")
    )
    podiums_count = sum(
        1
        for r in records
        if (r.round_reached or "").strip().lower()
        in ("winner", "runner-up", "semi-final", "3rd place")
    )

    unique_tournaments = {r.tournament_name for r in records if r.tournament_name}
    for p in direct_participants:
        if p.tournament and p.tournament.name:
            unique_tournaments.add(p.tournament.name)
    for item in assigned_teams:
        if item["tournament"] and item["tournament"].name:
            unique_tournaments.add(item["tournament"].name)

    max_record_pts = max((float(r.points_earned or 0.0) for r in records), default=0.0)
    points_trend = []
    cumulative_pts = 0.0
    for r in records[-8:]:
        pts = float(r.points_earned or 0.0)
        cumulative_pts += pts
        height_pct = int(round((pts / max_record_pts) * 100)) if max_record_pts > 0 else 15
        points_trend.append(
            {
                "tournament_name": r.tournament_name,
                "round_reached": r.round_reached or "Participant",
                "points": int(round(pts)),
                "cumulative": int(round(cumulative_pts)),
                "date_label": r.date_recorded.strftime("%b '%y") if r.date_recorded else "",
                "height_pct": max(12, height_pct),
            }
        )

    total_games = games_won + games_lost
    game_win_pct = round((games_won / total_games) * 100.0, 1) if total_games > 0 else 0.0
    total_sets = sets_won + sets_lost
    set_win_pct = round((sets_won / total_sets) * 100.0, 1) if total_sets > 0 else 0.0
    tiebreak_win_pct = (
        round((tiebreaks_won / tiebreaks_played) * 100.0, 1) if tiebreaks_played > 0 else 0.0
    )

    total_intensity = sum(intensity_counts.values())
    intensity_pcts = {
        k: round((v / total_intensity) * 100.0, 1) if total_intensity > 0 else 0.0
        for k, v in intensity_counts.items()
    }

    rank_info = _compute_leaderboard_rank(player)
    verified_academy = _resolve_verified_academy(player)

    return {
        "stats": {
            "matches_played": matches_played,
            "wins": wins,
            "losses": losses,
            "win_rate": win_rate,
            "total_points": int(round(player.total_points or 0)),
            "titles_count": titles_count,
            "finals_count": finals_count,
            "podiums_count": podiums_count,
            "tournaments_played": len(unique_tournaments),
        },
        "rank": rank_info,
        "verified_academy": verified_academy,
        "form": {
            "recent_matches": recent_form_chrono,
            "recent_matches_desc": recent_form,
            "current_streak": current_streak,
            "best_win_streak": best_win_streak,
            "recent_win_rate": recent_win_rate,
            "form_delta": form_delta,
        },
        "splits": {
            "singles": _build_split_stat(singles_w, singles_l),
            "doubles": _build_split_stat(doubles_w, doubles_l),
            "group_stage": _build_split_stat(group_w, group_l),
            "knockout": _build_split_stat(ko_w, ko_l),
        },
        "efficiency": {
            "games_won": games_won,
            "games_lost": games_lost,
            "game_diff": games_won - games_lost,
            "game_win_pct": game_win_pct,
            "sets_won": sets_won,
            "sets_lost": sets_lost,
            "set_win_pct": set_win_pct,
            "tiebreaks_played": tiebreaks_played,
            "tiebreaks_won": tiebreaks_won,
            "tiebreak_win_pct": tiebreak_win_pct,
            "bagels_won": bagels_won,
            "breadsticks_won": breadsticks_won,
            "walkovers_ret": walkovers_ret,
            "intensity_counts": intensity_counts,
            "intensity_pcts": intensity_pcts,
        },
        "points_trend": points_trend,
        "match_log": match_log_desc,
        "upcoming_matches": upcoming_matches,
        "match_history": [entry["match"] for entry in match_log_desc],
        "participant_ids": list(all_participant_ids),
        "assigned_teams": assigned_teams,
    }
