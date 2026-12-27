"""Shared category lifecycle, group sync, and knockout advancement helpers."""

from datetime import datetime, time
from flask import request

from app.services.utils.time_utils import now_utc
from app.services.utils.validation import parse_date_safe

from app.domain.models import (
    Group,
    Match,
    MatchAttachment,
    MatchScoreRevision,
    Participant,
    Player,
    PlayerCategoryTier,
    Registration,
    db,
)
from app.services.format_engine import get_format
from app.services.utils.audit import log_audit


def check_category_auto_completion(category):
    from app.domain.models import Group, Match

    rr_group_count = (
        Group.query.filter_by(category_id=category.id).count()
        if category.format in ["round_robin", "doubles_round_robin"]
        else 0
    )
    has_knockout = (
        category.format in ["single_elimination", "double_elimination"]
        or category.format == "group_stage"
        or (
            category.format in ["round_robin", "doubles_round_robin"]
            and rr_group_count >= 2
            and category.qualifiers_per_group
            and category.qualifiers_per_group > 0
        )
    )

    all_matches = Match.query.filter_by(category_id=category.id).all()
    if not all_matches:
        return False

    pending = any(
        m.status == "pending"
        and not getattr(m.participant1, "withdrawal_status", None)
        and not getattr(m.participant2, "withdrawal_status", None)
        for m in all_matches
    )
    if pending:
        return False

    if has_knockout:
        if category.format in ["group_stage", "round_robin", "doubles_round_robin"]:
            knockout_exists = any(
                m.match_type == "knockout"
                or m.bracket_type
                in ["winners", "losers", "grand_finals", "grand_final", "third_place"]
                for m in all_matches
            )
            if not knockout_exists:
                return False

    return True


def start_single_category(category, tournament, draw_size: int | None = None):
    """Helper to start a single category and generate brackets."""
    from app.domain.models import Participant, Match, db

    participants_list = (
        Participant.query.filter_by(category_id=category.id).order_by(Participant.id.asc()).all()
    )
    fmt = get_format(category.format)
    if fmt:
        if category.format in ["round_robin", "doubles_round_robin"] and (
            (category.num_groups and category.num_groups >= 2)
            or (category.teams_per_group and category.teams_per_group >= 3)
        ):
            import math

            total_players = len(participants_list)
            if not category.num_groups:
                category.num_groups = (
                    math.ceil(total_players / category.teams_per_group) if total_players > 0 else 1
                )

            from app.services.format_engine.group_stage.logic import GroupStageFormat

            matches_data = GroupStageFormat.generate(category, participants_list)
            for match_data in matches_data:
                sub_rubbers = match_data.pop("sub_matches", None)
                match_data["match_type"] = "round_robin"
                match = Match(**match_data, tournament_id=tournament.id)
                db.session.add(match)
                if sub_rubbers:
                    db.session.flush()
                    for s_data in sub_rubbers:
                        s_data["parent_match_id"] = match.id
                        s_data["category_id"] = category.id
                        s_data["match_type"] = "round_robin"
                        s_match = Match(**s_data, tournament_id=tournament.id)
                        db.session.add(s_match)
        elif category.format in ("single_elimination", "doubles_elimination"):
            from app.services.format_engine.single_elimination.logic import (
                DrawValidationError,
                generate_draw_plan,
            )

            if (
                category.format in ("single_elimination", "doubles_elimination")
                and category.is_doubles
            ):
                unpaired = [p for p in participants_list if not p.partner_name and not p.player2_id]
                if unpaired:
                    raise DrawValidationError(
                        f"Cannot generate draw: {len(unpaired)} unpaired singular player(s) remain in '{category.name}'. Pair all players first."
                    )

            plan = generate_draw_plan(participants_list, draw_size=draw_size)
            matches_data = plan["matches"]
            for match_data in matches_data:
                if "category_id" not in match_data:
                    match_data["category_id"] = category.id
                match = Match(**match_data, tournament_id=tournament.id)
                db.session.add(match)
            log_audit(
                action_type="SINGLE_ELIM_DRAW_GENERATED",
                target_id=category.id,
                target_name=f"{tournament.name} - {category.name}",
                reason="Single elimination draw generated with standard seed placement",
                details={
                    "tournament_id": tournament.id,
                    "category_id": category.id,
                    "draw_size": plan["draw_size"],
                    "seed_count": plan["seed_count"],
                    "rng_seed": plan["rng_seed"],
                    "seeded_players": plan["seed_assignments"],
                    "bye_positions": plan["bye_positions"],
                    "generated_at": plan["generated_at"],
                },
            )
        else:
            matches_data = fmt.generate(category, participants_list)
            for match_data in matches_data:
                sub_rubbers = match_data.pop("sub_matches", None)
                if "category_id" not in match_data:
                    match_data["category_id"] = category.id
                match = Match(**match_data, tournament_id=tournament.id)
                db.session.add(match)
                if sub_rubbers:
                    db.session.flush()
                    for s_data in sub_rubbers:
                        s_data["parent_match_id"] = match.id
                        s_data["category_id"] = category.id
                        s_match = Match(**s_data, tournament_id=tournament.id)
                        db.session.add(s_match)

    category.status = "in_progress"
    category.started_at = now_utc()
    db.session.commit()

    try:
        from app.services.scheduling.progression import should_auto_schedule_order_of_play

        if should_auto_schedule_order_of_play(tournament):
            from app.services.utils.scheduler import auto_schedule_tournament

            auto_schedule_tournament(tournament.id)
    except Exception:
        pass


def _extract_category_scoring_config(format_type, form):
    """Extract format-isolated scoring configuration for a category."""
    scoring_format = form.get("scoring_format") or "games"
    if scoring_format not in ("games", "points", "traditional_sets"):
        scoring_format = "games"

    knockout_scoring_format = form.get("knockout_scoring_format") or "same"
    if knockout_scoring_format not in ("same", "games", "points"):
        knockout_scoring_format = "same"

    win_by_margin = form.get("win_by_margin", type=int)
    if win_by_margin is None or win_by_margin < 1:
        win_by_margin = 2

    score_cap = form.get("score_cap", type=int)
    semifinal_target = form.get("semifinal_target", type=int)
    final_target = form.get("final_target", type=int)
    has_third_place_match = form.get("has_third_place_match") in ("on", "true", "1", True)
    tiebreak_at = form.get("tiebreak_at", type=int) or 6
    tiebreak_points = form.get("tiebreak_points", type=int) or 7
    final_num_sets = form.get("final_num_sets", type=int)

    base = {
        "knockout_scoring_format": knockout_scoring_format,
        "win_by_margin": win_by_margin,
        "score_cap": score_cap,
        "semifinal_target": semifinal_target,
        "final_target": final_target,
        "has_third_place_match": has_third_place_match,
        "tiebreak_at": tiebreak_at,
        "tiebreak_points": tiebreak_points,
        "final_num_sets": final_num_sets,
    }

    if format_type == "team_doubles_championship":
        base.update(
            {
                "scoring_format": "points",
                "knockout_scoring_format": "points",
                "num_sets": None,
                "games_per_set": None,
                "total_games": None,
                "points_to_win": form.get("points_to_win", type=int) or 21,
                "win_by_margin": form.get("win_by_margin", type=int) or 2,
                "score_cap": form.get("score_cap", type=int) or 25,
                "semifinal_target": form.get("semifinal_target", type=int) or 21,
                "final_target": form.get("final_target", type=int) or 21,
                "max_players_per_team": 3,
                "singles_count": 0,
                "doubles_count": 1,
            }
        )
        return base

    if format_type == "group_stage":
        from app.services.tennis_logic import derive_team_rubber_split

        raw_total = form.get("total_games", type=int)
        raw_points = form.get("points_to_win", type=int)
        raw_k = form.get("max_players_per_team", type=int)
        raw_s = form.get("singles_count", type=int)
        raw_d = form.get("doubles_count", type=int)
        s_count, d_count, derived_k = derive_team_rubber_split(raw_k or 5, raw_s, raw_d)
        resolved_k = (
            raw_k
            if (raw_s is None and raw_d is None and raw_k is not None)
            else (derived_k if (raw_s is not None or raw_d is not None or raw_k is not None) else 5)
        )
        base.update(
            {
                "scoring_format": scoring_format,
                "num_sets": form.get("num_sets", type=int) if scoring_format == "games" else None,
                "games_per_set": form.get("games_per_set", type=int)
                if scoring_format == "games"
                else None,
                "total_games": raw_total
                if raw_total is not None
                else (7 if scoring_format == "games" else None),
                "points_to_win": raw_points
                if raw_points is not None
                else (21 if scoring_format == "points" else None),
                "max_players_per_team": resolved_k,
                "singles_count": s_count,
                "doubles_count": d_count,
            }
        )
        return base

    if scoring_format == "traditional_sets":
        raw_sets = form.get("num_sets", type=int)
        base.update(
            {
                "scoring_format": "traditional_sets",
                "num_sets": raw_sets if raw_sets is not None else 3,
                "games_per_set": 6,
                "total_games": None,
                "points_to_win": None,
                "tiebreak_at": 6,
                "tiebreak_points": 7,
                "max_players_per_team": None,
                "singles_count": None,
                "doubles_count": None,
            }
        )
        return base

    if scoring_format == "points":
        raw_points = form.get("points_to_win", type=int)
        resolved_points = raw_points if raw_points is not None else 11
        if format_type in ("round_robin", "doubles_round_robin") and resolved_points == 11:
            base["win_by_margin"] = 1
        base.update(
            {
                "scoring_format": "points",
                "num_sets": None,
                "games_per_set": None,
                "total_games": None,
                "points_to_win": resolved_points,
                "max_players_per_team": None,
                "singles_count": None,
                "doubles_count": None,
            }
        )
        return base

    base.update(
        {
            "scoring_format": "games",
            "num_sets": form.get("num_sets", type=int) or 3,
            "games_per_set": form.get("games_per_set", type=int) or 6,
            "total_games": None,
            "points_to_win": None,
            "max_players_per_team": None,
            "singles_count": None,
            "doubles_count": None,
        }
    )
    return base


def _sync_category_groups(category, target_num_groups, rebalance_participants=False):
    """Ensure Group A..Group N exist for `category` and optionally re-seed participants."""
    from app.services.format_engine.group_stage.logic import GroupStageFormat

    target_num_groups = max(2, min(16, int(target_num_groups or 2)))
    existing_groups = Group.query.filter_by(category_id=category.id).order_by(Group.id).all()
    synced_groups = []

    for i in range(target_num_groups):
        g_name = f"Group {chr(65 + i)}"
        matched = next((g for g in existing_groups if g.name == g_name), None)
        if matched:
            synced_groups.append(matched)
        else:
            new_g = Group(category_id=category.id, name=g_name)
            db.session.add(new_g)
            db.session.flush()
            synced_groups.append(new_g)

    valid_ids = {g.id for g in synced_groups}
    category_participants = (
        Participant.query.filter_by(category_id=category.id).order_by(Participant.id.asc()).all()
    )

    # Clear participant references to removed groups before deleting excess Group rows
    for eg in existing_groups:
        if eg.id not in valid_ids:
            for p in category_participants:
                if p.group_id == eg.id:
                    p.group_id = None
            db.session.delete(eg)
    db.session.flush()

    if rebalance_participants:
        # In team leagues, only assign formed teams; in singles/doubles assign all participants
        is_team_event = bool(category.max_players_per_team and category.max_players_per_team > 1)
        assignable = (
            [p for p in category_participants if p.team_members]
            if is_team_event
            else category_participants
        )
        for p in assignable:
            p.group_id = None
        if assignable:
            GroupStageFormat._assign_groups_snake(
                assignable, synced_groups, teams_per_group=category.teams_per_group
            )

    return synced_groups


def _collect_draft_pool(category):
    """Return (tier_records, unassigned_players, teams, total_players) for Team Draft views."""

    raw_tier_records = (
        PlayerCategoryTier.query.filter_by(category_id=category.id)
        .order_by(PlayerCategoryTier.id.desc())
        .all()
    )
    tier_records = []
    tiered_player_ids = set()
    for tr in raw_tier_records:
        if tr.player_id and tr.player_id not in tiered_player_ids:
            tiered_player_ids.add(tr.player_id)
            tier_records.append(tr)
    tier_records.reverse()

    participants = (
        Participant.query.filter_by(category_id=category.id).order_by(Participant.id.asc()).all()
    )

    unassigned_players = []
    seen_unassigned_ids = set()

    for p in participants:
        if (
            not p.team_members
            and p.player_id
            and p.player_id not in tiered_player_ids
            and p.player_id not in seen_unassigned_ids
        ):
            player_obj = db.session.get(Player, p.player_id)
            if player_obj:
                unassigned_players.append(player_obj)
                seen_unassigned_ids.add(player_obj.id)

    registrations = Registration.query.filter_by(category_id=category.id, status="approved").all()
    for reg in registrations:
        if (
            reg.player_id
            and reg.player_id not in tiered_player_ids
            and reg.player_id not in seen_unassigned_ids
        ):
            player_obj = db.session.get(Player, reg.player_id)
            if player_obj:
                unassigned_players.append(player_obj)
                seen_unassigned_ids.add(player_obj.id)

    teams = [p for p in participants if p.team_members]
    total_players = len(tier_records) + len(unassigned_players)
    return tier_records, unassigned_players, teams, total_players


def _cleanup_category_matches_and_groups(category_id):
    """Safely clear matches, groups, and FK references on participants for a category."""
    match_ids = [
        row[0] for row in db.session.query(Match.id).filter_by(category_id=category_id).all()
    ]
    if match_ids:
        MatchAttachment.query.filter(MatchAttachment.match_id.in_(match_ids)).delete(
            synchronize_session=False
        )
        MatchScoreRevision.query.filter(MatchScoreRevision.match_id.in_(match_ids)).delete(
            synchronize_session=False
        )
        db.session.flush()

    # Delete child rubbers first before parent fixtures
    Match.query.filter_by(category_id=category_id).filter(Match.parent_match_id.isnot(None)).delete(
        synchronize_session=False
    )
    db.session.flush()
    Match.query.filter_by(category_id=category_id).delete(synchronize_session=False)
    db.session.flush()

    # Clear participant FK references to groups before deleting Group rows (required on Postgres)
    Participant.query.filter_by(category_id=category_id).update(
        {
            "group_id": None,
            "group_wins": 0,
            "group_losses": 0,
            "group_points": 0,
            "final_rank": None,
        },
        synchronize_session="fetch",
    )
    db.session.flush()

    Group.query.filter_by(category_id=category_id).delete(synchronize_session="fetch")
    db.session.flush()


class ScoreMatrixCell(dict):
    """Rich matrix cell holding match object, display string, and raw scores."""

    def __init__(self, match, is_p1, score_display="", val="", opp_val=""):
        super().__init__(
            match=match,
            is_p1=is_p1,
            score_display=score_display,
            val=val,
            opp_val=opp_val,
        )

    def __getattr__(self, name):
        try:
            return self[name]
        except KeyError:
            raise AttributeError(name)


def _build_score_matrix(match_list):
    matrix = {}
    for m in match_list:
        p1_id = getattr(m, "participant1_id", None)
        p2_id = getattr(m, "participant2_id", None)
        if p1_id and p2_id:
            s1 = str(getattr(m, "score1", "") or "").strip()
            s2 = str(getattr(m, "score2", "") or "").strip()
            score_display = ""
            rev_display = ""
            p1_val = s1
            p2_val = s2
            if s1 and s2 and ("-" not in s1 or s2):
                score_display = f"{s1}-{s2}"
                rev_display = f"{s2}-{s1}"
            elif s1 and "-" in s1:
                parts = s1.split("-")
                score_display = s1
                rev_display = f"{parts[1].strip()}-{parts[0].strip()}" if len(parts) == 2 else s1
                if len(parts) == 2:
                    p1_val = parts[0].strip()
                    p2_val = parts[1].strip()
            elif getattr(m, "status", "") == "completed" and getattr(m, "winner_id", None):
                score_display = "W" if m.winner_id == p1_id else "L"
                rev_display = "W" if m.winner_id == p2_id else "L"

            matrix[(p1_id, p2_id)] = ScoreMatrixCell(
                match=m,
                is_p1=True,
                score_display=score_display,
                val=p1_val,
                opp_val=p2_val,
            )
            matrix[(p2_id, p1_id)] = ScoreMatrixCell(
                match=m,
                is_p1=False,
                score_display=rev_display,
                val=p2_val,
                opp_val=p1_val,
            )
    return matrix


def sync_knockout_advancement(category):
    """
    Ensure all completed knockout matches have their winners advanced
    to the next round matches, and losers to third-place match if applicable.
    Also handles self-healing for any previous rounds whose next matches were not populated.
    """
    knockout_matches = (
        Match.query.filter_by(
            category_id=category.id,
            match_type="knockout",
            parent_match_id=None,
        )
        .order_by(Match.round.asc(), Match.match_number.asc())
        .all()
    )
    if not knockout_matches:
        return

    updated = False
    for m in knockout_matches:
        if m.status == "completed" and m.winner_id:
            next_round = m.round + 1
            next_match_num = (m.match_number + 1) // 2
            next_m = next(
                (
                    nm
                    for nm in knockout_matches
                    if nm.round == next_round
                    and nm.match_number == next_match_num
                    and (nm.bracket_type or "main") == (m.bracket_type or "main")
                ),
                None,
            )
            if next_m:
                if m.match_number % 2 == 1:
                    if next_m.participant1_id != m.winner_id:
                        next_m.participant1_id = m.winner_id
                        updated = True
                else:
                    if next_m.participant2_id != m.winner_id:
                        next_m.participant2_id = m.winner_id
                        updated = True

            # Third place match check for semifinals
            if (
                getattr(category, "has_third_place_match", False)
                and getattr(m, "match_stage", None) == "semifinal"
            ):
                tp_m = next(
                    (nm for nm in knockout_matches if nm.bracket_type == "third_place"),
                    None,
                )
                if tp_m:
                    loser_id = (
                        m.participant2_id if m.winner_id == m.participant1_id else m.participant1_id
                    )
                    if m.match_number % 2 == 1:
                        if tp_m.participant1_id != loser_id:
                            tp_m.participant1_id = loser_id
                            updated = True
                    else:
                        if tp_m.participant2_id != loser_id:
                            tp_m.participant2_id = loser_id
                            updated = True

    is_team_event = bool(category.max_players_per_team and category.max_players_per_team > 1)
    if is_team_event:
        from app.services.format_engine.group_stage.logic import GroupStageFormat

        for m in knockout_matches:
            if not (m.participant1_id and m.participant2_id):
                continue
            if not m.sub_matches:
                p1_obj = db.session.get(Participant, m.participant1_id)
                p2_obj = db.session.get(Participant, m.participant2_id)
                sub_rubbers_data = GroupStageFormat._build_team_rubbers(
                    category=category,
                    group_id=None,
                    round_num=m.round or 1,
                    match_number=m.match_number or 1,
                    p1=p1_obj,
                    p2=p2_obj,
                    match_type="knockout",
                )
                for s_data in sub_rubbers_data:
                    s_data["parent_match_id"] = m.id
                    db.session.add(Match(**s_data, tournament_id=category.tournament_id))
                updated = True
            else:
                for rb in m.sub_matches:
                    if rb.participant1_id != m.participant1_id:
                        rb.participant1_id = m.participant1_id
                        updated = True
                    if rb.participant2_id != m.participant2_id:
                        rb.participant2_id = m.participant2_id
                        updated = True

    if updated:
        db.session.commit()


def get_safe_return_url(fallback_url: str) -> str:
    """Return a safe relative return_to URL from form data, or fallback_url."""
    target = (request.form.get("return_to") or "").strip()
    if target.startswith("/") and not target.startswith("//"):
        return target
    return fallback_url


def parse_and_validate_category_schedule(
    tournament,
    start_date_raw,
    end_date_raw,
    start_time_raw,
    end_time_raw,
    num_courts_raw=None,
):
    """Validate and normalize category schedule fields within tournament timeframe.

    Returns (dict_or_none, error_message_or_none).
    """
    s_raw = (start_date_raw or "").strip()
    e_raw = (end_date_raw or "").strip()
    st_raw = (start_time_raw or "").strip()
    et_raw = (end_time_raw or "").strip()

    start_date = parse_date_safe(s_raw) if s_raw else None
    end_date = parse_date_safe(e_raw) if e_raw else None

    if s_raw and not start_date:
        return None, "Invalid Start Date format."
    if e_raw and not end_date:
        return None, "Invalid End Date format."
    if end_date and not start_date:
        return None, "Start Date is required when End Date is set."
    if start_date and not end_date:
        end_date = start_date
    if start_date and end_date and end_date < start_date:
        return None, "End Date cannot be before Start Date."

    if start_date and tournament.start_date and start_date < tournament.start_date:
        return None, (
            f"Category Start Date ({start_date}) cannot be before tournament start date "
            f"({tournament.start_date})."
        )
    if end_date and tournament.end_date and end_date > tournament.end_date:
        return None, (
            f"Category End Date ({end_date}) cannot exceed tournament end date "
            f"({tournament.end_date})."
        )

    start_time = st_raw or None
    end_time = et_raw or None
    if start_time and end_time and end_time <= start_time:
        return None, "End Time must be after Start Time."

    start_date_time = None
    if start_date:
        try:
            st_parts = [int(p) for p in (start_time or "09:00").split(":")]
            start_date_time = datetime.combine(start_date, time(st_parts[0], st_parts[1]))
        except Exception:
            start_date_time = datetime.combine(start_date, time(9, 0))

    max_t_courts = max(1, int(getattr(tournament, "num_courts", None) or 50))
    if num_courts_raw not in (None, ""):
        try:
            nc = int(num_courts_raw)
        except (TypeError, ValueError):
            return None, "Number of Courts must be a valid integer."
        num_courts = max(1, min(nc, max_t_courts))
    else:
        num_courts = max(1, int(getattr(tournament, "num_courts", None) or 1))

    return {
        "start_date": start_date,
        "end_date": end_date,
        "start_time": start_time,
        "end_time": end_time,
        "start_date_time": start_date_time,
        "num_courts": num_courts,
    }, None


def clear_pending_category_schedule(category_id: int) -> int:
    """Clear scheduled_date/scheduled_time/court_name on pending matches when category timings are cleared."""
    pending = Match.query.filter_by(category_id=category_id, status="pending").all()
    cleared = 0
    for m in pending:
        if m.scheduled_date is not None or m.scheduled_time is not None or m.court_name is not None:
            m.scheduled_date = None
            m.scheduled_time = None
            m.scheduled_end_time = None
            m.court_name = None
            cleared += 1
    return cleared
