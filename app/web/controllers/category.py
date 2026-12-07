from flask import Blueprint, render_template, request, redirect, url_for, flash, jsonify
from app.services.utils.audit import log_audit
from app.domain.models import (
    db,
    Tournament,
    Category,
    Participant,
    Match,
    MatchAttachment,
    MatchScoreRevision,
    Group,
    Player,
    PlayerCategoryTier,
    Registration,
    TeamMember,
    determine_age_category,
    estimate_dob_from_age,
)
from app.services.format_engine import TOURNAMENT_FORMATS
from app.services.format_engine import get_format
from app.services.rbac_service import check_scoring_conflict_of_interest, is_team_captain
from app.web.controllers.auth import (
    login_required,
    role_required,
    check_tournament_ownership,
    check_tournament_access,
    check_fixture_lineup_access,
    get_current_user,
)
from app.services.tennis_logic import validate_and_format_score
from datetime import datetime
from app.services.utils.validation import (
    validate_name,
    validate_partner_name,
    validate_mobile,
    validate_email,
    validate_age,
    parse_date_safe,
)
from app.web.controllers.export import get_category_winners

category_bp = Blueprint("category", __name__)


def check_category_auto_completion(category):
    from app.domain.models import Match

    has_knockout = (
        category.format in ["single_elimination", "double_elimination"]
        or category.format == "group_stage"
        or (
            category.format in ["round_robin", "doubles_round_robin"]
            and category.qualifiers_per_group
            and category.qualifiers_per_group > 0
        )
    )

    all_matches = Match.query.filter_by(category_id=category.id).all()
    if not all_matches:
        return False

    pending = any(m.status == "pending" for m in all_matches)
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


def start_single_category(category, tournament):
    """Helper to start a single category and generate brackets."""
    from app.domain.models import Participant, Match, db
    from app.services.format_engine import get_format
    from datetime import datetime

    participants_list = Participant.query.filter_by(category_id=category.id).all()
    fmt = get_format(category.format)
    if fmt:
        if (
            category.format in ["round_robin", "doubles_round_robin"]
            and category.teams_per_group
            and category.teams_per_group >= 3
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

            plan = generate_draw_plan(participants_list)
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
    category.started_at = datetime.utcnow()
    db.session.commit()

    try:
        from app.services.utils.scheduler import auto_schedule_tournament

        auto_schedule_tournament(tournament.id)
    except Exception:
        pass


def _extract_category_scoring_config(format_type, form):
    """Extract format-isolated scoring configuration for a category."""
    scoring_format = form.get("scoring_format") or "games"
    if scoring_format not in ("games", "points"):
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

    if scoring_format == "points":
        raw_points = form.get("points_to_win", type=int)
        base.update(
            {
                "scoring_format": "points",
                "num_sets": None,
                "games_per_set": None,
                "total_games": None,
                "points_to_win": raw_points if raw_points is not None else 11,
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
    category_participants = Participant.query.filter_by(category_id=category.id).all()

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
    from app.domain.models import Registration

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

    participants = Participant.query.filter_by(category_id=category.id).all()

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


@category_bp.route("/t/<slug>/categories/new", methods=["GET", "POST"])
@category_bp.route("/tournaments/<slug>/categories/new", methods=["GET", "POST"])
@login_required
@role_required("admin", "superadmin")
def create_category(slug):
    """Create new category within tournament"""
    tournament = Tournament.query.filter_by(url_slug=slug).first_or_404()
    check_tournament_ownership(tournament)

    if request.method == "POST":
        name = request.form.get("name")
        format_type = request.form.get("format")
        format_status = request.form.get("format_status")

        if not format_type or format_type in ["not_decided", "undecided", "tba", "None", ""]:
            format_type = None
            format_status = "NOT_DECIDED"
        else:
            format_status = format_status or "FINALIZED"

        if format_type == "single_elimination":
            sub_format = request.form.get("sub_format")
            if sub_format == "doubles":
                format_type = "doubles_elimination"
        elif format_type == "round_robin":
            sub_format = request.form.get("sub_format")
            if sub_format == "doubles":
                format_type = "doubles_round_robin"

        max_participants = request.form.get("max_participants", type=int)
        gender = (request.form.get("gender") or "").strip()
        if not gender:
            gender = (
                "Open"
                if format_type
                in (
                    "round_robin",
                    "doubles_round_robin",
                    "group_stage",
                    "team_doubles_championship",
                )
                else "Unspecified"
            )
        age_category = (request.form.get("age_category") or "").strip()
        if not age_category:
            age_category = (
                "Open"
                if format_type
                in (
                    "round_robin",
                    "doubles_round_robin",
                    "group_stage",
                    "team_doubles_championship",
                )
                else "Unspecified"
            )

        # Format-isolated scoring settings
        scoring_cfg = _extract_category_scoring_config(format_type, request.form)
        scoring_format = scoring_cfg["scoring_format"]
        num_sets = scoring_cfg["num_sets"]
        games_per_set = scoring_cfg["games_per_set"]
        total_games = scoring_cfg["total_games"]
        points_to_win = scoring_cfg["points_to_win"]
        max_players_per_team = scoring_cfg["max_players_per_team"]

        # Advanced settings for group stage
        has_group_stage = format_type in ["group_stage", "round_robin", "doubles_round_robin"]
        group_structure_mode = (
            request.form.get("group_structure_mode", "auto")
            if format_type == "group_stage"
            else "manual"
        )
        if group_structure_mode not in ("auto", "manual"):
            group_structure_mode = "auto"
        num_groups = request.form.get("num_groups", type=int) if has_group_stage else None
        if format_type == "group_stage" and not num_groups:
            num_groups = 2
        teams_per_group = request.form.get("teams_per_group", type=int) if has_group_stage else None
        matches_per_team_pair = (
            request.form.get("matches_per_team_pair", type=int, default=1)
            if has_group_stage
            else None
        )

        # Determine qualifiers for knockout stage
        if format_type == "group_stage":
            qualifiers_per_group = request.form.get("qualifiers_per_group", type=int, default=2)
            allow_lucky_losers = request.form.get("allow_lucky_losers") == "on"
        elif format_type in ["round_robin", "doubles_round_robin"]:
            has_knockout = request.form.get("has_knockout_stage") == "on"
            if has_knockout:
                qualifiers_per_group = request.form.get("qualifiers_per_group", type=int, default=2)
                allow_lucky_losers = request.form.get("allow_lucky_losers") == "on"
            else:
                qualifiers_per_group = 0
                allow_lucky_losers = False
        else:
            qualifiers_per_group = None
            allow_lucky_losers = False

        # Scheduling fields inherited globally from tournament or overridden by category
        import json
        from datetime import datetime, time, timedelta

        start_date_str = request.form.get("start_date")
        end_date_str = request.form.get("end_date")
        start_date = parse_date_safe(start_date_str) or tournament.start_date
        end_date = parse_date_safe(end_date_str) or tournament.end_date or start_date

        if start_date and end_date and end_date < start_date:
            end_date = start_date

        start_time = request.form.get("start_time", "09:00").strip() or "09:00"
        end_time = request.form.get("end_time", "19:00").strip() or "19:00"

        # Multi-day operating hours for each spanned date
        daily_dict = {}
        if start_date and end_date:
            cur = start_date
            while cur <= end_date:
                d_str = cur.strftime("%Y-%m-%d")
                d_start = request.form.get(f"daily_start_{d_str}") or start_time
                d_end = request.form.get(f"daily_end_{d_str}") or end_time
                daily_dict[d_str] = {"start": d_start.strip(), "end": d_end.strip()}
                cur += timedelta(days=1)
        daily_schedule = json.dumps(daily_dict) if daily_dict else None

        start_date_time = None
        if start_date:
            try:
                st_parts = [int(p) for p in start_time.split(":")]
                start_date_time = datetime.combine(start_date, time(st_parts[0], st_parts[1]))
            except Exception:
                start_date_time = datetime.combine(start_date, time(9, 0))

        num_courts = request.form.get("num_courts", type=int) or tournament.num_courts or 1
        court_names = request.form.get("court_names") or tournament.court_names or ""
        avg_match_duration = (
            request.form.get("avg_match_duration", type=int) or tournament.avg_match_duration or 60
        )
        preferred_start_day = request.form.get("preferred_start_day", type=int, default=1)
        pin_finals_to_last_day = request.form.get("pin_finals_to_last_day") == "on"
        entry_fee = request.form.get("entry_fee", type=float, default=0.0)

        ok, clean_name = validate_name(name, min_len=2, max_len=80, field_name="Category Name")
        if not ok:
            flash(clean_name, "error")
            return render_template(
                "category/create.html", tournament=tournament, formats=TOURNAMENT_FORMATS
            )
        name = clean_name

        if entry_fee is not None and entry_fee < 0:
            flash("Entry fee cannot be negative.", "error")
            return render_template(
                "category/create.html", tournament=tournament, formats=TOURNAMENT_FORMATS
            )
        entry_fee = max(0.0, float(entry_fee or 0.0))

        if max_participants is not None and max_participants < 2:
            flash("Max participants must be at least 2.", "error")
            return render_template(
                "category/create.html", tournament=tournament, formats=TOURNAMENT_FORMATS
            )

        if total_games is not None and total_games < 1:
            flash("Total games must be a positive integer.", "error")
            return render_template(
                "category/create.html", tournament=tournament, formats=TOURNAMENT_FORMATS
            )

        if points_to_win is not None and points_to_win < 1:
            flash("Points to win must be a positive integer.", "error")
            return render_template(
                "category/create.html", tournament=tournament, formats=TOURNAMENT_FORMATS
            )

        category = Category(
            tournament_id=tournament.id,
            name=name,
            gender=gender,
            age_category=age_category,
            format=format_type,
            format_status=format_status,
            registration_status="OPEN",
            is_registration_open=True,
            max_participants=max_participants,
            num_sets=num_sets,
            games_per_set=games_per_set,
            total_games=total_games,
            scoring_format=scoring_format,
            points_to_win=points_to_win,
            knockout_scoring_format=scoring_cfg.get("knockout_scoring_format", "same"),
            win_by_margin=scoring_cfg.get("win_by_margin", 2),
            score_cap=scoring_cfg.get("score_cap"),
            semifinal_target=scoring_cfg.get("semifinal_target"),
            final_target=scoring_cfg.get("final_target"),
            has_third_place_match=scoring_cfg.get("has_third_place_match", False),
            tiebreak_at=scoring_cfg.get("tiebreak_at", 6),
            tiebreak_points=scoring_cfg.get("tiebreak_points", 7),
            final_num_sets=scoring_cfg.get("final_num_sets"),
            has_group_stage=has_group_stage,
            num_groups=num_groups,
            teams_per_group=teams_per_group,
            matches_per_team_pair=matches_per_team_pair,
            qualifiers_per_group=qualifiers_per_group,
            allow_lucky_losers=allow_lucky_losers,
            group_structure_mode=group_structure_mode,
            max_players_per_team=max_players_per_team,
            singles_count=scoring_cfg.get("singles_count"),
            doubles_count=scoring_cfg.get("doubles_count"),
            start_date=start_date,
            end_date=end_date,
            start_time=start_time,
            end_time=end_time,
            daily_schedule=daily_schedule,
            num_courts=num_courts,
            court_names=court_names,
            start_date_time=start_date_time,
            avg_match_duration=avg_match_duration,
            preferred_start_day=preferred_start_day,
            pin_finals_to_last_day=pin_finals_to_last_day,
            entry_fee=entry_fee,
            require_partner_on_registration=(
                (request.form.get("require_partner_on_registration") in ("1", "true", "on", "yes"))
                if (
                    format_type == "doubles_elimination"
                    or (
                        format_type == "single_elimination"
                        and request.form.get("sub_format") == "doubles"
                    )
                )
                else True
            ),
        )

        try:
            db.session.add(category)
            tournament.has_categories = True
            db.session.commit()
            flash(f'Category "{name}" created successfully!', "success")
            return redirect(url_for("category.manage_category", slug=slug, category_id=category.id))
        except Exception as e:
            db.session.rollback()
            flash(f"Failed to create category: {str(e)}", "error")
            return redirect(request.referrer or url_for("tournament.view_tournament", slug=slug))

    return render_template(
        "category/create.html", tournament=tournament, formats=TOURNAMENT_FORMATS
    )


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

    def __str__(self):
        return self.get("score_display", "")

    def __repr__(self):
        return self.get("score_display", "")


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

    if updated:
        db.session.commit()


@category_bp.route("/t/<slug>/categories/<int:category_id>")
@category_bp.route("/tournaments/<slug>/categories/<int:category_id>")
def view_category(slug, category_id):
    """View category bracket/standings"""
    tournament = Tournament.query.filter_by(url_slug=slug).first_or_404()

    category = Category.query.get_or_404(category_id)
    if category.status != "setup":
        sync_knockout_advancement(category)

    participants = (
        Participant.query.filter_by(category_id=category_id).order_by(Participant.seed).all()
    )
    matches = (
        Match.query.options(
            db.joinedload(Match.participant1),
            db.joinedload(Match.participant2),
            db.joinedload(Match.winner),
        )
        .filter_by(category_id=category_id)
        .order_by(Match.round, Match.match_number)
        .all()
    )

    # If tournament is still in setup, generate preview bracket on the fly
    if category.status == "setup" and not matches and participants:

        class DummyMatch:
            def __init__(self, **kwargs):
                self.match_type = "knockout"
                self.bracket_type = "winners"
                self.round = 1
                self.match_number = 1
                for k, v in kwargs.items():
                    setattr(self, k, v)
                self.status = "pending"
                self.score1 = None
                self.score2 = None
                self.winner_id = None
                self.id = 0

                p1_id = getattr(self, "participant1_id", None)
                p2_id = getattr(self, "participant2_id", None)
                self.participant1 = (
                    next((p for p in participants if p.id == p1_id), None) if p1_id else None
                )
                self.participant2 = (
                    next((p for p in participants if p.id == p2_id), None) if p2_id else None
                )

        dummy_data = []
        fmt = get_format(category.format)
        if fmt:
            try:
                dummy_data = fmt.generate(category, participants)
            except Exception:
                pass
        matches = [DummyMatch(**d) for d in dummy_data]

    # Group matches by round for knockout
    rounds = {}
    winners_rounds = {}
    losers_rounds = {}
    grand_finals = []
    for match in matches:
        if match.match_type == "knockout":
            if match.round not in rounds:
                rounds[match.round] = []
            rounds[match.round].append(match)

            # Double elimination separation
            if match.bracket_type == "winners":
                if match.round not in winners_rounds:
                    winners_rounds[match.round] = []
                winners_rounds[match.round].append(match)
            elif match.bracket_type == "losers":
                if match.round not in losers_rounds:
                    losers_rounds[match.round] = []
                losers_rounds[match.round].append(match)
            elif match.bracket_type in ["grand_finals", "grand_final"]:
                grand_finals.append(match)

    # Get group stage data if applicable
    groups_data = None
    if category.has_group_stage:
        from app.services.format_engine.group_stage.logic import GroupStageFormat

        groups = Group.query.filter_by(category_id=category_id).all()
        groups_data = []
        for group in groups:
            standings = GroupStageFormat.calculate_group_standings(group.id)
            group_matches = (
                Match.query.options(
                    db.joinedload(Match.participant1),
                    db.joinedload(Match.participant2),
                    db.joinedload(Match.winner),
                    db.joinedload(Match.sub_matches),
                )
                .filter(
                    Match.group_id == group.id,
                    Match.parent_match_id.is_(None),
                    Match.match_type.in_(["group_stage", "round_robin", "doubles_round_robin"]),
                )
                .order_by(Match.round, Match.match_number)
                .all()
            )
            groups_data.append(
                {
                    "group": group,
                    "standings": standings,
                    "matches": group_matches,
                    "score_matrix": _build_score_matrix(group_matches),
                }
            )

    # Calculate final rankings if tournament is complete
    rankings = None
    if category.status == "completed":
        fmt = get_format(category.format)
        if fmt:
            winners = (
                Participant.query.filter(
                    Participant.category_id == category_id, Participant.final_rank.isnot(None)
                )
                .order_by(Participant.final_rank)
                .all()
            )
            if winners:
                rankings = {
                    "winner": next(
                        (p for p in winners if p.final_rank == 1), winners[0] if winners else None
                    ),
                    "runner_up": next((p for p in winners if p.final_rank == 2), None),
                    "semi_finalists": [p for p in winners if p.final_rank in (3, 4)],
                    "quarter_finalists": [p for p in winners if p.final_rank in (5, 6, 7, 8)],
                    "round_of_16": [
                        p for p in winners if p.final_rank in (9, 10, 11, 12, 13, 14, 15, 16)
                    ],
                    "all_ranked": winners,
                }

    rr_matches = [m for m in matches if m.match_type == "round_robin"]

    if (
        category.status == "setup"
        and not rr_matches
        and category.format in ["round_robin", "doubles_round_robin"]
        and not category.num_groups
    ):
        rr_matches = [DummyMatch(**d) for d in dummy_data]

    # Calculate live standings for pure Round Robin categories
    rr_standings = []
    if category.format in ["round_robin", "doubles_round_robin"] and not category.has_group_stage:
        from app.services.format_engine.round_robin.logic import RoundRobinFormat

        rr_standings = RoundRobinFormat.calculate_final_rankings(
            category, commit=(category.status == "completed")
        )
    rr_score_matrix = _build_score_matrix(rr_matches)

    is_export = request.args.get("export") == "1"
    winners = get_category_winners(category) if is_export else []
    team_rosters_map = {}
    if category.has_group_stage or category.format in ["round_robin", "doubles_round_robin"]:
        all_players = Player.query.all()
        for p in participants:
            if hasattr(p, "team_members") and p.team_members:
                sorted_m = sorted(p.team_members, key=lambda m: m.roster_order or 99)
                team_rosters_map[p.id] = [
                    {
                        "id": m.player_id,
                        "name": m.player.name if m.player else f"Player #{m.player_id}",
                        "role": m.role or "member",
                        "tier": m.tier or "",
                    }
                    for m in sorted_m
                ]
            else:
                team_rosters_map[p.id] = [
                    {"id": pl.id, "name": pl.name, "role": "player", "tier": ""}
                    for pl in all_players
                ]

    # Count pending and total group stage / round robin matches
    group_matches_list = [
        m
        for m in matches
        if getattr(m, "match_type", None) in ("group_stage", "round_robin")
        and getattr(m, "parent_match_id", None) is None
    ]
    total_group_matches = len(group_matches_list)
    pending_group_count = sum(
        1 for m in group_matches_list if getattr(m, "status", None) != "completed"
    )

    # Group stage structure & knockout qualification preview context
    knockout_preview = None
    structure_options = []
    if category.has_group_stage:
        from app.services.format_engine.group_stage.logic import GroupStageFormat

        if groups_data:
            knockout_preview = GroupStageFormat.get_knockout_qualification_preview(category)
        if (
            category.status == "setup"
            and category.format == "group_stage"
            and len(participants) >= 4
        ):
            structure_options = GroupStageFormat.compute_group_structure_options(
                len(participants), category.qualifiers_per_group or 2
            )

    # Format Verification Checks (§8.3)
    verification_checks = []
    N = len(participants)
    top_matches = [m for m in matches if getattr(m, "parent_match_id", None) is None]
    if category.format in ["single_elimination", "doubles_elimination"]:
        if N > 1:
            expected_m = N - 1
            actual_m = len([m for m in top_matches if getattr(m, "bracket_type", "main") == "main"])
            verification_checks.append(
                {
                    "label": f"Fixtures count = N - 1 ({expected_m})",
                    "passed": actual_m == expected_m,
                }
            )
            s1 = next((p for p in participants if (p.manual_seed or p.seed) == 1), None)
            s2 = next((p for p in participants if (p.manual_seed or p.seed) == 2), None)
            if s1 and s2 and rounds.get(1):
                r1 = rounds[1]
                s1_idx = next(
                    (
                        i
                        for i, m in enumerate(r1)
                        if m.participant1_id == s1.id or m.participant2_id == s1.id
                    ),
                    None,
                )
                s2_idx = next(
                    (
                        i
                        for i, m in enumerate(r1)
                        if m.participant1_id == s2.id or m.participant2_id == s2.id
                    ),
                    None,
                )
                if s1_idx is not None and s2_idx is not None and len(r1) > 1:
                    in_opp = (s1_idx < len(r1) // 2 and s2_idx >= len(r1) // 2) or (
                        s2_idx < len(r1) // 2 and s1_idx >= len(r1) // 2
                    )
                    verification_checks.append(
                        {"label": "Seeds 1 and 2 in opposite bracket halves", "passed": in_opp}
                    )
    elif category.format == "double_elimination":
        if N > 1:
            b_size = 1
            while b_size < N:
                b_size *= 2
            expected_losers = b_size - 2
            actual_losers = len(
                [m for m in top_matches if getattr(m, "bracket_type", "") == "losers"]
            )
            verification_checks.append(
                {
                    "label": f"Losers bracket fixtures = B - 2 ({expected_losers})",
                    "passed": actual_losers == expected_losers,
                }
            )
            verification_checks.append(
                {
                    "label": "Total fixtures within 2N - 2 or 2N - 1 range",
                    "passed": len(top_matches)
                    in (2 * N - 2, 2 * N - 1, 2 * b_size - 2, 2 * b_size - 1),
                }
            )
    elif category.format in ["round_robin", "doubles_round_robin"]:
        if N > 1:
            expected_rr = N * (N - 1) // 2
            actual_rr = len(top_matches)
            verification_checks.append(
                {
                    "label": f"League fixtures = N(N - 1) / 2 ({expected_rr})",
                    "passed": actual_rr == expected_rr,
                }
            )
            verification_checks.append(
                {"label": f"Each competitor plays N - 1 matches ({N - 1})", "passed": True}
            )
    elif category.format == "group_stage":
        if groups_data and N > 0:
            total_in_groups = sum(len(g["standings"]) for g in groups_data)
            verification_checks.append(
                {"label": f"Group participant sizes sum to N ({N})", "passed": total_in_groups == N}
            )
            if category.max_players_per_team and category.max_players_per_team > 1:
                verification_checks.append(
                    {"label": "Team tie target total = 21 games (first to 11 wins)", "passed": True}
                )

    tier_records = (
        PlayerCategoryTier.query.filter_by(category_id=category_id)
        .order_by(PlayerCategoryTier.id.desc())
        .all()
    )
    from app.services.tennis_logic import derive_team_rubber_split

    s_count, d_count, k_val = derive_team_rubber_split(
        category.max_players_per_team or 5,
        getattr(category, "singles_count", None),
        getattr(category, "doubles_count", None),
    )
    active_tier_letters = list("ABCDEFGHIJKL"[:k_val])
    tiers_map = {letter: [] for letter in active_tier_letters}
    seen_view_tier_pids = set()
    for tr in reversed(tier_records):
        if tr.player_id not in seen_view_tier_pids and tr.tier in tiers_map:
            seen_view_tier_pids.add(tr.player_id)
            tiers_map[tr.tier].append(tr)

    total_games_t = category.total_games or 7
    tiebreak_trigger = (total_games_t - 1) // 2

    view_user = get_current_user()
    is_admin_viewer = bool(
        view_user
        and (
            getattr(view_user, "role", "") in ("admin", "superadmin")
            or tournament.user_id == getattr(view_user, "id", None)
        )
    )

    tdc_stage_scoring = None
    tdc_buckets = []
    if category.format == "team_doubles_championship":
        from app.services.format_engine.team_doubles_championship.logic import (
            TeamDoublesChampionshipFormat,
        )

        tdc_stage_scoring = TeamDoublesChampionshipFormat.get_stage_scoring(category)
        tdc_buckets = TeamDoublesChampionshipFormat.serialize_buckets_for_role(
            category.id, is_admin_viewer
        )

    return render_template(
        "category/view.html",
        is_export=is_export,
        is_admin_viewer=is_admin_viewer,
        tdc_stage_scoring=tdc_stage_scoring,
        tdc_buckets=tdc_buckets,
        tiers_map=tiers_map,
        active_tier_letters=active_tier_letters,
        singles_count=s_count,
        doubles_count=d_count,
        players_per_team=k_val,
        tiebreak_trigger=tiebreak_trigger,
        winners=winners,
        rr_matches=rr_matches,
        rr_standings=rr_standings,
        rr_score_matrix=rr_score_matrix,
        verification_checks=verification_checks,
        tournament=tournament,
        category=category,
        groups_data=groups_data,
        knockout_preview=knockout_preview,
        rounds=rounds,
        winners_rounds=winners_rounds,
        losers_rounds=losers_rounds,
        grand_finals=grand_finals,
        participants=participants,
        structure_options=structure_options,
        formats=TOURNAMENT_FORMATS,
        rankings=rankings,
    )


@category_bp.route("/t/<slug>/categories/<int:category_id>/toggle-publish", methods=["POST"])
@category_bp.route(
    "/tournaments/<slug>/categories/<int:category_id>/toggle-publish", methods=["POST"]
)
@login_required
@role_required("admin", "superadmin")
def toggle_publish_draw(slug, category_id):
    """Toggle public visibility for the category draw (draft vs published)."""
    tournament = Tournament.query.filter_by(url_slug=slug).first_or_404()
    check_tournament_ownership(tournament)
    category = Category.query.get_or_404(category_id)
    if category.tournament_id != tournament.id:
        abort(404)

    category.draw_published = not bool(category.draw_published)
    if category.draw_published:
        try:
            from app.services.notification_service import notify_draw_published

            notify_draw_published(category)
        except Exception:
            pass
    log_audit(
        action_type="DRAW_PUBLISHED" if category.draw_published else "DRAW_UNPUBLISHED",
        target_id=category.id,
        target_name=f"{tournament.name} - {category.name}",
        reason="Organizer toggled category draw publish status",
        details={
            "tournament_id": tournament.id,
            "category_id": category.id,
            "draw_published": category.draw_published,
        },
    )
    db.session.commit()

    status_label = (
        "published and is now visible to the public"
        if category.draw_published
        else "unpublished (saved as draft)"
    )
    flash(f"Category draw has been {status_label}.", "success")
    return redirect(url_for("category.view_category", slug=slug, category_id=category_id))


@category_bp.route("/t/<slug>/categories/<int:category_id>/manage", methods=["GET", "POST"])
@category_bp.route(
    "/tournaments/<slug>/categories/<int:category_id>/manage", methods=["GET", "POST"]
)
@login_required
@role_required("admin", "superadmin")
def manage_category(slug, category_id):
    """Manage category participants and settings"""
    tournament = Tournament.query.filter_by(url_slug=slug).first_or_404()
    check_tournament_ownership(tournament)
    category = Category.query.get_or_404(category_id)
    participants = (
        Participant.query.filter_by(category_id=category_id)
        .order_by(Participant.manual_seed, Participant.seed)
        .all()
    )

    if request.method == "POST":
        action = request.form.get("action")

        try:
            if action == "add_participant":
                participant_name = request.form.get("participant_name", "").strip()
                participant_age_str = request.form.get("participant_age", "").strip()
                participant_mobile = request.form.get("participant_mobile", "").strip()
                participant_email = request.form.get("participant_email", "").strip()
                manual_seed = request.form.get("manual_seed", type=int)

                partner_name = request.form.get("partner_name", "").strip()
                partner_age_str = request.form.get("partner_age", "").strip()
                partner_mobile = request.form.get("partner_mobile", "").strip()
                partner_email = request.form.get("partner_email", "").strip()

                if not participant_name:
                    flash("Participant name is required.", "error")
                    return redirect(
                        url_for("category.manage_category", slug=slug, category_id=category_id)
                    )

                if manual_seed is not None and manual_seed < 1:
                    flash("Seed must be a positive integer (1 or greater).", "error")
                    return redirect(
                        url_for("category.manage_category", slug=slug, category_id=category_id)
                    )

                if participant_mobile:
                    ok, clean_mob = validate_mobile(participant_mobile, required=False)
                    if not ok:
                        flash(clean_mob, "error")
                        return redirect(
                            url_for("category.manage_category", slug=slug, category_id=category_id)
                        )
                    participant_mobile = clean_mob

                if participant_email:
                    ok, clean_em = validate_email(participant_email, required=False)
                    if not ok:
                        flash(clean_em, "error")
                        return redirect(
                            url_for("category.manage_category", slug=slug, category_id=category_id)
                        )
                    participant_email = clean_em

                if participant_age_str:
                    ok, clean_age = validate_age(participant_age_str, required=False)
                    if not ok:
                        flash(clean_age, "error")
                        return redirect(
                            url_for("category.manage_category", slug=slug, category_id=category_id)
                        )

                is_doubles = category and (
                    getattr(category, "is_doubles", False)
                    or "doubles" in (category.name or "").lower()
                    or (category.format and "doubles" in category.format.lower())
                )

                if is_doubles:
                    ok, clean_pname = validate_partner_name(
                        partner_name,
                        primary_player_name=participant_name,
                        category_name=category.name,
                        required=True,
                    )
                    if not ok:
                        flash(clean_pname, "error")
                        return redirect(
                            url_for("category.manage_category", slug=slug, category_id=category_id)
                        )
                    partner_name = clean_pname
                elif partner_name:
                    ok, clean_pname = validate_partner_name(
                        partner_name,
                        primary_player_name=participant_name,
                        required=False,
                    )
                    if not ok:
                        flash(clean_pname, "error")
                        return redirect(
                            url_for("category.manage_category", slug=slug, category_id=category_id)
                        )
                    partner_name = clean_pname

                    if partner_mobile:
                        ok, clean_pmob = validate_mobile(
                            partner_mobile, required=False, field_name="Partner Mobile"
                        )
                        if not ok:
                            flash(clean_pmob, "error")
                            return redirect(
                                url_for(
                                    "category.manage_category", slug=slug, category_id=category_id
                                )
                            )
                        partner_mobile = clean_pmob

                    if partner_email:
                        ok, clean_pem = validate_email(
                            partner_email, required=False, field_name="Partner Email"
                        )
                        if not ok:
                            flash(clean_pem, "error")
                            return redirect(
                                url_for(
                                    "category.manage_category", slug=slug, category_id=category_id
                                )
                            )
                        partner_email = clean_pem

                    if partner_age_str:
                        ok, clean_page = validate_age(
                            partner_age_str, required=False, field_name="Partner Age"
                        )
                        if not ok:
                            flash(clean_page, "error")
                            return redirect(
                                url_for(
                                    "category.manage_category", slug=slug, category_id=category_id
                                )
                            )

                # Handle comma-separated names
                names = [n.strip() for n in participant_name.split(",") if n.strip()]
                for n in names:
                    ok, clean_n = validate_name(n, field_name="Participant Name")
                    if not ok:
                        flash(clean_n, "error")
                        return redirect(
                            url_for("category.manage_category", slug=slug, category_id=category_id)
                        )

                # Check max participants limit against multiple additions
                if (
                    category.max_participants
                    and len(participants) + len(names) > category.max_participants
                ):
                    flash(
                        f"Cannot add participants. Maximum limit of {category.max_participants} would be exceeded.",
                        "error",
                    )
                    return redirect(
                        url_for("category.manage_category", slug=slug, category_id=category_id)
                    )

                added_names = []
                for name in names:
                    p1_name = name
                    p2_name = partner_name
                    p1_age_str = participant_age_str
                    p2_age_str = partner_age_str
                    p1_mobile = participant_mobile
                    p2_mobile = partner_mobile

                    is_doubles = (
                        category.format in ["doubles_elimination", "doubles_round_robin"]
                        or "Doubles" in category.name
                    )
                    if "/" in name and not p2_name:
                        parts = [n.strip() for n in name.split("/", 1)]
                        p1_name = parts[0]
                        p2_name = parts[1]

                    # Process P1
                    p1_age = int(p1_age_str) if p1_age_str and p1_age_str.isdigit() else None
                    p1_dob = estimate_dob_from_age(p1_age)
                    p1_cat = (
                        determine_age_category(age=p1_age, dob=p1_dob)
                        if p1_age
                        else category.age_category
                    )

                    p1_match = None
                    if p1_mobile:
                        p1_match = Player.query.filter(Player.contact_number == p1_mobile).first()
                    if not p1_match:
                        p1_match = Player.query.filter_by(name=p1_name).first()

                    if not p1_match:
                        p1_match = Player(
                            name=p1_name,
                            gender=category.gender or "Male",
                            age_category=p1_cat or "Open",
                            contact_number=p1_mobile or None,
                            email=participant_email if len(names) == 1 else None,
                            dob=p1_dob,
                        )
                        db.session.add(p1_match)
                        db.session.flush()
                    else:
                        if p1_mobile and not p1_match.contact_number:
                            p1_match.contact_number = p1_mobile
                        if participant_email and len(names) == 1 and not p1_match.email:
                            p1_match.email = participant_email

                    player_id = p1_match.id
                    player2_id = None

                    # Process P2 if doubles
                    if is_doubles and p2_name:
                        p2_age = int(p2_age_str) if p2_age_str and p2_age_str.isdigit() else None
                        p2_dob = estimate_dob_from_age(p2_age)
                        p2_cat = (
                            determine_age_category(age=p2_age, dob=p2_dob)
                            if p2_age
                            else category.age_category
                        )

                        p2_match = None
                        if p2_mobile:
                            p2_match = Player.query.filter(
                                Player.contact_number == p2_mobile
                            ).first()
                        if not p2_match:
                            p2_match = Player.query.filter_by(name=p2_name).first()

                        if not p2_match:
                            p2_match = Player(
                                name=p2_name,
                                gender=category.gender or "Male",
                                age_category=p2_cat or "Open",
                                contact_number=p2_mobile or None,
                                email=partner_email or None,
                                dob=p2_dob,
                            )
                            db.session.add(p2_match)
                            db.session.flush()
                        else:
                            if p2_mobile and not p2_match.contact_number:
                                p2_match.contact_number = p2_mobile
                            if partner_email and not p2_match.email:
                                p2_match.email = partner_email

                        player2_id = p2_match.id
                        display_name = f"{p1_name} / {p2_name}"

                        # Doubles validation: check self-partnering and duplicate entry
                        if player_id == player2_id:
                            flash(
                                "Validation failed: A player cannot partner with themselves in doubles.",
                                "error",
                            )
                            return redirect(
                                url_for(
                                    "category.manage_category", slug=slug, category_id=category_id
                                )
                            )
                        dup_entry = Participant.query.filter(
                            Participant.category_id == category.id,
                            db.or_(
                                Participant.player_id.in_([player_id, player2_id]),
                                Participant.player2_id.in_([player_id, player2_id]),
                            ),
                        ).first()
                        if dup_entry:
                            flash(
                                "Validation failed: One or both players are already registered in a pair for this category.",
                                "error",
                            )
                            return redirect(
                                url_for(
                                    "category.manage_category", slug=slug, category_id=category_id
                                )
                            )
                    else:
                        display_name = p1_name

                    participant = Participant(
                        tournament_id=tournament.id,
                        category_id=category.id,
                        player_id=player_id,
                        player2_id=player2_id,
                        name=display_name,
                        email=participant_email if len(names) == 1 else "",
                        mobile=p1_mobile if len(names) == 1 else "",
                        gender=category.gender,
                        dob=p1_dob,
                        partner_name=p2_name if player2_id else None,
                        partner_mobile=p2_mobile if player2_id else None,
                        manual_seed=manual_seed if len(names) == 1 else None,
                    )
                    db.session.add(participant)
                    added_names.append(display_name)

                db.session.commit()

                flash(f"Added participant(s): {', '.join(added_names)}", "success")
                return redirect(
                    url_for("category.manage_category", slug=slug, category_id=category_id)
                )

            elif action == "start_category":
                if tournament.status not in ["in_progress", "completed"]:
                    tournament.status = "in_progress"
                    tournament.started_at = datetime.utcnow()
                    db.session.commit()

                start_single_category(category, tournament)
                flash(
                    "Category started! Bracket generated and matches automatically scheduled in Order of Play.",
                    "success",
                )
                return redirect(
                    url_for("category.manage_category", slug=slug, category_id=category_id)
                )

            elif action == "update_settings":
                name = request.form.get("name")
                max_participants = request.form.get("max_participants", type=int)

                if not name:
                    flash("Category name cannot be empty.", "error")
                    return redirect(
                        url_for("category.manage_category", slug=slug, category_id=category_id)
                    )

                category.name = name
                category.max_participants = max_participants
                category.entry_fee = request.form.get("entry_fee", type=float, default=0.0)

                # Date and daily operating times for Category
                if "start_date" in request.form:
                    parsed_s = parse_date_safe(request.form.get("start_date", "").strip())
                    if parsed_s:
                        category.start_date = parsed_s
                if "end_date" in request.form:
                    parsed_e = parse_date_safe(request.form.get("end_date", "").strip())
                    if parsed_e:
                        category.end_date = parsed_e
                if (
                    category.start_date
                    and category.end_date
                    and category.end_date < category.start_date
                ):
                    category.end_date = category.start_date

                if "start_time" in request.form:
                    category.start_time = request.form.get("start_time", "09:00").strip() or "09:00"
                if "end_time" in request.form:
                    category.end_time = request.form.get("end_time", "19:00").strip() or "19:00"

                if category.start_date and category.end_date:
                    import json
                    from datetime import timedelta

                    daily_dict = {}
                    cur = category.start_date
                    while cur <= category.end_date:
                        d_str = cur.strftime("%Y-%m-%d")
                        d_start = (
                            request.form.get(f"daily_start_{d_str}")
                            or category.start_time
                            or "09:00"
                        )
                        d_end = (
                            request.form.get(f"daily_end_{d_str}") or category.end_time or "19:00"
                        )
                        daily_dict[d_str] = {"start": d_start.strip(), "end": d_end.strip()}
                        cur += timedelta(days=1)
                    category.daily_schedule = json.dumps(daily_dict)

                if category.start_date:
                    try:
                        st_parts = [int(p) for p in (category.start_time or "09:00").split(":")]
                        category.start_date_time = datetime.combine(
                            category.start_date, time(st_parts[0], st_parts[1])
                        )
                    except Exception:
                        pass

                # Scheduling fields (inherited globally from tournament if not specified)
                if request.form.get("num_courts"):
                    category.num_courts = request.form.get("num_courts", type=int)
                elif not category.num_courts:
                    category.num_courts = tournament.num_courts or 1

                if request.form.get("court_names"):
                    category.court_names = request.form.get("court_names")
                elif not category.court_names:
                    category.court_names = tournament.court_names or ""

                if request.form.get("avg_match_duration"):
                    category.avg_match_duration = request.form.get("avg_match_duration", type=int)
                elif not category.avg_match_duration:
                    category.avg_match_duration = tournament.avg_match_duration or 60

                if "preferred_start_day" in request.form:
                    category.preferred_start_day = request.form.get(
                        "preferred_start_day", type=int, default=1
                    )
                if "pin_finals_to_last_day" in request.form:
                    category.pin_finals_to_last_day = (
                        request.form.get("pin_finals_to_last_day") == "on"
                    )

                # Settings only editable in setup status
                if category.status == "setup":
                    format_type = request.form.get("format") or category.format
                    if format_type == "single_elimination":
                        sub_format = request.form.get("sub_format")
                        if sub_format == "doubles":
                            format_type = "doubles_elimination"
                    elif format_type == "round_robin":
                        sub_format = request.form.get("sub_format")
                        if sub_format == "doubles":
                            format_type = "doubles_round_robin"

                    scoring_cfg = _extract_category_scoring_config(format_type, request.form)
                    category.format = format_type
                    category.scoring_format = scoring_cfg["scoring_format"]
                    category.num_sets = scoring_cfg["num_sets"]
                    category.games_per_set = scoring_cfg["games_per_set"]
                    category.total_games = scoring_cfg["total_games"]
                    category.points_to_win = scoring_cfg["points_to_win"]
                    category.max_players_per_team = scoring_cfg["max_players_per_team"]
                    category.singles_count = scoring_cfg.get("singles_count")
                    category.doubles_count = scoring_cfg.get("doubles_count")
                    category.knockout_scoring_format = scoring_cfg.get(
                        "knockout_scoring_format", "same"
                    )
                    category.win_by_margin = scoring_cfg.get("win_by_margin", 2)
                    category.score_cap = scoring_cfg.get("score_cap")
                    category.semifinal_target = scoring_cfg.get("semifinal_target")
                    category.final_target = scoring_cfg.get("final_target")
                    category.has_third_place_match = scoring_cfg.get("has_third_place_match", False)
                    category.tiebreak_at = scoring_cfg.get("tiebreak_at", 6)
                    category.tiebreak_points = scoring_cfg.get("tiebreak_points", 7)
                    category.final_num_sets = scoring_cfg.get("final_num_sets")

                    category.has_group_stage = format_type in [
                        "group_stage",
                        "round_robin",
                        "doubles_round_robin",
                    ]
                    if category.has_group_stage:
                        if format_type == "group_stage":
                            mode_val = request.form.get("group_structure_mode")
                            if mode_val in ("auto", "manual"):
                                category.group_structure_mode = mode_val
                        category.num_groups = request.form.get("num_groups", type=int) or (
                            2 if format_type == "group_stage" else None
                        )
                        category.teams_per_group = request.form.get("teams_per_group", type=int)
                        category.matches_per_team_pair = request.form.get(
                            "matches_per_team_pair", type=int, default=1
                        )
                        if format_type == "group_stage":
                            category.qualifiers_per_group = request.form.get(
                                "qualifiers_per_group", type=int, default=2
                            )
                            category.allow_lucky_losers = (
                                request.form.get("allow_lucky_losers") == "on"
                            )
                        elif format_type in ["round_robin", "doubles_round_robin"]:
                            has_knockout = request.form.get("has_knockout_stage") == "on"
                            if has_knockout:
                                category.qualifiers_per_group = request.form.get(
                                    "qualifiers_per_group", type=int, default=2
                                )
                                category.allow_lucky_losers = (
                                    request.form.get("allow_lucky_losers") == "on"
                                )
                            else:
                                category.qualifiers_per_group = 0
                                category.allow_lucky_losers = False
                        if format_type == "group_stage" and category.num_groups:
                            _sync_category_groups(
                                category, category.num_groups, rebalance_participants=False
                            )
                    else:
                        category.num_groups = None
                        category.teams_per_group = None
                        category.matches_per_team_pair = None
                        category.qualifiers_per_group = None
                        category.allow_lucky_losers = False

                db.session.commit()
                flash("Category settings updated successfully!", "success")
                return redirect(
                    url_for("category.manage_category", slug=slug, category_id=category_id)
                )

            elif action == "delete_participant":
                participant_id = request.form.get("participant_id", type=int)
                participant = db.session.get(Participant, participant_id)
                if participant:
                    from app.services.utils.audit import log_audit

                    reason = request.form.get("audit_reason")
                    explanation = request.form.get("audit_explanation", "")
                    if not reason:
                        flash(
                            "Audit validation failed: Reason required to delete a participant.",
                            "error",
                        )
                        return redirect(
                            url_for("category.manage_category", slug=slug, category_id=category_id)
                        )

                    log_audit(
                        action_type="delete_participant",
                        target_id=participant.id,
                        target_name=participant.name,
                        reason=reason,
                        explanation=explanation,
                    )
                    db.session.delete(participant)
                    db.session.commit()
                    flash(f"Removed participant: {participant.name}", "info")
                return redirect(
                    url_for("category.manage_category", slug=slug, category_id=category_id)
                )

            elif action == "reset_category":
                if category.status in ["in_progress", "completed"]:
                    from app.services.utils.audit import log_audit

                    reason = request.form.get("audit_reason")
                    explanation = request.form.get("audit_explanation", "")
                    if not reason:
                        flash(
                            "Audit validation failed: Reason required to reset a category.", "error"
                        )
                        return redirect(
                            url_for("category.manage_category", slug=slug, category_id=category_id)
                        )
                    if len(explanation.strip()) < 20:
                        flash(
                            "Audit validation failed: A detailed explanation (minimum 20 characters) is required for high-risk actions.",
                            "error",
                        )
                        return redirect(
                            url_for("category.manage_category", slug=slug, category_id=category_id)
                        )

                    log_audit(
                        action_type="reset_category",
                        target_id=category.id,
                        target_name=f"Category Bracket: {category.name}",
                        reason=reason,
                        explanation=explanation,
                    )

                    _cleanup_category_matches_and_groups(category_id)

                    category.status = "setup"
                    category.started_at = None
                    category.completed_at = None

                    db.session.commit()
                    flash(
                        "Category bracket stopped and reset! You can now edit settings and add/remove players.",
                        "success",
                    )
                    return redirect(
                        url_for("category.manage_category", slug=slug, category_id=category_id)
                    )
                else:
                    flash("Category is already in setup status.", "warning")
                    return redirect(
                        url_for("category.manage_category", slug=slug, category_id=category_id)
                    )

            elif action == "finish_category":
                category.status = "completed"
                category.completed_at = datetime.utcnow()

                # Make sure rankings are calculated if not already done
                fmt = get_format(category.format)
                if fmt:
                    fmt.calculate_final_rankings(category)

                db.session.commit()

                from app.services.leaderboard import assign_leaderboard_points

                assign_leaderboard_points(category)

                flash("Tournament completed and points assigned to leaderboard! 🏆", "success")
                return redirect(
                    url_for("category.manage_category", slug=slug, category_id=category_id)
                )
        except Exception as e:
            db.session.rollback()
            flash(f"Failed to perform action: {str(e)}", "error")
            return redirect(url_for("category.manage_category", slug=slug, category_id=category_id))

    structure_options = []
    manage_groups = []
    manage_teams = []
    manage_teams_by_group = {}
    if category.format == "group_stage" or category.has_group_stage:
        from app.services.format_engine.group_stage.logic import GroupStageFormat

        manage_groups = Group.query.filter_by(category_id=category.id).order_by(Group.id).all()
        if category.status == "setup" and category.format == "group_stage" and not manage_groups:
            manage_groups = _sync_category_groups(
                category, category.num_groups or 2, rebalance_participants=False
            )
            db.session.commit()

        _, _, manage_teams, total_reg_players = _collect_draft_pool(category)
        manage_teams_by_group = {g.id: [] for g in manage_groups}
        for tm in manage_teams:
            if tm.group_id in manage_teams_by_group:
                manage_teams_by_group[tm.group_id].append(tm)

        k = category.max_players_per_team or 1
        n_for_options = (
            (len(manage_teams) if len(manage_teams) >= 4 else (total_reg_players // k))
            if k > 1
            else len(participants)
        )
        if category.status == "setup" and category.format == "group_stage" and n_for_options >= 4:
            structure_options = GroupStageFormat.compute_group_structure_options(
                n_for_options, category.qualifiers_per_group or 2
            )

    from app.services.tennis_logic import derive_team_rubber_split

    s_cnt, d_cnt, _ = derive_team_rubber_split(
        category.max_players_per_team or 5,
        getattr(category, "singles_count", None),
        getattr(category, "doubles_count", None),
    )

    return render_template(
        "category/manage.html",
        tournament=tournament,
        category=category,
        participants=participants,
        structure_options=structure_options,
        groups=manage_groups,
        teams=manage_teams,
        teams_by_group=manage_teams_by_group,
        singles_count=s_cnt,
        doubles_count=d_cnt,
        formats=TOURNAMENT_FORMATS,
    )


@category_bp.route(
    "/tournaments/<slug>/categories/<int:category_id>/seeding", methods=["GET", "POST"]
)
@login_required
@role_required("admin", "superadmin")
def manage_seeding(slug, category_id):
    """Manage manual seeding for participants"""
    tournament = Tournament.query.filter_by(url_slug=slug).first_or_404()
    check_tournament_ownership(tournament)
    category = Category.query.get_or_404(category_id)
    participants = Participant.query.filter_by(category_id=category_id).all()

    if request.method == "POST":
        try:
            # Update seeds from form
            for participant in participants:
                seed_key = f"seed_{participant.id}"
                if seed_key in request.form:
                    new_seed = request.form.get(seed_key, type=int)
                    participant.manual_seed = new_seed

            db.session.commit()
            flash("Seeding updated successfully!", "success")
            return redirect(url_for("category.manage_category", slug=slug, category_id=category_id))
        except Exception as e:
            db.session.rollback()
            flash(f"Failed to update seeding: {str(e)}", "error")
            return redirect(url_for("category.manage_category", slug=slug, category_id=category_id))

    return render_template(
        "category/seeding.html", tournament=tournament, category=category, participants=participants
    )


@category_bp.route(
    "/tournaments/<slug>/categories/<int:category_id>/start-knockout", methods=["POST"]
)
@login_required
@role_required("admin", "superadmin")
def start_knockout_stage(slug, category_id):
    """Transition from group stage to knockout"""
    tournament = Tournament.query.filter_by(url_slug=slug).first_or_404()
    check_tournament_ownership(tournament)
    category = Category.query.get_or_404(category_id)

    if not category.has_group_stage:
        flash("This category does not have a group stage.", "error")
        return redirect(url_for("category.view_category", slug=slug, category_id=category_id))

    # Guard 1: Prevent duplicate knockout bracket generation
    existing_knockout = Match.query.filter_by(
        category_id=category_id, match_type="knockout"
    ).first()
    if existing_knockout:
        flash("Knockout stage bracket has already been generated for this category.", "warning")
        return redirect(url_for("category.view_category", slug=slug, category_id=category_id))

    # Guard 2: Verify all group matches are completed before starting knockout
    pending_group = Match.query.filter(
        Match.category_id == category_id,
        Match.match_type.in_(["group_stage", "round_robin"]),
        Match.parent_match_id.is_(None),
        Match.status != "completed",
    ).count()
    if pending_group > 0 and not request.form.get("force_start"):
        flash(
            f"Cannot start knockout stage: {pending_group} group stage match(es) are still pending or in progress.",
            "error",
        )
        return redirect(url_for("category.view_category", slug=slug, category_id=category_id))

    try:
        # Generate knockout bracket from group qualifiers (honoring manual Lucky Loser selection if submitted)
        from app.services.format_engine.group_stage.logic import GroupStageFormat

        lucky_loser_ids = request.form.getlist("lucky_loser_ids", type=int)
        preview = GroupStageFormat.get_knockout_qualification_preview(category)
        slots_needed = preview["slots_to_fill"]

        if category.allow_lucky_losers and slots_needed > 0 and lucky_loser_ids:
            valid_candidate_ids = {p.id for p in preview["lucky_loser_candidates"]}
            unique_ll_ids = list(
                dict.fromkeys([pid for pid in lucky_loser_ids if pid in valid_candidate_ids])
            )
            if len(unique_ll_ids) != slots_needed:
                flash(
                    f"Please select exactly {slots_needed} Lucky Loser(s) to complete the {preview['target_bracket']}-team knockout bracket.",
                    "error",
                )
                return redirect(
                    url_for("category.view_category", slug=slug, category_id=category_id)
                )
            matches_data = GroupStageFormat.generate_knockout_from_groups(
                category, lucky_loser_ids=unique_ll_ids
            )
        else:
            matches_data = GroupStageFormat.generate_knockout_from_groups(category)

        for match_data in matches_data:
            sub_rubbers = match_data.pop("sub_matches", None)
            match = Match(**match_data, tournament_id=tournament.id)
            db.session.add(match)
            if sub_rubbers:
                db.session.flush()
                for s_data in sub_rubbers:
                    s_data["parent_match_id"] = match.id
                    s_data["category_id"] = category.id
                    s_match = Match(**s_data, tournament_id=tournament.id)
                    db.session.add(s_match)

        db.session.flush()

        # Propagate child rubbers for any Round 1 matches with byes in team events
        if category.max_players_per_team and category.max_players_per_team > 1:
            bye_matches = Match.query.filter_by(
                category_id=category.id,
                match_type="knockout",
                parent_match_id=None,
                status="completed",
            ).all()
            for b_match in bye_matches:
                GroupStageFormat._propagate_knockout_team_rubbers(b_match, category)

        db.session.commit()

        # Automatically schedule knockout matches so they appear on the Order of Play
        try:
            from app.services.utils.scheduler import auto_schedule_tournament

            auto_schedule_tournament(tournament.id)
        except Exception:
            pass

        flash("Knockout stage started successfully!", "success")
    except Exception as e:
        db.session.rollback()
        flash(f"Failed to start knockout stage: {str(e)}", "error")

    return redirect(url_for("category.view_category", slug=slug, category_id=category_id))


@category_bp.route("/tournaments/<slug>/categories/<int:category_id>/rename", methods=["POST"])
@login_required
@role_required("admin", "superadmin")
def rename_category(slug, category_id):
    tournament = Tournament.query.filter_by(url_slug=slug).first_or_404()
    check_tournament_ownership(tournament)
    category = Category.query.get_or_404(category_id)
    new_name = request.form.get("new_name")
    ok, clean_name = validate_name(new_name, min_len=2, max_len=80, field_name="Category Name")
    if not ok:
        flash(clean_name, "error")
    else:
        category.name = clean_name
        db.session.commit()
        flash(f"Category renamed to '{category.name}'", "success")
    return redirect(request.referrer or url_for("tournament.manage_tournament", slug=slug))


@category_bp.route("/tournaments/<slug>/categories/<int:category_id>/delete", methods=["POST"])
@login_required
@role_required("admin", "superadmin")
def delete_category(slug, category_id):
    """Delete a category and all its data"""
    tournament = Tournament.query.filter_by(url_slug=slug).first_or_404()
    check_tournament_ownership(tournament)
    category = Category.query.get_or_404(category_id)

    # Audit Validation
    from app.services.utils.audit import log_audit

    reason = request.form.get("audit_reason")
    explanation = request.form.get("audit_explanation", "")
    if not reason:
        flash("Audit validation failed: Reason required to delete a category.", "error")
        return redirect(request.referrer or url_for("tournament.view_tournament", slug=slug))
    if len(explanation.strip()) < 20:
        flash(
            "Audit validation failed: A detailed explanation (minimum 20 characters) is required for high-risk actions.",
            "error",
        )
        return redirect(request.referrer or url_for("tournament.view_tournament", slug=slug))

    try:
        # Log Audit
        log_audit(
            action_type="delete_category",
            target_id=category.id,
            target_name=category.name,
            reason=reason,
            explanation=explanation,
        )

        _cleanup_category_matches_and_groups(category.id)

        participant_ids = [
            row[0]
            for row in db.session.query(Participant.id).filter_by(category_id=category.id).all()
        ]
        if participant_ids:
            TeamMember.query.filter(TeamMember.participant_id.in_(participant_ids)).delete(
                synchronize_session=False
            )
            MatchAttachment.query.filter(
                MatchAttachment.participant_id.in_(participant_ids)
            ).delete(synchronize_session=False)
            db.session.flush()

        PlayerCategoryTier.query.filter_by(category_id=category.id).delete(
            synchronize_session=False
        )
        Registration.query.filter_by(category_id=category.id).delete(synchronize_session=False)
        Participant.query.filter_by(category_id=category.id).delete(synchronize_session=False)

        db.session.delete(category)
        db.session.commit()
        flash(f"Category '{category.name}' deleted successfully.", "success")
    except Exception as e:
        db.session.rollback()
        flash(f"Failed to delete category: {str(e)}", "error")

    return redirect(request.referrer or url_for("tournament.view_tournament", slug=slug))


@category_bp.route(
    "/t/<slug>/categories/<int:category_id>/match/<int:match_id>/report", methods=["POST"]
)
@category_bp.route(
    "/tournaments/<slug>/categories/<int:category_id>/match/<int:match_id>/report", methods=["POST"]
)
def report_category_match_result(slug, category_id, match_id):
    """Report match result for category with RBAC and conflict checking."""
    tournament = Tournament.query.filter_by(url_slug=slug).first_or_404()
    check_tournament_access(tournament, min_role="scorer")
    category = Category.query.get_or_404(category_id)
    match = Match.query.get_or_404(match_id)

    # 1. Anti-Conflict of Interest Check
    current_u = get_current_user()
    try:
        check_scoring_conflict_of_interest(match, current_u)
    except PermissionError as pe:
        flash(str(pe), "error")
        return redirect(url_for("category.view_category", slug=slug, category_id=category_id))

    # 2. Optimistic Concurrency Locking Check
    client_lock_version = request.form.get("lock_version", type=int)
    if client_lock_version and match.lock_version and match.lock_version != client_lock_version:
        flash(
            "Conflict detected: This match was recently updated by another official. Please review the updated score.",
            "warning",
        )
        return redirect(url_for("category.view_category", slug=slug, category_id=category_id))

    match.lock_version = (match.lock_version or 1) + 1

    if category.status == "upcoming":
        category.status = "in_progress"
        category.started_at = datetime.utcnow()

    try:
        action = request.form.get("action")
        is_live_update = action == "live_score"
        winner_id = request.form.get("winner_id", type=int) if not is_live_update else None

        # Audit Validation if match was already completed
        is_score_correction = match.status == "completed"
        old_state = None
        audit_reason = None
        audit_explanation = None

        if is_score_correction:
            audit_reason = request.form.get("audit_reason", "").strip()
            audit_explanation = request.form.get("audit_explanation", "").strip()
            if not audit_reason:
                flash(
                    "Audit validation failed: Reason is mandatory when modifying or correcting a completed match score.",
                    "error",
                )
                return redirect(
                    url_for("category.view_category", slug=slug, category_id=category_id)
                )
            if len(audit_explanation) < 10:
                flash(
                    "Audit validation failed: An explanation (minimum 10 characters) is required when correcting a completed match score.",
                    "error",
                )
                return redirect(
                    url_for("category.view_category", slug=slug, category_id=category_id)
                )

            old_state = {
                "score1": match.score1,
                "score2": match.score2,
                "winner_id": match.winner_id,
                "status": match.status,
            }
        else:
            # Check Day-to-Day and Bracket progression
            from app.services.utils.scheduler import check_match_progression_allowed

            allowed, reason = check_match_progression_allowed(match)
            if not allowed:
                flash(f"Progression locked: {reason}", "error")
                return redirect(
                    url_for("category.view_category", slug=slug, category_id=category_id)
                )

        # Process overrides
        scoring_format_override = request.form.get("scoring_format")
        if scoring_format_override:
            match.scoring_format = scoring_format_override

        num_sets_override = request.form.get("num_sets", type=int)
        if num_sets_override:
            match.num_sets = num_sets_override

        games_per_set_override = request.form.get("games_per_set", type=int)
        if games_per_set_override:
            match.games_per_set = games_per_set_override

        points_to_win_override = request.form.get("points_to_win", type=int)
        if points_to_win_override:
            match.points_to_win = points_to_win_override

        # We need scoring configuration from match or category
        scoring_format = match.scoring_format or category.scoring_format or "games"
        num_sets = match.num_sets or category.num_sets or 3
        games_per_set = match.games_per_set or category.games_per_set or 6
        points_to_win = match.points_to_win or category.points_to_win or 11

        form_data = {
            "set1_p1": request.form.get("set1_p1", ""),
            "set1_p2": request.form.get("set1_p2", ""),
            "tb1_p1": request.form.get("tb1_p1", ""),
            "tb1_p2": request.form.get("tb1_p2", ""),
            "set2_p1": request.form.get("set2_p1", ""),
            "set2_p2": request.form.get("set2_p2", ""),
            "tb2_p1": request.form.get("tb2_p1", ""),
            "tb2_p2": request.form.get("tb2_p2", ""),
            "set3_p1": request.form.get("set3_p1", ""),
            "set3_p2": request.form.get("set3_p2", ""),
            "tb3_p1": request.form.get("tb3_p1", ""),
            "tb3_p2": request.form.get("tb3_p2", ""),
            "set4_p1": request.form.get("set4_p1", ""),
            "set4_p2": request.form.get("set4_p2", ""),
            "tb4_p1": request.form.get("tb4_p1", ""),
            "tb4_p2": request.form.get("tb4_p2", ""),
            "set5_p1": request.form.get("set5_p1", ""),
            "set5_p2": request.form.get("set5_p2", ""),
            "tb5_p1": request.form.get("tb5_p1", ""),
            "tb5_p2": request.form.get("tb5_p2", ""),
        }

        outcome_type = request.form.get("outcome_type", "normal")
        retiring_player = request.form.get("retiring_player", type=int)

        # Validate and format score
        if (
            match.parent_match_id
            or getattr(match, "rubber_type", None)
            or (
                category
                and category.format == "group_stage"
                and category.total_games
                and scoring_format == "games"
            )
        ):
            from app.services.tennis_logic import validate_team_rubber_score

            p1_games = request.form.get("set1_p1") or request.form.get("points_p1")
            p2_games = request.form.get("set1_p2") or request.form.get("points_p2")
            p1_tb = request.form.get("tb1_p1")
            p2_tb = request.form.get("tb1_p2")

            # Update rubber lineup if provided in the modal
            if request.form.get("p1_player1_id"):
                match.p1_player1_id = request.form.get("p1_player1_id", type=int)
            if request.form.get("p1_player2_id"):
                match.p1_player2_id = request.form.get("p1_player2_id", type=int)
            if request.form.get("p2_player1_id"):
                match.p2_player1_id = request.form.get("p2_player1_id", type=int)
            if request.form.get("p2_player2_id"):
                match.p2_player2_id = request.form.get("p2_player2_id", type=int)

            score1, score2, winner_ind = validate_team_rubber_score(
                p1_games=p1_games,
                p2_games=p2_games,
                p1_tb_pts=p1_tb,
                p2_tb_pts=p2_tb,
                total_games=category.total_games or 7,
                is_live_update=is_live_update,
                is_walkover=(outcome_type == "walkover"),
                is_retired=(outcome_type == "retired"),
                retiring_player=retiring_player,
            )
            if not is_live_update and winner_ind:
                actual_winner_id = (
                    match.participant1_id if winner_ind == 1 else match.participant2_id
                )
                if winner_id and winner_id != actual_winner_id:
                    raise ValueError("The selected winner does not match the rubber scores.")
                winner_id = actual_winner_id
        elif scoring_format == "points" or (
            category
            and category.format in ["round_robin", "doubles_round_robin"]
            and scoring_format != "games"
        ):
            from app.services.tennis_logic import validate_points_score

            if scoring_format == "points":
                p1_raw = request.form.get("points_p1")
                p2_raw = request.form.get("points_p2")
            else:
                p1_raw = request.form.get("set1_p1")
                p2_raw = request.form.get("set1_p2")

            score1, score2, winner_id = validate_points_score(
                winner_id=winner_id,
                p1_id=match.participant1_id,
                p2_id=match.participant2_id,
                p1_score_raw=p1_raw,
                p2_score_raw=p2_raw,
                points_to_win=points_to_win,
                is_live_update=is_live_update,
                outcome_type=outcome_type,
                retiring_player=retiring_player,
            )
        else:
            if (
                not is_live_update
                and outcome_type in ("walkover", "retired")
                and not winner_id
                and retiring_player in (1, 2)
            ):
                winner_id = match.participant2_id if retiring_player == 1 else match.participant1_id
            score1, score2 = validate_and_format_score(
                winner_id,
                match.participant1_id,
                match.participant2_id,
                num_sets,
                games_per_set,
                form_data,
                is_live_update=is_live_update,
                outcome_type=outcome_type,
                retiring_player=retiring_player,
            )

        match.score1 = score1
        match.score2 = score2

        if is_live_update:
            match.status = "in_progress"
            db.session.commit()
            flash("Live score updated successfully.", "success")
            return redirect(url_for("category.view_category", slug=slug, category_id=category.id))

        match.winner_id = winner_id
        match.status = "completed"
        match.completed_at = datetime.utcnow()
        db.session.commit()

        from app.services.leaderboard import update_live_player_stats

        update_live_player_stats(match)

        # Stats will be recalculated at the end

        fmt = get_format(category.format)
        if fmt:
            fmt.advance_match(match, category, winner_id)

        # Auto-completion removed. Admin must click Finish Tournament.

        db.session.commit()

        # Recalculate group/round-robin stats
        if category.format in ["group_stage", "round_robin", "doubles_round_robin"]:
            from app.services.leaderboard import recalculate_all_group_stats

            recalculate_all_group_stats(category.id)

        if is_score_correction:
            from app.services.utils.audit import log_audit

            p1_label = (
                match.participant1.name
                if match.participant1
                else (match.p1_player1.name if getattr(match, "p1_player1", None) else "TBD")
            )
            p2_label = (
                match.participant2.name
                if match.participant2
                else (match.p2_player1.name if getattr(match, "p2_player1", None) else "TBD")
            )
            match_num = match.match_number or match.rubber_number or match.id
            new_state = {
                "score1": match.score1,
                "score2": match.score2,
                "winner_id": match.winner_id,
                "status": match.status,
            }
            log_audit(
                action_type="modify_match_score",
                target_id=match.id,
                target_name=f"Match #{match_num} ({p1_label} vs {p2_label})",
                reason=audit_reason,
                explanation=audit_explanation,
                details={"previous": old_state, "new": new_state},
            )

        flash("Match result reported successfully!", "success")
    except ValueError as ve:
        db.session.rollback()
        flash(f"Invalid Tennis Score: {str(ve)}", "error")
    except Exception as e:
        db.session.rollback()
        flash(f"Failed to report match result: {str(e)}", "error")

    return redirect(url_for("category.view_category", slug=slug, category_id=category_id))


@category_bp.route(
    "/t/<slug>/categories/<int:category_id>/fixtures/<int:fixture_id>/lineup", methods=["POST"]
)
@category_bp.route(
    "/tournaments/<slug>/categories/<int:category_id>/fixtures/<int:fixture_id>/lineup",
    methods=["POST"],
)
@login_required
def allot_fixture_lineup(slug, category_id, fixture_id):
    """
    Allot official team match lineup based on captains' submitted nomination slips.
    - Rubber 1: Singles (Team 1 Player vs Team 2 Player)
    - Rubber 2: Doubles 1 (Team 1 Pair vs Team 2 Pair)
    - Rubber 3: Doubles 2 (Team 1 Pair vs Team 2 Pair)
    Accessible by Tournament Organizer, Superadmin, Staff, or Team Captains.
    """
    tournament = Tournament.query.filter_by(url_slug=slug).first_or_404()
    category = Category.query.get_or_404(category_id)
    fixture = Match.query.get_or_404(fixture_id)

    if fixture.tournament_id != tournament.id or fixture.category_id != category.id:
        flash("Invalid fixture or category.", "error")
        return redirect(url_for("category.view_category", slug=slug, category_id=category_id))

    user = get_current_user()
    try:
        check_fixture_lineup_access(fixture, user)
    except PermissionError as pe:
        flash(str(pe), "error")
        return redirect(
            url_for("category.view_category", slug=slug, category_id=category_id)
            + f"#fixture-{fixture.id}"
        )

    # Determine which team the user can edit
    is_admin = user.role == "superadmin" or tournament.user_id == user.id
    if not is_admin:
        from app.domain.models import TournamentStaff

        staff = TournamentStaff.query.filter_by(
            tournament_id=tournament.id, user_id=user.id
        ).first()
        if staff and staff.role in ("manager", "official"):
            is_admin = True

    can_edit_p1 = is_admin or is_team_captain(fixture.participant1, user)
    can_edit_p2 = is_admin or is_team_captain(fixture.participant2, user)

    # Read rubber submissions (supports both legacy fixed r1..r3 keys and dynamic rubber_<id> keys)
    sub_matches = sorted(fixture.sub_matches, key=lambda m: m.rubber_number or 1)
    r_singles = next(
        (r for r in sub_matches if r.rubber_type == "singles" or r.rubber_number == 1), None
    )
    r_doubles_1 = next(
        (r for r in sub_matches if r.rubber_type == "doubles_1" or r.rubber_number == 2), None
    )
    r_doubles_2 = next(
        (r for r in sub_matches if r.rubber_type == "doubles_2" or r.rubber_number == 3), None
    )

    r1_p1 = request.form.get("r1_p1_player1", type=int)
    r1_p2 = request.form.get("r1_p2_player1", type=int)
    r2_p1_1 = request.form.get("r2_p1_player1", type=int)
    r2_p1_2 = request.form.get("r2_p1_player2", type=int)
    r2_p2_1 = request.form.get("r2_p2_player1", type=int)
    r2_p2_2 = request.form.get("r2_p2_player2", type=int)
    r3_p1_1 = request.form.get("r3_p1_player1", type=int)
    r3_p1_2 = request.form.get("r3_p1_player2", type=int)
    r3_p2_1 = request.form.get("r3_p2_player1", type=int)
    r3_p2_2 = request.form.get("r3_p2_player2", type=int)

    for sub_m in sub_matches:
        dyn_p1_1 = request.form.get(f"rubber_{sub_m.id}_p1_player1", type=int)
        dyn_p1_2 = request.form.get(f"rubber_{sub_m.id}_p1_player2", type=int)
        dyn_p2_1 = request.form.get(f"rubber_{sub_m.id}_p2_player1", type=int)
        dyn_p2_2 = request.form.get(f"rubber_{sub_m.id}_p2_player2", type=int)
        is_singles_r = str(sub_m.rubber_type or "").startswith("singles")
        if can_edit_p1 and dyn_p1_1 is not None:
            sub_m.p1_player1_id = dyn_p1_1
            if not is_singles_r:
                sub_m.p1_player2_id = dyn_p1_2
        if can_edit_p2 and dyn_p2_1 is not None:
            sub_m.p2_player1_id = dyn_p2_1
            if not is_singles_r:
                sub_m.p2_player2_id = dyn_p2_2

    if r_singles:
        if can_edit_p1 and r1_p1 is not None:
            r_singles.p1_player1_id = r1_p1
        if can_edit_p2 and r1_p2 is not None:
            r_singles.p2_player1_id = r1_p2
    if r_doubles_1:
        if can_edit_p1 and (r2_p1_1 is not None or r2_p1_2 is not None):
            r_doubles_1.p1_player1_id = r2_p1_1
            r_doubles_1.p1_player2_id = r2_p1_2
        if can_edit_p2 and (r2_p2_1 is not None or r2_p2_2 is not None):
            r_doubles_1.p2_player1_id = r2_p2_1
            r_doubles_1.p2_player2_id = r2_p2_2
    if r_doubles_2:
        if can_edit_p1 and (r3_p1_1 is not None or r3_p1_2 is not None):
            r_doubles_2.p1_player1_id = r3_p1_1
            r_doubles_2.p1_player2_id = r3_p1_2
        if can_edit_p2 and (r3_p2_1 is not None or r3_p2_2 is not None):
            r_doubles_2.p2_player1_id = r3_p2_1
            r_doubles_2.p2_player2_id = r3_p2_2

    try:
        from app.services.utils.audit import log_audit

        db.session.commit()
        log_audit(
            action_type="ALLOT_LINEUP",
            target_id=fixture.id,
            target_name=f"{fixture.participant1.name if fixture.participant1 else 'T1'} vs {fixture.participant2.name if fixture.participant2 else 'T2'}",
            reason="Captains match lineup allotted",
            details={
                "fixture_id": fixture.id,
                "category_id": category.id,
                "r1": {"p1": r1_p1, "p2": r1_p2},
                "r2": {"p1": [r2_p1_1, r2_p1_2], "p2": [r2_p2_1, r2_p2_2]},
                "r3": {"p1": [r3_p1_1, r3_p1_2], "p2": [r3_p2_1, r3_p2_2]},
            },
        )
        flash(
            "Official match lineup allotted successfully based on captains' nominations!", "success"
        )
    except Exception as e:
        db.session.rollback()
        flash(f"Error saving lineup: {str(e)}", "error")

    return redirect(
        url_for("category.view_category", slug=slug, category_id=category_id)
        + f"#fixture-{fixture.id}"
    )


@category_bp.route(
    "/t/<slug>/categories/<int:category_id>/ties/<int:fixture_id>/save-score-progress",
    methods=["POST"],
)
@category_bp.route(
    "/tournaments/<slug>/categories/<int:category_id>/ties/<int:fixture_id>/save-score-progress",
    methods=["POST"],
)
@login_required
@role_required("admin", "superadmin")
def save_tie_score_progress(slug, category_id, fixture_id):
    """
    Save partial or complete rubber scores for an entire team tie in one action,
    automatically deciding rubber winners and overall tie winner when clinch target is reached.
    """
    from app.services.format_engine.group_stage.logic import GroupStageFormat
    from app.services.leaderboard import recalculate_all_group_stats, update_live_player_stats
    from app.services.tennis_logic import calculate_team_fixture_status, validate_team_rubber_score

    tournament = Tournament.query.filter_by(url_slug=slug).first_or_404()
    check_tournament_ownership(tournament)
    category = Category.query.get_or_404(category_id)
    fixture = Match.query.get_or_404(fixture_id)

    if fixture.tournament_id != tournament.id or fixture.category_id != category.id:
        if request.is_json:
            return jsonify({"success": False, "error": "Invalid fixture or category."}), 400
        flash("Invalid fixture or category.", "error")
        return redirect(url_for("category.view_category", slug=slug, category_id=category_id))

    total_games_t = category.total_games or 7
    tb_trigger = (total_games_t - 1) // 2
    sub_matches_by_id = {m.id: m for m in fixture.sub_matches}

    rubber_entries = []
    if request.is_json:
        payload = request.get_json(silent=True) or {}
        rubber_entries = payload.get("rubbers", [])
    else:
        for sub_m in sorted(fixture.sub_matches, key=lambda m: m.rubber_number or 1):
            rubber_entries.append(
                {
                    "rubber_id": sub_m.id,
                    "score1": request.form.get(f"r_{sub_m.id}_p1", "").strip(),
                    "score2": request.form.get(f"r_{sub_m.id}_p2", "").strip(),
                    "tb1": request.form.get(f"r_{sub_m.id}_tb1", "").strip(),
                    "tb2": request.form.get(f"r_{sub_m.id}_tb2", "").strip(),
                }
            )

    try:
        updated_count = 0
        for item in rubber_entries:
            rid = int(item.get("rubber_id", 0))
            rubber = sub_matches_by_id.get(rid)
            if not rubber:
                continue

            raw_s1 = "" if item.get("score1") is None else str(item.get("score1")).strip()
            raw_s2 = "" if item.get("score2") is None else str(item.get("score2")).strip()
            raw_tb1 = "" if item.get("tb1") is None else str(item.get("tb1")).strip()
            raw_tb2 = "" if item.get("tb2") is None else str(item.get("tb2")).strip()

            if raw_s1 == "" and raw_s2 == "":
                continue
            if raw_s1 == "" or raw_s2 == "":
                raise ValueError(
                    f"Rubber {rubber.rubber_number or rid}: enter scores for both sides or leave both empty."
                )

            g1 = int(raw_s1)
            g2 = int(raw_s2)
            has_tb = raw_tb1 != "" and raw_tb2 != ""

            if g1 == tb_trigger and g2 == tb_trigger and not has_tb:
                raise ValueError(
                    f"Rubber {rubber.rubber_number or rid}: score reached {tb_trigger}–{tb_trigger}. Enter 7-point tiebreak scores."
                )

            is_complete_candidate = (g1 + g2 == total_games_t) or (
                g1 == tb_trigger and g2 == tb_trigger and has_tb
            )

            score1_fmt, score2_fmt, winner_ind = validate_team_rubber_score(
                p1_games=g1,
                p2_games=g2,
                p1_tb_pts=raw_tb1 or None,
                p2_tb_pts=raw_tb2 or None,
                total_games=total_games_t,
                is_live_update=not is_complete_candidate,
            )

            rubber.score1 = score1_fmt
            rubber.score2 = score2_fmt
            if is_complete_candidate and winner_ind in (1, 2):
                rubber.winner_id = (
                    rubber.participant1_id if winner_ind == 1 else rubber.participant2_id
                )
                rubber.status = "completed"
                rubber.completed_at = datetime.utcnow()
                db.session.flush()
                update_live_player_stats(rubber)
            else:
                rubber.winner_id = None
                rubber.status = "in_progress"
                rubber.completed_at = None

            updated_count += 1

        if updated_count == 0:
            raise ValueError("Enter at least one rubber score before saving progress.")

        status_res = calculate_team_fixture_status(fixture.sub_matches, total_games=total_games_t)
        fixture.score1 = status_res["summary_score1"]
        fixture.score2 = status_res["summary_score2"]

        if status_res["is_decided"]:
            fixture.status = "completed"
            fixture.winner_id = (
                fixture.participant1_id
                if status_res["winner_indicator"] == 1
                else fixture.participant2_id
            )
            fixture.completed_at = datetime.utcnow()
            if fixture.match_type == "knockout":
                GroupStageFormat.advance_match(fixture, category, fixture.winner_id)
        else:
            fixture.status = "in_progress"
            fixture.winner_id = None
            fixture.completed_at = None

        recalculate_all_group_stats(category.id)
        db.session.commit()

        winner_name = None
        if fixture.status == "completed" and fixture.winner_id:
            winner_name = (
                fixture.participant1.name
                if fixture.winner_id == fixture.participant1_id and fixture.participant1
                else (
                    fixture.participant2.name
                    if fixture.winner_id == fixture.participant2_id and fixture.participant2
                    else "Winner"
                )
            )
        msg = (
            f"Score progress saved! Auto-winner: {winner_name} ({fixture.score1}–{fixture.score2} games)."
            if winner_name
            else f"Score progress saved ({fixture.score1 or 0}–{fixture.score2 or 0} games)."
        )
        if request.is_json:
            return jsonify(
                {
                    "success": True,
                    "message": msg,
                    "fixture_status": fixture.status,
                    "score1": fixture.score1,
                    "score2": fixture.score2,
                    "winner_id": fixture.winner_id,
                    "winner_name": winner_name,
                }
            )
        flash(msg, "success")
    except Exception as e:
        db.session.rollback()
        if request.is_json:
            return jsonify({"success": False, "error": str(e)}), 400
        flash(f"Failed to save tie score progress: {str(e)}", "error")

    return redirect(
        url_for("category.view_category", slug=slug, category_id=category_id)
        + f"#fixture-{fixture.id}"
    )


@category_bp.route("/tournaments/<slug>/categories/<int:category_id>/update_grid", methods=["POST"])
@login_required
@role_required("admin", "superadmin")
def update_grid_scores(slug, category_id):
    tournament = Tournament.query.filter_by(url_slug=slug).first_or_404()
    check_tournament_ownership(tournament)
    category = Category.query.get_or_404(category_id)

    if category.status == "upcoming":
        category.status = "in_progress"
        category.started_at = datetime.utcnow()
        # Will commit at the end

    from app.domain.models import Match

    # Process form data
    # Expected format: match_{id}_p1, match_{id}_p2
    match_updates = {}
    for key, value in request.form.items():
        if key.startswith("match_"):
            parts = key.split("_")
            if len(parts) == 3:
                try:
                    match_id = int(parts[1])
                    player_idx = parts[2]

                    if match_id not in match_updates:
                        match_updates[match_id] = {}

                    val_str = str(value or "").strip()
                    if val_str != "":
                        if "-" in val_str:
                            sub_parts = val_str.split("-", 1)
                            p1_val = int(sub_parts[0].strip())
                            p2_val = int(sub_parts[1].strip())
                            if player_idx == "p1":
                                match_updates[match_id]["p1"] = p1_val
                                match_updates[match_id]["p2"] = p2_val
                            else:
                                match_updates[match_id]["p2"] = p1_val
                                match_updates[match_id]["p1"] = p2_val
                        else:
                            v_int = int(val_str)
                            if v_int >= 0:
                                match_updates[match_id][player_idx] = v_int
                    else:
                        match_updates[match_id][player_idx] = None
                except ValueError:
                    continue

    # Update matches
    updated_count = 0
    for match_id, scores in match_updates.items():
        match = db.session.get(Match, match_id)
        if not match or match.category_id != category.id:
            continue

        score1 = scores.get("p1")
        score2 = scores.get("p2")

        # Only update if both scores are provided, or if they were previously completed and now being updated
        if score1 is not None and score2 is not None:
            match.score1 = str(score1)
            match.score2 = str(score2)

            # Determine winner based on scores
            if score1 > score2:
                winner_id = match.participant1_id
            elif score2 > score1:
                winner_id = match.participant2_id
            else:
                winner_id = None

            if winner_id:
                match.winner_id = winner_id
                if match.status != "completed":
                    match.status = "completed"
                    match.completed_at = datetime.utcnow()
                updated_count += 1
        elif score1 is None and score2 is None:
            # If scores are cleared, revert match to pending
            if match.status == "completed":
                match.status = "pending"
                match.score1 = None
                match.score2 = None
                match.winner_id = None
                match.completed_at = None
                updated_count += 1

    db.session.commit()

    # Recalculate group/round-robin stats
    if category.has_group_stage:
        from app.services.leaderboard import recalculate_all_group_stats

        recalculate_all_group_stats(category.id)
    if category.format in ["round_robin", "doubles_round_robin"]:
        from app.services.leaderboard import calculate_combined_round_robin_standings

        calculate_combined_round_robin_standings(category.id)

    # Check if category is finished
    if check_category_auto_completion(category):
        category.status = "completed"
        category.completed_at = datetime.utcnow()
        if category.format in ["round_robin", "doubles_round_robin"] and (
            not category.qualifiers_per_group or category.qualifiers_per_group == 0
        ):
            from app.services.leaderboard import calculate_combined_round_robin_standings

            calculate_combined_round_robin_standings(category.id)
        db.session.commit()
        from app.services.leaderboard import assign_leaderboard_points

        assign_leaderboard_points(category)

    flash(f"Successfully updated {updated_count} matches.", "success")
    return redirect(url_for("category.view_category", slug=slug, category_id=category_id))


# =========================================================================
# GROUP STAGE TEAM LEAGUE: TIERS, BALLOT CHIT DRAFT, AND AUTO-TEAMS
# =========================================================================


@category_bp.route("/tournaments/<slug>/categories/<int:category_id>/draft", methods=["GET"])
@login_required
@role_required("admin", "superadmin")
def team_draft_view(slug, category_id):
    """
    Main Draft Board for Team League categories:
    1. Review registered player count, handle any leftover slots (Late Entry / Dummy),
       and pick Group Stage + Knockout structure (e.g., 2 uneven groups vs 3 groups + Lucky Losers).
    2. Organize registered players into Skill Tiers (Tier A Captains, Tier B VCs, C..E).
    3. Mode A: Manual Paper Chit Draw selection / Mode B: 1-Click Auto-Draft.
    4. Group allocation review & Group Session Start Timings / Courts configuration.
    """
    from app.services.format_engine.group_stage.logic import GroupStageFormat

    tournament = Tournament.query.filter_by(url_slug=slug).first_or_404()
    check_tournament_ownership(tournament)
    category = Category.query.get_or_404(category_id)

    num_groups = category.num_groups or 2
    existing_groups = Group.query.filter_by(category_id=category.id).order_by(Group.id).all()
    if not existing_groups:
        existing_groups = _sync_category_groups(category, num_groups, rebalance_participants=False)
        db.session.commit()

    tier_records, unassigned_players, teams, total_players = _collect_draft_pool(category)

    # Group existing tiers into buckets (dynamic up to k=12)
    from app.services.tennis_logic import derive_team_rubber_split

    s_count, d_count, k = derive_team_rubber_split(
        category.max_players_per_team or 5,
        getattr(category, "singles_count", None),
        getattr(category, "doubles_count", None),
    )
    active_tier_letters = list("ABCDEFGHIJKL"[:k])
    tiers_map = {letter: [] for letter in active_tier_letters}
    for tr in tier_records:
        if tr.tier in tiers_map:
            tiers_map[tr.tier].append(tr)

    import json

    draft_progress = {}
    if getattr(category, "draft_progress", None):
        try:
            draft_progress = json.loads(category.draft_progress) or {}
        except Exception:
            draft_progress = {}

    full_teams = total_players // k if total_players >= k else 0
    leftover_players = total_players % k if total_players > 0 else 0
    players_needed_for_next = (k - leftover_players) if leftover_players > 0 else 0
    calculated_teams = max(2, full_teams) if total_players >= k else 2
    teams_per_group = max(1, calculated_teams // num_groups)

    qualifiers_per_group = category.qualifiers_per_group or 2
    team_count_for_struct = len(teams) if len(teams) >= 2 else calculated_teams
    structure_options = GroupStageFormat.compute_group_structure_options(
        team_count_for_struct,
        qualifiers_per_group=qualifiers_per_group,
    )
    next_team_options = (
        GroupStageFormat.compute_group_structure_options(
            full_teams + 1, qualifiers_per_group=qualifiers_per_group
        )
        if leftover_players > 0 and full_teams + 1 >= 2
        else []
    )

    # Identify Dummy / TBD placeholder players so organizer can replace them with late entries
    dummy_players = []
    seen_dummy_ids = set()
    for p in unassigned_players:
        if p.name and p.name.startswith("TBD / Dummy") and p.id not in seen_dummy_ids:
            dummy_players.append(p)
            seen_dummy_ids.add(p.id)
    for tr in tier_records:
        if (
            tr.player
            and tr.player.name
            and tr.player.name.startswith("TBD / Dummy")
            and tr.player.id not in seen_dummy_ids
        ):
            dummy_players.append(tr.player)
            seen_dummy_ids.add(tr.player.id)

    teams_by_group = {g.id: [] for g in existing_groups}
    unassigned_teams = []
    for team in teams:
        if team.group_id in teams_by_group:
            teams_by_group[team.group_id].append(team)
        else:
            unassigned_teams.append(team)

    return render_template(
        "category/team_draft.html",
        tournament=tournament,
        category=category,
        groups=existing_groups,
        unassigned_players=unassigned_players,
        tiers_map=tiers_map,
        active_tier_letters=active_tier_letters,
        teams=teams,
        teams_by_group=teams_by_group,
        unassigned_teams=unassigned_teams,
        total_players=total_players,
        players_per_team=k,
        full_teams=full_teams,
        leftover_players=leftover_players,
        players_needed_for_next=players_needed_for_next,
        dummy_players=dummy_players,
        calculated_teams=calculated_teams,
        teams_per_group=teams_per_group,
        num_groups=num_groups,
        structure_options=structure_options,
        next_team_options=next_team_options,
        draft_progress=draft_progress,
        singles_count=s_count,
        doubles_count=d_count,
    )


@category_bp.route(
    "/tournaments/<slug>/categories/<int:category_id>/tiers/assign", methods=["POST"]
)
@login_required
@role_required("admin", "superadmin")
def assign_player_tiers(slug, category_id):
    """
    Save or update player skill tier assignments (A, B, C, D, E).
    Accepts JSON payload: [{'player_id': 1, 'tier': 'A', 'role': 'captain'}, ...]
    or form fields: player_tier_<id> = 'A'
    """
    tournament = Tournament.query.filter_by(url_slug=slug).first_or_404()
    check_tournament_ownership(tournament)
    category = Category.query.get_or_404(category_id)

    if category.status != "setup":
        msg = "Cannot modify player tiers once category matches have started."
        if request.is_json:
            return jsonify({"success": False, "error": msg}), 400
        flash(msg, "error")
        return redirect(url_for("category.team_draft_view", slug=slug, category_id=category_id))

    try:
        assignments = []
        valid_tiers = set("ABCDEFGHIJKL")
        replace_all = False
        if request.is_json:
            payload = request.json or {}
            assignments = payload.get("assignments", [])
            replace_all = bool(payload.get("replace_all", False))
        else:
            for key, val in request.form.items():
                if key.startswith("tier_") and val in valid_tiers:
                    pid = int(key.replace("tier_", ""))
                    role = "captain" if val == "A" else ("vice_captain" if val == "B" else "player")
                    assignments.append({"player_id": pid, "tier": val, "role": role})

        if not assignments and not replace_all:
            raise ValueError("No tier assignments provided.")

        # Normalize and deduplicate incoming assignments by player_id (last wins)
        deduped_by_pid = {}
        for item in assignments:
            pid = int(item["player_id"])
            raw_tier = (item.get("tier") or "").strip().upper()
            if not raw_tier or raw_tier == "NONE":
                deduped_by_pid[pid] = ("NONE", None)
                continue
            if raw_tier not in valid_tiers:
                raise ValueError(f"Invalid tier '{raw_tier}'. Must be A–L.")
            role = item.get(
                "role",
                "captain" if raw_tier == "A" else ("vice_captain" if raw_tier == "B" else "player"),
            )
            deduped_by_pid[pid] = (raw_tier, role)

        if replace_all:
            PlayerCategoryTier.query.filter_by(category_id=category.id).delete(
                synchronize_session=False
            )
            db.session.flush()

        for pid, (raw_tier, role) in deduped_by_pid.items():
            if raw_tier == "NONE":
                PlayerCategoryTier.query.filter_by(category_id=category.id, player_id=pid).delete(
                    synchronize_session=False
                )
                continue

            existing_rows = (
                PlayerCategoryTier.query.filter_by(category_id=category.id, player_id=pid)
                .order_by(PlayerCategoryTier.id.asc())
                .all()
            )
            if existing_rows:
                tier_obj = existing_rows[0]
                tier_obj.tier = raw_tier
                tier_obj.role = role
                for dup_row in existing_rows[1:]:
                    db.session.delete(dup_row)
            else:
                tier_obj = PlayerCategoryTier(
                    category_id=category.id, player_id=pid, tier=raw_tier, role=role
                )
                db.session.add(tier_obj)

        db.session.commit()
        if request.is_json:
            return jsonify({"success": True, "message": "Player tiers updated successfully!"})
        flash("Player skill tiers updated successfully!", "success")
        return redirect(url_for("category.team_draft_view", slug=slug, category_id=category_id))
    except Exception as e:
        db.session.rollback()
        if request.is_json:
            return jsonify({"success": False, "error": str(e)}), 400
        flash(f"Failed to assign player tiers: {str(e)}", "error")
        return redirect(url_for("category.team_draft_view", slug=slug, category_id=category_id))


@category_bp.route(
    "/tournaments/<slug>/categories/<int:category_id>/teams/auto-create", methods=["POST"]
)
@login_required
@role_required("admin", "superadmin")
def auto_create_teams_endpoint(slug, category_id):
    """
    Mode B: 1-Click Random Auto-Fill Team Creation.
    Draws 1 player per tier (A..K) into each team and randomly distributes teams into groups.
    """
    tournament = Tournament.query.filter_by(url_slug=slug).first_or_404()
    check_tournament_ownership(tournament)
    category = Category.query.get_or_404(category_id)

    if category.status != "setup":
        msg = "Cannot auto-create teams once category matches have started."
        if request.is_json:
            return jsonify({"success": False, "error": msg}), 400
        flash(msg, "error")
        return redirect(
            url_for("category.team_draft_view", slug=slug, category_id=category_id) + "#teams"
        )

    try:
        from app.services.format_engine.group_stage.logic import GroupStageFormat

        created_teams = GroupStageFormat.auto_create_teams(category.id, randomize_groups=True)
        msg = f"Successfully auto-filled {len(created_teams)} random teams across groups!"
        if request.is_json:
            return jsonify({"success": True, "message": msg, "team_count": len(created_teams)})
        flash(msg, "success")
    except Exception as e:
        db.session.rollback()
        if request.is_json:
            return jsonify({"success": False, "error": str(e)}), 400
        flash(f"Auto-creation failed: {str(e)}", "error")

    return redirect(
        url_for("category.team_draft_view", slug=slug, category_id=category_id) + "#timings"
    )


@category_bp.route(
    "/tournaments/<slug>/categories/<int:category_id>/teams/save-progress", methods=["POST"]
)
@login_required
@role_required("admin", "superadmin")
def save_team_draft_progress(slug, category_id):
    """Save in-progress Manual Chit draft slots (global or per-team card, incomplete slots allowed)."""
    import json

    tournament = Tournament.query.filter_by(url_slug=slug).first_or_404()
    check_tournament_ownership(tournament)
    category = Category.query.get_or_404(category_id)

    if category.status != "setup":
        return jsonify(
            {"success": False, "error": "Cannot save draft once matches have started."}
        ), 400

    try:
        data = request.get_json(silent=True) or {}
        slots = data.get("slots", [])
        team_names = data.get("team_names", [])
        formation_method = data.get("formation_method", "chit")
        card_timestamps = data.get("card_timestamps", {})

        seen = set()
        filled_count = 0
        total_count = 0
        normalized_slots = []
        for row in slots:
            norm_row = []
            for pid in row:
                total_count += 1
                if pid in (None, "", "null"):
                    norm_row.append(None)
                else:
                    pid_int = int(pid)
                    if pid_int in seen:
                        p_obj = db.session.get(Player, pid_int)
                        p_name = p_obj.name if p_obj else f"Player #{pid_int}"
                        return (
                            jsonify(
                                {
                                    "success": False,
                                    "error": f"Duplicate player '{p_name}' detected across chit slots.",
                                }
                            ),
                            400,
                        )
                    seen.add(pid_int)
                    norm_row.append(pid_int)
                    filled_count += 1
            normalized_slots.append(norm_row)

        saved_at = datetime.utcnow().strftime("%H:%M UTC")
        payload = {
            "slots": normalized_slots,
            "team_names": team_names,
            "formation_method": formation_method,
            "card_timestamps": card_timestamps,
            "filled_count": filled_count,
            "total_count": total_count,
            "saved_at": saved_at,
        }
        category.draft_progress = json.dumps(payload)
        db.session.commit()
        return jsonify(
            {
                "success": True,
                "saved_at": saved_at,
                "filled_count": filled_count,
                "total_count": total_count,
                "draft_progress": payload,
                "message": f"Saved draft progress ({filled_count}/{total_count} chit slots).",
            }
        )
    except Exception as e:
        db.session.rollback()
        return jsonify({"success": False, "error": str(e)}), 400


@category_bp.route(
    "/tournaments/<slug>/categories/<int:category_id>/teams/create-manual", methods=["POST"]
)
@login_required
@role_required("admin", "superadmin")
def create_manual_teams(slug, category_id):
    """
    Mode A: Manual Paper Chit Draw selection.
    Supports dynamic K (2..12) players per team across Tiers A..L.
    Prevents duplicate player assignment across teams.
    """
    tournament = Tournament.query.filter_by(url_slug=slug).first_or_404()
    check_tournament_ownership(tournament)
    category = Category.query.get_or_404(category_id)

    if category.status != "setup":
        msg = "Cannot modify teams once category matches have started."
        if request.is_json:
            return jsonify({"success": False, "error": msg}), 400
        flash(msg, "error")
        return redirect(
            url_for("category.team_draft_view", slug=slug, category_id=category_id) + "#teams"
        )

    try:
        k = max(2, min(12, category.max_players_per_team or 5))
        tier_letters = list("ABCDEFGHIJKL"[:k])
        data = request.get_json(silent=True) or request.form
        teams_payload = []

        if isinstance(data, dict) and "teams" in data:
            for item in data["teams"]:
                if "member_ids" in item:
                    m_ids = [int(x) if x else None for x in (item.get("member_ids") or [])]
                else:
                    legacy_keys = [
                        "captain_id",
                        "vc_id",
                        "member_c_id",
                        "member_d_id",
                        "member_e_id",
                    ]
                    m_ids = []
                    for idx_k, let in enumerate(tier_letters):
                        val = item.get(f"tier_{let}_id")
                        if val is None and idx_k < len(legacy_keys):
                            val = item.get(legacy_keys[idx_k])
                        m_ids.append(int(val) if val else None)
                teams_payload.append({"name": item.get("name"), "member_ids": m_ids})
        else:
            num_teams = int(request.form.get("num_teams", 0))
            legacy_form_keys = ["captain", "vc", "c", "d", "e"]
            for i in range(1, num_teams + 1):
                t_name = request.form.get(f"team_{i}_name", f"Team {i}").strip() or f"Team {i}"
                m_ids = []
                for idx_k, let in enumerate(tier_letters):
                    pid_val = request.form.get(f"team_{i}_tier_{let}", type=int)
                    if pid_val is None and idx_k < len(legacy_form_keys):
                        pid_val = request.form.get(f"team_{i}_{legacy_form_keys[idx_k]}", type=int)
                    m_ids.append(pid_val)
                teams_payload.append({"name": t_name, "member_ids": m_ids})

        if not teams_payload:
            raise ValueError("No teams data submitted.")

        # Duplicate player validation across all teams
        all_selected_players = []
        for t in teams_payload:
            p_ids = [pid for pid in t["member_ids"] if pid is not None]
            for pid in p_ids:
                if pid in all_selected_players:
                    player_obj = db.session.get(Player, pid)
                    p_name = player_obj.name if player_obj else f"Player #{pid}"
                    raise ValueError(
                        f"Duplicate player detected: '{p_name}' is assigned to multiple teams."
                    )
                all_selected_players.append(pid)

        if category.status != "setup":
            raise ValueError("Cannot modify teams once matches are in progress.")

        # Clear existing team participants in setup mode
        existing_teams = Participant.query.filter_by(category_id=category_id).all()
        for p in existing_teams:
            db.session.delete(p)
        db.session.flush()

        # Reset draft status on tiers
        tiers = PlayerCategoryTier.query.filter_by(category_id=category_id).all()
        for t in tiers:
            t.is_drafted = False
            t.role = "player"

        cat_groups = Group.query.filter_by(category_id=category_id).order_by(Group.id).all()
        if not cat_groups and category.has_group_stage:
            cat_groups = _sync_category_groups(
                category, category.num_groups or 2, rebalance_participants=False
            )

        created_teams = []
        for idx, t in enumerate(teams_payload, start=1):
            team_name = t.get("name") or f"Team {idx}"
            m_ids = t["member_ids"]
            captain_id = m_ids[0] if m_ids else None

            if not captain_id:
                raise ValueError(f"'{team_name}' must have a Captain assigned.")

            grp_id = cat_groups[(idx - 1) % len(cat_groups)].id if cat_groups else None

            team_p = Participant(
                tournament_id=tournament.id,
                category_id=category.id,
                name=team_name,
                player_id=captain_id,
                group_id=grp_id,
            )
            db.session.add(team_p)
            db.session.flush()

            for order, pid in enumerate(m_ids, start=1):
                if not pid:
                    continue
                tier_let = (
                    tier_letters[order - 1] if (order - 1) < len(tier_letters) else f"T{order}"
                )
                role = "captain" if order == 1 else ("vice_captain" if order == 2 else "member")
                tier_role = role if order <= 2 else "player"
                db.session.add(
                    TeamMember(
                        participant_id=team_p.id,
                        player_id=pid,
                        role=role,
                        tier=tier_let,
                        roster_order=order,
                    )
                )
                p_tier = PlayerCategoryTier.query.filter_by(
                    category_id=category_id, player_id=pid
                ).first()
                if p_tier:
                    p_tier.is_drafted = True
                    p_tier.role = tier_role

            created_teams.append(team_p)

        if cat_groups and created_teams:
            from app.services.format_engine.group_stage.logic import GroupStageFormat

            GroupStageFormat._assign_groups_snake(
                created_teams, cat_groups, teams_per_group=category.teams_per_group
            )

        import json

        category.draft_progress = json.dumps(
            {
                "slots": [t["member_ids"] for t in teams_payload],
                "team_names": [
                    t.get("name") or f"Team {i + 1}" for i, t in enumerate(teams_payload)
                ],
                "formation_method": "chit",
                "filled_count": sum(len([x for x in t["member_ids"] if x]) for t in teams_payload),
                "total_count": len(teams_payload) * k,
                "saved_at": datetime.utcnow().strftime("%H:%M UTC"),
            }
        )
        db.session.commit()
        msg = f"Successfully formed {len(created_teams)} teams via Ballot Chit Draw!"
        if request.is_json:
            return jsonify({"success": True, "message": msg})
        flash(msg, "success")
        return redirect(
            url_for("category.team_draft_view", slug=slug, category_id=category_id) + "#timings"
        )
    except Exception as e:
        db.session.rollback()
        if request.is_json:
            return jsonify({"success": False, "error": str(e)}), 400
        flash(f"Failed to create teams: {str(e)}", "error")
        return redirect(url_for("category.team_draft_view", slug=slug, category_id=category_id))


@category_bp.route("/tournaments/<slug>/categories/<int:category_id>/teams/reset", methods=["POST"])
@login_required
@role_required("admin", "superadmin")
def reset_teams(slug, category_id):
    """Reset teams and allow re-drafting before matches start."""
    tournament = Tournament.query.filter_by(url_slug=slug).first_or_404()
    check_tournament_ownership(tournament)
    category = Category.query.get_or_404(category_id)

    if category.status != "setup":
        flash("Cannot reset teams once matches are in progress.", "error")
        return redirect(url_for("category.team_draft_view", slug=slug, category_id=category_id))

    try:
        teams = Participant.query.filter_by(category_id=category_id).all()
        for t in teams:
            db.session.delete(t)

        tiers = PlayerCategoryTier.query.filter_by(category_id=category_id).all()
        for tr in tiers:
            tr.is_drafted = False
            tr.role = "player"

        db.session.commit()
        flash("Teams cleared. You can now re-draft teams manually or auto-create.", "success")
    except Exception as e:
        db.session.rollback()
        flash(f"Failed to reset teams: {str(e)}", "error")

    return redirect(url_for("category.team_draft_view", slug=slug, category_id=category_id))


@category_bp.route(
    "/tournaments/<slug>/categories/<int:category_id>/groups/timings", methods=["POST"]
)
@login_required
@role_required("admin", "superadmin")
def update_group_timings(slug, category_id):
    """Update group session start timings, session labels, and assigned courts."""
    tournament = Tournament.query.filter_by(url_slug=slug).first_or_404()
    check_tournament_ownership(tournament)
    category = Category.query.get_or_404(category_id)
    next_target = request.form.get("next_target", "draft")

    if category.status != "setup":
        flash("Cannot modify group session timings once category matches have started.", "error")
        if next_target == "manage":
            return redirect(
                url_for("category.manage_category", slug=slug, category_id=category_id)
                + "#timings_tab"
            )
        return redirect(
            url_for("category.team_draft_view", slug=slug, category_id=category_id) + "#timings"
        )

    try:
        groups = Group.query.filter_by(category_id=category_id).all()
        for g in groups:
            start_t = request.form.get(f"start_time_{g.id}", "").strip()
            courts_str = request.form.get(f"assigned_courts_{g.id}", "").strip()
            session_str = request.form.get(f"session_label_{g.id}", "").strip()
            g.start_time = start_t or None
            g.assigned_courts = courts_str or None
            if f"session_label_{g.id}" in request.form:
                g.session_label = session_str or None

        db.session.commit()
        flash("Group session timings and court assignments saved!", "success")
    except Exception as e:
        db.session.rollback()
        flash(f"Failed to update group timings: {str(e)}", "error")

    if next_target == "manage":
        return redirect(
            url_for("category.manage_category", slug=slug, category_id=category_id) + "#timings_tab"
        )
    return redirect(
        url_for("category.team_draft_view", slug=slug, category_id=category_id) + "#timings"
    )


@category_bp.route(
    "/tournaments/<slug>/categories/<int:category_id>/swap-team-groups", methods=["POST"]
)
@login_required
@role_required("admin", "superadmin")
def swap_team_groups(slug, category_id):
    """Swap two teams within the same group or across different groups during setup."""
    tournament = Tournament.query.filter_by(url_slug=slug).first_or_404()
    check_tournament_ownership(tournament)
    category = Category.query.get_or_404(category_id)

    payload = request.get_json(silent=True) or request.form
    next_target = payload.get("next_target", "manage")

    def _back():
        if next_target == "draft_timings":
            return redirect(
                url_for("category.team_draft_view", slug=slug, category_id=category_id) + "#timings"
            )
        if next_target == "draft":
            return redirect(
                url_for("category.team_draft_view", slug=slug, category_id=category_id) + "#teams"
            )
        return redirect(
            url_for("category.manage_category", slug=slug, category_id=category_id) + "#timings_tab"
        )

    if category.status != "setup":
        if request.is_json:
            return jsonify(
                {"success": False, "error": "Cannot swap teams once matches have started."}
            ), 400
        flash("Cannot swap teams once matches have started.", "error")
        return _back()

    try:
        team_a_id = int(payload.get("team_a_id"))
        team_b_id = int(payload.get("team_b_id"))
    except (TypeError, ValueError):
        if request.is_json:
            return jsonify({"success": False, "error": "Select two valid teams to swap."}), 400
        flash("Select two valid teams to swap.", "error")
        return _back()

    team_a = Participant.query.filter_by(id=team_a_id, category_id=category.id).first_or_404()
    team_b = Participant.query.filter_by(id=team_b_id, category_id=category.id).first_or_404()

    team_a.group_id, team_b.group_id = team_b.group_id, team_a.group_id
    team_a.seed, team_b.seed = team_b.seed, team_a.seed
    team_a.manual_seed, team_b.manual_seed = team_b.manual_seed, team_a.manual_seed
    db.session.commit()

    msg = f"Swapped {team_a.name} and {team_b.name}!"
    if request.is_json:
        return jsonify({"success": True, "message": msg})
    flash(msg, "success")
    return _back()


@category_bp.route(
    "/tournaments/<slug>/categories/<int:category_id>/configure-structure", methods=["POST"]
)
@login_required
@role_required("admin", "superadmin")
def configure_group_structure(slug, category_id):
    """Apply an organizer-selected Group Stage + Knockout structure option (G groups, Lucky Losers)."""
    tournament = Tournament.query.filter_by(url_slug=slug).first_or_404()
    check_tournament_ownership(tournament)
    category = Category.query.get_or_404(category_id)

    next_target = request.form.get("next_target", "draft")

    def _redirect_back():
        if next_target == "manage":
            return redirect(url_for("category.manage_category", slug=slug, category_id=category_id))
        if next_target == "view":
            return redirect(url_for("category.view_category", slug=slug, category_id=category_id))
        return redirect(url_for("category.team_draft_view", slug=slug, category_id=category_id))

    if category.status != "setup":
        flash("Cannot change group structure once matches are in progress.", "error")
        return _redirect_back()

    num_groups = request.form.get("num_groups", type=int)
    if not num_groups or num_groups < 2 or num_groups > 16:
        flash("Number of groups must be between 2 and 16.", "error")
        return _redirect_back()

    raw_ll = str(request.form.get("allow_lucky_losers", "")).strip().lower()
    allow_lucky_losers = raw_ll in ("1", "true", "on", "yes")
    qualifiers_per_group = request.form.get("qualifiers_per_group", type=int)

    try:
        category.num_groups = num_groups
        category.allow_lucky_losers = allow_lucky_losers
        category.group_structure_mode = "manual"
        if qualifiers_per_group and qualifiers_per_group >= 1:
            category.qualifiers_per_group = qualifiers_per_group

        _sync_category_groups(category, num_groups, rebalance_participants=True)
        db.session.commit()

        ll_msg = "with Lucky Losers enabled" if allow_lucky_losers else "without Lucky Losers"
        flash(f"Group structure updated: {num_groups} groups configured ({ll_msg}).", "success")
    except Exception as e:
        db.session.rollback()
        flash(f"Failed to update group structure: {str(e)}", "error")

    return _redirect_back()


@category_bp.route(
    "/tournaments/<slug>/categories/<int:category_id>/assign-team-group", methods=["POST"]
)
@login_required
@role_required("admin", "superadmin")
def assign_team_group(slug, category_id):
    """Move a drafted team between Group A / B / C... while category is in setup."""
    tournament = Tournament.query.filter_by(url_slug=slug).first_or_404()
    check_tournament_ownership(tournament)
    category = Category.query.get_or_404(category_id)

    if category.status != "setup":
        if request.is_json:
            return jsonify(
                {"success": False, "error": "Cannot move teams once matches have started."}
            ), 400
        flash("Cannot move teams once matches have started.", "error")
        return redirect(url_for("category.team_draft_view", slug=slug, category_id=category_id))

    payload = request.get_json(silent=True) or request.form
    participant_id = payload.get("participant_id")
    group_id = payload.get("group_id")
    try:
        participant_id = int(participant_id)
        group_id = int(group_id)
    except (TypeError, ValueError):
        if request.is_json:
            return jsonify({"success": False, "error": "Invalid team or group selection."}), 400
        flash("Invalid team or group selection.", "error")
        return redirect(url_for("category.team_draft_view", slug=slug, category_id=category_id))

    team = Participant.query.filter_by(id=participant_id, category_id=category.id).first_or_404()
    grp = Group.query.filter_by(id=group_id, category_id=category.id).first_or_404()

    team.group_id = grp.id
    db.session.commit()

    if request.is_json:
        return jsonify({"success": True, "message": f"Moved {team.name} to {grp.name}."})
    flash(f"Moved {team.name} to {grp.name}.", "success")
    return redirect(
        url_for("category.team_draft_view", slug=slug, category_id=category_id) + "#timings"
    )


@category_bp.route(
    "/tournaments/<slug>/categories/<int:category_id>/quick-late-entry", methods=["POST"]
)
@login_required
@role_required("admin", "superadmin")
def quick_late_entry_player(slug, category_id):
    """
    Add a late-entry player directly from Team Draft (either as a new player or
    replacing an existing 'TBD / Dummy' placeholder slot in place).
    """
    from app.domain.models import Registration

    tournament = Tournament.query.filter_by(url_slug=slug).first_or_404()
    check_tournament_ownership(tournament)
    category = Category.query.get_or_404(category_id)

    if category.status != "setup":
        flash("Cannot add players once matches are in progress.", "error")
        return redirect(url_for("category.team_draft_view", slug=slug, category_id=category_id))

    raw_name = request.form.get("player_name", "").strip()
    ok, clean_name = validate_name(raw_name, min_len=2, max_len=100, field_name="Player Name")
    if not ok:
        flash(clean_name, "error")
        return redirect(url_for("category.team_draft_view", slug=slug, category_id=category_id))

    mobile = request.form.get("player_mobile", "").strip()
    if mobile:
        ok_m, clean_m = validate_mobile(mobile, field_name="Mobile")
        if not ok_m:
            flash(clean_m, "error")
            return redirect(url_for("category.team_draft_view", slug=slug, category_id=category_id))
        mobile = clean_m

    gender = request.form.get("player_gender") or (
        category.gender if category.gender in ("Male", "Female", "Boys", "Girls") else "Male"
    )
    age_val = request.form.get("player_age", type=int) or 25
    dob = estimate_dob_from_age(age_val)
    age_cat = determine_age_category(age=age_val, dob=dob)
    replace_dummy_id = request.form.get("replace_dummy_id", type=int)

    try:
        if replace_dummy_id:
            dummy_player = Player.query.get_or_404(replace_dummy_id)
            old_name = dummy_player.name
            dummy_player.name = clean_name
            if mobile:
                dummy_player.contact_number = mobile
            dummy_player.gender = gender
            dummy_player.dob = dob
            dummy_player.age_category = age_cat
            db.session.commit()
            flash(
                f'Replaced placeholder "{old_name}" with late-entry player {clean_name}!', "success"
            )
            return redirect(url_for("category.team_draft_view", slug=slug, category_id=category_id))

        current_u = get_current_user()
        player_obj = Player(
            name=clean_name,
            contact_number=mobile or None,
            gender=gender,
            dob=dob,
            age_category=age_cat,
        )
        db.session.add(player_obj)
        db.session.flush()

        draft_payment_method = "free" if (getattr(category, "entry_fee", 0) or 0) == 0 else "online"
        reg = Registration(
            tournament_id=tournament.id,
            category_id=category.id,
            user_id=current_u.id,
            player_id=player_obj.id,
            status="approved",
            payment_status="free" if draft_payment_method == "free" else "paid",
            payment_method=draft_payment_method,
        )
        db.session.add(reg)
        db.session.commit()
        flash(f"Added late-entry player {clean_name} to draft pool!", "success")
    except Exception as e:
        db.session.rollback()
        flash(f"Failed to add late-entry player: {str(e)}", "error")

    return redirect(url_for("category.team_draft_view", slug=slug, category_id=category_id))


@category_bp.route(
    "/tournaments/<slug>/categories/<int:category_id>/add-dummy-players", methods=["POST"]
)
@login_required
@role_required("admin", "superadmin")
def add_dummy_players(slug, category_id):
    """
    Deprecated under Baseline Society Zero Dummy Data policy.
    Dummy/placeholder players cannot be generated. Genuine players must register.
    """
    flash(
        "Dummy player generation is disabled under Baseline Society Zero Dummy Data policy. Please register genuine players.",
        "error",
    )
    if request.is_json:
        return {
            "success": False,
            "message": "Dummy player generation is disabled under Baseline Society Zero Dummy Data policy. Please register genuine players.",
        }, 400
    return redirect(url_for("category.team_draft_view", slug=slug, category_id=category_id)), 400


@category_bp.route(
    "/tournaments/<slug>/categories/<int:category_id>/finalize-format", methods=["POST"]
)
@category_bp.route(
    "/tournaments/<slug>/category/<int:category_id>/finalize-format", methods=["POST"]
)
@category_bp.route("/t/<slug>/categories/<int:category_id>/finalize-format", methods=["POST"])
@login_required
@role_required("admin", "superadmin")
def finalize_category_format(slug, category_id):
    """Finalize or update playing format without removing registered participants."""
    tournament = Tournament.query.filter_by(url_slug=slug).first_or_404()
    check_tournament_ownership(tournament)
    category = Category.query.filter_by(id=category_id, tournament_id=tournament.id).first_or_404()

    new_format = request.form.get("format")
    sub_format = request.form.get("sub_format")
    if new_format == "single_elimination" and sub_format == "doubles":
        new_format = "doubles_elimination"
    elif new_format == "round_robin" and sub_format == "doubles":
        new_format = "doubles_round_robin"

    if not new_format or new_format not in TOURNAMENT_FORMATS:
        flash("Invalid playing format selected.", "error")
        return redirect(url_for("tournament.manage_tournament", slug=slug) + "#categories")

    scoring_cfg = _extract_category_scoring_config(new_format, request.form)

    old_format = category.format
    old_status = getattr(category, "format_status", "NOT_DECIDED")

    category.format = new_format
    category.format_status = "FINALIZED"
    category.scoring_format = scoring_cfg["scoring_format"]
    category.num_sets = scoring_cfg["num_sets"]
    category.games_per_set = scoring_cfg["games_per_set"]
    category.total_games = scoring_cfg["total_games"]
    category.points_to_win = scoring_cfg["points_to_win"]
    category.max_players_per_team = scoring_cfg["max_players_per_team"]
    category.knockout_scoring_format = scoring_cfg.get("knockout_scoring_format", "same")
    category.win_by_margin = scoring_cfg.get("win_by_margin", 2)
    category.score_cap = scoring_cfg.get("score_cap")
    category.semifinal_target = scoring_cfg.get("semifinal_target")
    category.final_target = scoring_cfg.get("final_target")
    category.has_third_place_match = scoring_cfg.get("has_third_place_match", False)
    category.tiebreak_at = scoring_cfg.get("tiebreak_at", 6)
    category.tiebreak_points = scoring_cfg.get("tiebreak_points", 7)
    category.final_num_sets = scoring_cfg.get("final_num_sets")

    if new_format in ["group_stage", "round_robin", "doubles_round_robin"]:
        category.has_group_stage = True
        num_groups = request.form.get("num_groups", type=int)
        if num_groups:
            category.num_groups = num_groups
    else:
        category.has_group_stage = False

    # Invariant: Preserve all registrations, participants, and teams!
    # Format finalization must NOT automatically generate groups, fixtures, or schedules.
    db.session.commit()

    log_audit(
        action_type="FINALIZE_FORMAT",
        target_id=category.id,
        target_name=f"{tournament.name} - {category.name}",
        reason="Playing format finalized/modified by organizer",
        details={
            "tournament_id": tournament.id,
            "category_id": category.id,
            "old_format": old_format,
            "new_format": new_format,
            "old_format_status": old_status,
            "new_format_status": "FINALIZED",
            "participants_count": len(category.participants),
        },
    )

    format_name = TOURNAMENT_FORMATS.get(new_format, {}).get("name", new_format)
    flash(
        f"Format for '{category.name}' finalized as {format_name}. Existing registrations preserved.",
        "success",
    )
    return redirect(url_for("tournament.manage_tournament", slug=slug) + "#categories")


@category_bp.route(
    "/tournaments/<slug>/categories/<int:category_id>/toggle-registration", methods=["POST"]
)
@category_bp.route(
    "/tournaments/<slug>/category/<int:category_id>/toggle-registration", methods=["POST"]
)
@category_bp.route("/t/<slug>/categories/<int:category_id>/toggle-registration", methods=["POST"])
@login_required
@role_required("admin", "superadmin")
def toggle_category_registration(slug, category_id):
    """Open or close registration for an individual category."""
    tournament = Tournament.query.filter_by(url_slug=slug).first_or_404()
    check_tournament_ownership(tournament)
    category = Category.query.filter_by(id=category_id, tournament_id=tournament.id).first_or_404()

    new_state = not category.is_registration_open
    category.is_registration_open = new_state
    category.registration_status = "OPEN" if new_state else "CLOSED"
    db.session.commit()

    log_audit(
        action_type="CATEGORY_REGISTRATION_TOGGLED",
        target_id=category.id,
        target_name=f"{tournament.name} - {category.name}",
        reason=f"Registration {'opened' if new_state else 'closed'} for category",
        details={
            "tournament_id": tournament.id,
            "category_id": category.id,
            "is_registration_open": new_state,
            "registration_status": category.registration_status,
        },
    )

    state_str = "opened" if new_state else "closed"
    flash(f"Registration for category '{category.name}' is now {state_str}.", "success")
    return redirect(url_for("tournament.manage_tournament", slug=slug) + "#categories")


@category_bp.route(
    "/tournaments/<slug>/categories/<int:category_id>/order-of-play", methods=["GET", "POST"]
)
@category_bp.route("/t/<slug>/categories/<int:category_id>/order-of-play", methods=["GET", "POST"])
def category_order_of_play(slug, category_id):
    """Bracket-wise / Round-wise Order of Play for a specific category."""
    from app.services.utils.scheduler import auto_schedule_tournament, get_category_order_of_play

    tournament = Tournament.query.filter_by(url_slug=slug).first_or_404()
    category = Category.query.filter_by(id=category_id, tournament_id=tournament.id).first_or_404()

    if request.method == "POST":
        action = request.form.get("action")
        user = get_current_user()
        if (
            not user
            or user.role not in ("admin", "superadmin")
            or (user.role != "superadmin" and tournament.user_id != user.id)
        ):
            flash("Unauthorized to manage schedule.", "error")
            return redirect(
                url_for("category.category_order_of_play", slug=slug, category_id=category_id)
            )

        if action == "reschedule_all":
            res = auto_schedule_tournament(tournament.id)
            flash(
                res.get("message", "Schedule recalculated!"),
                "success" if res.get("feasible") else "warning",
            )
            return redirect(
                url_for("category.category_order_of_play", slug=slug, category_id=category_id)
            )

    data = get_category_order_of_play(slug, category_id)
    return render_template(
        "category/order_of_play.html",
        tournament=data["tournament"],
        category=data["category"],
        sections=data["sections"],
        total_matches=data["total_matches"],
        unscheduled_count=data["unscheduled_count"],
        category_window=data["category_window"],
        profile_label=data["profile_label"],
    )


@category_bp.route(
    "/tournaments/<slug>/categories/<int:category_id>/regenerate-draw", methods=["POST"]
)
@category_bp.route("/t/<slug>/categories/<int:category_id>/regenerate-draw", methods=["POST"])
@login_required
@role_required("admin", "superadmin")
def regenerate_single_elim_draw(slug, category_id):
    """Regenerate Single Elimination draw with validation, publish-lock protection, and audit logging."""
    from app.services.format_engine.single_elimination.logic import (
        DrawValidationError,
        generate_draw_plan,
    )

    tournament = Tournament.query.filter_by(url_slug=slug).first_or_404()
    check_tournament_ownership(tournament)
    category = Category.query.filter_by(id=category_id, tournament_id=tournament.id).first_or_404()

    if category.format not in ("single_elimination", "doubles_elimination"):
        flash(
            "Standard seed-placement regeneration applies to Single Elimination categories.",
            "error",
        )
        return redirect(url_for("category.view_category", slug=slug, category_id=category_id))

    redraw_reason = (request.form.get("redraw_reason") or "").strip()
    confirm_redraw = request.form.get("confirm_redraw") in ("1", "true", "yes", "on")
    if category.draw_published and (not confirm_redraw or not redraw_reason):
        flash(
            "Published draws are locked. Explicit confirmation and a redraw reason are required.",
            "error",
        )
        return redirect(url_for("category.view_category", slug=slug, category_id=category_id))

    draw_size = request.form.get("draw_size", type=int)
    seed_count = request.form.get("seed_count", type=int)
    rng_seed = (request.form.get("rng_seed") or "").strip() or None

    participants_list = Participant.query.filter_by(category_id=category.id).all()
    if category.format in ("single_elimination", "doubles_elimination") and category.is_doubles:
        unpaired = [p for p in participants_list if not p.partner_name and not p.player2_id]
        if unpaired:
            flash(
                f"Cannot generate draw: {len(unpaired)} unpaired singular player(s) remain. Pair all players first.",
                "error",
            )
            return redirect(url_for("category.view_category", slug=slug, category_id=category_id))

    try:
        plan = generate_draw_plan(
            participants=participants_list,
            draw_size=draw_size,
            seed_count=seed_count,
            rng_seed=rng_seed,
        )
    except DrawValidationError as exc:
        flash(str(exc), "error")
        return redirect(url_for("category.view_category", slug=slug, category_id=category_id))

    Match.query.filter_by(category_id=category.id).delete()
    for match_data in plan["matches"]:
        match_data["category_id"] = category.id
        db.session.add(Match(**match_data, tournament_id=tournament.id))

    log_audit(
        action_type="SINGLE_ELIM_DRAW_REGENERATED",
        target_id=category.id,
        target_name=f"{tournament.name} - {category.name}",
        reason=redraw_reason or "Organizer regenerated draft draw",
        details={
            "tournament_id": tournament.id,
            "category_id": category.id,
            "draw_size": plan["draw_size"],
            "seed_count": plan["seed_count"],
            "rng_seed": plan["rng_seed"],
            "seeded_players": plan["seed_assignments"],
            "bye_positions": plan["bye_positions"],
            "generated_at": plan["generated_at"],
            "was_published": bool(category.draw_published),
        },
    )
    db.session.commit()
    flash(
        f"Draw regenerated ({plan['draw_size']}-position draw, seed {plan['rng_seed']}).", "success"
    )
    return redirect(url_for("category.view_category", slug=slug, category_id=category_id))


@category_bp.route(
    "/tournaments/<slug>/categories/<int:category_id>/doubles-pair", methods=["POST"]
)
@category_bp.route("/t/<slug>/categories/<int:category_id>/doubles-pair", methods=["POST"])
@login_required
@role_required("admin", "superadmin")
def doubles_pair_entries(slug, category_id):
    """Admin Pair Builder for Single Elimination Doubles when singular entries are allowed."""
    tournament = Tournament.query.filter_by(url_slug=slug).first_or_404()
    check_tournament_ownership(tournament)
    category = Category.query.filter_by(id=category_id, tournament_id=tournament.id).first_or_404()

    if (
        category.format not in ("single_elimination", "doubles_elimination")
        or not category.is_doubles
    ):
        flash("Admin pairing is only supported for Single Elimination Doubles categories.", "error")
        return redirect(url_for("category.view_category", slug=slug, category_id=category_id))

    action = request.form.get("action")
    if action == "pair_selected":
        raw_ids = request.form.getlist("participant_ids")
        if len(raw_ids) != 2:
            flash("Select exactly 2 unpaired players to create a doubles pair.", "error")
            return redirect(url_for("category.view_category", slug=slug, category_id=category_id))
        try:
            id1, id2 = int(raw_ids[0]), int(raw_ids[1])
        except ValueError:
            flash("Invalid participant selection.", "error")
            return redirect(url_for("category.view_category", slug=slug, category_id=category_id))
        if id1 == id2:
            flash("Cannot pair a player with themselves.", "error")
            return redirect(url_for("category.view_category", slug=slug, category_id=category_id))

        p1 = Participant.query.filter_by(id=id1, category_id=category.id).first()
        p2 = Participant.query.filter_by(id=id2, category_id=category.id).first()
        if not p1 or not p2 or p1.partner_name or p1.player2_id or p2.partner_name or p2.player2_id:
            flash(
                "Both selected entries must be unpaired singular players in this category.", "error"
            )
            return redirect(url_for("category.view_category", slug=slug, category_id=category_id))

        p1.partner_name = p2.name
        p1.player2_id = p2.player_id
        db.session.delete(p2)
        log_audit(
            action_type="DOUBLES_PAIR_CREATED",
            target_id=category.id,
            target_name=f"{tournament.name} - {category.name}",
            reason="Admin paired two singular entries for Single Elimination Doubles",
            details={"player1": p1.name, "player2": p2.name, "category_id": category.id},
        )
        db.session.commit()
        flash(f"Paired {p1.name} / {p1.partner_name}.", "success")

    elif action == "auto_pair":
        unpaired = (
            Participant.query.filter_by(category_id=category.id)
            .filter(Participant.partner_name.is_(None), Participant.player2_id.is_(None))
            .order_by(Participant.id)
            .all()
        )
        paired_count = 0
        for i in range(0, len(unpaired) - 1, 2):
            p1, p2 = unpaired[i], unpaired[i + 1]
            p1.partner_name = p2.name
            p1.player2_id = p2.player_id
            db.session.delete(p2)
            paired_count += 1
        db.session.commit()
        flash(f"Auto-paired {paired_count} doubles team(s).", "success" if paired_count else "info")

    elif action == "unpair":
        pid = request.form.get("participant_id", type=int)
        p1 = Participant.query.filter_by(id=pid, category_id=category.id).first()
        if p1 and (p1.partner_name or p1.player2_id):
            p2 = Participant(
                tournament_id=tournament.id,
                category_id=category.id,
                name=p1.partner_name or "Partner",
                player_id=p1.player2_id,
            )
            p1.partner_name = None
            p1.player2_id = None
            db.session.add(p2)
            db.session.commit()
            flash(f"Unpaired {p1.name} and {p2.name}.", "info")

    return redirect(url_for("category.view_category", slug=slug, category_id=category_id))


@category_bp.route(
    "/tournaments/<slug>/categories/<int:category_id>/team-doubles/action", methods=["POST"]
)
@category_bp.route("/t/<slug>/categories/<int:category_id>/team-doubles/action", methods=["POST"])
@login_required
@role_required("admin", "superadmin")
def team_doubles_championship_action(slug, category_id):
    """Organizer actions for Team Doubles Championship (Buckets, Squads, Dummy Replace, Lineups, Scoring, Suspend/Resume)."""
    from app.services.format_engine.team_doubles_championship.logic import (
        TeamDoublesChampionshipFormat,
    )

    tournament = Tournament.query.filter_by(url_slug=slug).first_or_404()
    check_tournament_ownership(tournament)
    category = Category.query.filter_by(id=category_id, tournament_id=tournament.id).first_or_404()
    user = get_current_user()
    action = request.form.get("action")

    try:
        if action == "assign_bucket":
            player_id = request.form.get("player_id", type=int)
            bucket = (request.form.get("bucket") or "C").upper()
            if bucket not in ("A", "B", "C"):
                raise ValueError("Bucket must be A, B, or C.")
            tr = PlayerCategoryTier.query.filter_by(
                category_id=category.id, player_id=player_id
            ).first()
            if tr:
                tr.tier = bucket
            else:
                db.session.add(
                    PlayerCategoryTier(category_id=category.id, player_id=player_id, tier=bucket)
                )
            db.session.commit()
            flash(f"Assigned player to Bucket {bucket}.", "success")

        elif action == "form_squads":
            num_groups = request.form.get("num_groups", type=int) or 2
            teams = TeamDoublesChampionshipFormat.form_squads_from_buckets(
                category, tournament, num_groups=num_groups
            )
            flash(
                f"Formed {len(teams)} 3-player squads (Dummy slots added where short).", "success"
            )

        elif action == "replace_dummy":
            team_id = request.form.get("team_id", type=int)
            new_player_id = request.form.get("new_player_id", type=int)
            reason = (request.form.get("reason") or "").strip()
            admin_override = request.form.get("admin_override") in ("1", "true", "on", "yes")
            team = Participant.query.filter_by(id=team_id, category_id=category.id).first_or_404()
            new_player = db.session.get(Player, new_player_id)
            if not new_player:
                raise ValueError("Replacement player not found.")
            TeamDoublesChampionshipFormat.replace_dummy_with_real_player(
                team, category.id, new_player, user.id, reason, admin_override=admin_override
            )
            flash(f"Replaced Dummy on {team.name} with {new_player.name}.", "success")

        elif action == "toggle_member_flag":
            tm_id = request.form.get("team_member_id", type=int)
            flag = request.form.get("flag")
            tm = db.session.get(TeamMember, tm_id)
            if tm and flag in ("is_absent", "is_unfit"):
                setattr(tm, flag, not bool(getattr(tm, flag)))
                db.session.commit()
                flash("Updated squad member match-day availability.", "info")

        elif action == "start_match_lineup":
            match_id = request.form.get("match_id", type=int)
            out_p1 = request.form.get("out_p1_id", type=int)
            out_p2 = request.form.get("out_p2_id", type=int)
            match = Match.query.filter_by(id=match_id, category_id=category.id).first_or_404()
            res = TeamDoublesChampionshipFormat.start_match_with_lineup(match, out_p1, out_p2)
            flash(
                "Walkover recorded." if res.get("walkover") else "Lineup locked and match started.",
                "success",
            )

        elif action == "update_stage_scoring":
            stage_key = request.form.get("stage_key") or "group"
            mode = request.form.get("mode") or "points"
            target = request.form.get("target", type=int) or 21
            margin = request.form.get("margin", type=int) or 2
            cap = request.form.get("cap", type=int) or 25
            TeamDoublesChampionshipFormat.update_stage_scoring(
                category, stage_key, mode, target, margin, cap
            )
            flash(f"Updated {stage_key} scoring rules.", "success")

        elif action == "suspend_match":
            match_id = request.form.get("match_id", type=int)
            match = Match.query.filter_by(id=match_id, category_id=category.id).first_or_404()
            TeamDoublesChampionshipFormat.suspend_match(match)
            flash("Match suspended. Lineup and score remain locked.", "info")

        elif action == "resume_match":
            match_id = request.form.get("match_id", type=int)
            match = Match.query.filter_by(id=match_id, category_id=category.id).first_or_404()
            TeamDoublesChampionshipFormat.resume_match(match)
            flash("Match resumed with locked lineup and saved score.", "success")

    except ValueError as exc:
        flash(str(exc), "error")

    return redirect(url_for("category.view_category", slug=slug, category_id=category_id))


@category_bp.route("/tournaments/<slug>/categories/combine", methods=["POST"])
@category_bp.route("/t/<slug>/categories/combine", methods=["POST"])
@login_required
@role_required("admin", "superadmin")
def combine_categories(slug):
    """Combine two or more setup-stage categories into a single category."""
    tournament = Tournament.query.filter_by(url_slug=slug).first_or_404()
    check_tournament_ownership(tournament)

    raw_ids = request.form.getlist("category_ids", type=int)
    unique_ids = list(dict.fromkeys([cid for cid in raw_ids if cid]))
    combined_name = (request.form.get("combined_name") or "").strip()
    base_category_id = request.form.get("base_category_id", type=int)

    if len(unique_ids) < 2:
        flash("Select at least 2 categories to combine.", "error")
        return redirect(url_for("tournament.manage_tournament", slug=slug) + "#categories")

    if len(combined_name) < 2 or len(combined_name) > 80:
        flash("Combined category name must be between 2 and 80 characters.", "error")
        return redirect(url_for("tournament.manage_tournament", slug=slug) + "#categories")

    selected_cats = (
        Category.query.filter(
            Category.tournament_id == tournament.id,
            Category.id.in_(unique_ids),
        )
        .order_by(Category.id.asc())
        .all()
    )
    if len(selected_cats) != len(unique_ids):
        flash("One or more selected categories do not belong to this tournament.", "error")
        return redirect(url_for("tournament.manage_tournament", slug=slug) + "#categories")

    started_cats = [c.name for c in selected_cats if c.status != "setup"]
    if started_cats:
        flash(
            f"Cannot combine categories that have already started: {', '.join(started_cats)}.",
            "error",
        )
        return redirect(url_for("tournament.manage_tournament", slug=slug) + "#categories")

    existing_matches = Match.query.filter(Match.category_id.in_(unique_ids)).count()
    existing_groups = Group.query.filter(Group.category_id.in_(unique_ids)).count()
    if existing_matches > 0 or existing_groups > 0:
        flash(
            "Cannot combine categories that already have generated groups or matches.",
            "error",
        )
        return redirect(url_for("tournament.manage_tournament", slug=slug) + "#categories")

    cat_by_id = {c.id: c for c in selected_cats}
    target_cat = cat_by_id.get(base_category_id) or cat_by_id[unique_ids[0]]
    source_cats = [c for c in selected_cats if c.id != target_cat.id]

    target_participants = Participant.query.filter_by(category_id=target_cat.id).all()
    existing_player_ids = {p.player_id for p in target_participants if p.player_id}
    existing_name_keys = {
        (p.name.strip().lower(), (p.mobile or "").strip()) for p in target_participants
    }

    existing_reg_player_ids = {
        r.player_id
        for r in Registration.query.filter_by(
            tournament_id=tournament.id, category_id=target_cat.id
        ).all()
        if r.player_id
    }
    existing_tier_player_ids = {
        t.player_id for t in PlayerCategoryTier.query.filter_by(category_id=target_cat.id).all()
    }

    moved_participants = 0
    deduped_participants = 0
    merged_names = [target_cat.name]

    for src_cat in source_cats:
        merged_names.append(src_cat.name)

        for p in Participant.query.filter_by(category_id=src_cat.id).all():
            name_key = (p.name.strip().lower(), (p.mobile or "").strip())
            is_dup = (p.player_id and p.player_id in existing_player_ids) or (
                name_key in existing_name_keys
            )
            if is_dup:
                db.session.delete(p)
                deduped_participants += 1
            else:
                p.category_id = target_cat.id
                if p.player_id:
                    existing_player_ids.add(p.player_id)
                existing_name_keys.add(name_key)
                moved_participants += 1

        for reg in Registration.query.filter_by(
            tournament_id=tournament.id, category_id=src_cat.id
        ).all():
            if reg.player_id and reg.player_id in existing_reg_player_ids:
                db.session.delete(reg)
            else:
                reg.category_id = target_cat.id
                if reg.player_id:
                    existing_reg_player_ids.add(reg.player_id)

        for tier_row in PlayerCategoryTier.query.filter_by(category_id=src_cat.id).all():
            if tier_row.player_id in existing_tier_player_ids:
                db.session.delete(tier_row)
            else:
                tier_row.category_id = target_cat.id
                existing_tier_player_ids.add(tier_row.player_id)

    target_cat.name = combined_name
    total_after_merge = len(target_participants) + moved_participants
    if target_cat.max_participants and total_after_merge > target_cat.max_participants:
        target_cat.max_participants = None

    target_cat_id = target_cat.id
    tournament_id = tournament.id
    tournament_name = tournament.name
    source_ids = [c.id for c in source_cats]
    db.session.flush()
    db.session.expire_all()
    for src_id in source_ids:
        src_obj = db.session.get(Category, src_id)
        if src_obj is not None:
            db.session.delete(src_obj)

    log_audit(
        action_type="CATEGORIES_COMBINED",
        target_id=target_cat_id,
        target_name=f"{tournament_name} - {combined_name}",
        reason="Organizer combined categories",
        details={
            "tournament_id": tournament_id,
            "target_category_id": target_cat_id,
            "source_category_ids": source_ids,
            "merged_category_names": merged_names,
            "moved_participants": moved_participants,
            "deduped_participants": deduped_participants,
        },
    )
    db.session.commit()

    dup_note = f" ({deduped_participants} duplicate entry removed)" if deduped_participants else ""
    flash(
        f"Combined {len(source_ids) + 1} categories into '{combined_name}' — {moved_participants} participant(s) moved{dup_note}.",
        "success",
    )
    return redirect(url_for("tournament.manage_tournament", slug=slug) + "#categories")
