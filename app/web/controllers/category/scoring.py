"""Category match reporting, team lineup allotment, tie progress, and grid scoring routes."""

from app.services.utils.time_utils import now_utc
from flask import flash, jsonify, redirect, request, url_for

from app.core.security import (
    check_court_pin_match_scope,
    check_fixture_lineup_access,
    check_tournament_access,
    check_tournament_ownership,
    get_court_pin_session,
    get_current_user,
    login_required,
    role_required,
)
from app.domain.models import (
    Category,
    Match,
    Tournament,
    TournamentStaff,
    db,
)
from app.services.format_engine import get_format
from app.services.rbac_service import check_scoring_conflict_of_interest, is_team_captain
from app.services.tennis_logic import validate_and_format_score


from app.web.controllers.category import category_bp
from app.web.controllers.category.helpers import (
    check_category_auto_completion,
    get_safe_return_url,
    sync_knockout_advancement,
)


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

    if getattr(match.participant1, "withdrawal_status", None) or getattr(
        match.participant2, "withdrawal_status", None
    ):
        flash(
            "Scoring is disabled for matches involving a withdrawn, retired, or walkover participant.",
            "error",
        )
        return redirect(get_safe_return_url(url_for("category.view_category", slug=slug, category_id=category_id)))

    # 1. Anti-Conflict of Interest & Court PIN Scope Check
    current_u = get_current_user()
    pin_data = get_court_pin_session(tournament)
    if pin_data and (
        not current_u
        or (
            current_u.role != "superadmin"
            and tournament.user_id != current_u.id
            and not TournamentStaff.query.filter_by(
                tournament_id=tournament.id, user_id=current_u.id
            ).first()
        )
    ):
        pin_staff = db.session.get(TournamentStaff, pin_data.get("staff_id"))
        if not check_court_pin_match_scope(match, pin_staff):
            flash("Forbidden: Your Court PIN is restricted to its assigned court.", "error")
            return redirect(get_safe_return_url(url_for("category.view_category", slug=slug, category_id=category_id)))

    try:
        check_scoring_conflict_of_interest(match, current_u)
    except PermissionError as pe:
        flash(str(pe), "error")
        return redirect(get_safe_return_url(url_for("category.view_category", slug=slug, category_id=category_id)))

    # 2. Optimistic Concurrency Locking Check (atomic conditional update)
    client_lock_version = request.form.get("lock_version", type=int)
    if client_lock_version is None:
        flash("Missing match lock_version. Please refresh the page and try again.", "warning")
        return redirect(get_safe_return_url(url_for("category.view_category", slug=slug, category_id=category_id)))

    updated_rows = (
        Match.query.filter(Match.id == match.id, Match.lock_version == client_lock_version)
        .update({"lock_version": client_lock_version + 1}, synchronize_session=False)
    )
    if updated_rows == 0:
        db.session.rollback()
        flash(
            "Conflict detected: This match was recently updated by another official. Please review the updated score.",
            "warning",
        )
        return redirect(get_safe_return_url(url_for("category.view_category", slug=slug, category_id=category_id)))
    db.session.refresh(match)

    if category.status == "upcoming":
        category.status = "in_progress"
        category.started_at = now_utc()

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
        is_tdc_points_rubber = bool(
            category
            and category.format == "team_doubles_championship"
            and scoring_format == "points"
        )
        if not is_tdc_points_rubber and (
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
            and category.format in ["round_robin", "doubles_round_robin", "team_doubles_championship"]
            and scoring_format not in ("games", "traditional_sets")
        ):
            from app.services.tennis_logic import validate_points_score

            if scoring_format == "points" or (
                category and category.format == "team_doubles_championship"
            ):
                p1_raw = request.form.get("points_p1")
                p2_raw = request.form.get("points_p2")
            else:
                p1_raw = request.form.get("set1_p1")
                p2_raw = request.form.get("set1_p2")

            win_by_margin = getattr(match, "win_by_margin", None) or getattr(category, "win_by_margin", None) or 1
            if (
                category
                and category.format in ("round_robin", "doubles_round_robin")
                and points_to_win == 11
            ):
                win_by_margin = 1
            score_cap = getattr(match, "score_cap", None) or getattr(category, "score_cap", None)
            if category and category.format == "team_doubles_championship":
                from app.services.format_engine.team_doubles_championship.logic import (
                    TeamDoublesChampionshipFormat,
                )

                stage_cfg = TeamDoublesChampionshipFormat.get_stage_scoring(category)
                stage_key = "group"
                if match.match_stage in ("semifinal", "final"):
                    stage_key = match.match_stage
                elif match.match_type == "knockout":
                    stage_key = "final" if match.round and match.round >= 2 else "semifinal"
                sc = stage_cfg.get(stage_key, stage_cfg.get("group", {}))
                points_to_win = sc.get("target", 21)
                win_by_margin = sc.get("margin", 2)
                score_cap = sc.get("cap", 25)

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
                win_by_margin=win_by_margin,
                score_cap=score_cap,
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
                scoring_format=scoring_format,
            )

        match.score1 = score1
        match.score2 = score2

        if is_live_update:
            match.status = "in_progress"
            db.session.commit()
            flash("Live score updated successfully.", "success")
            parent_fixture = (
                db.session.get(Match, match.parent_match_id) if match.parent_match_id else None
            )
            fallback_kwargs = {"slug": slug, "category_id": category.id}
            anchor = ""
            if parent_fixture and parent_fixture.match_type == "knockout":
                if category.has_group_stage or category.format == "group_stage":
                    fallback_kwargs["tab"] = "knockout"
                anchor = f"#fixture-{parent_fixture.id}"
            return redirect(
                get_safe_return_url(url_for("category.view_category", **fallback_kwargs) + anchor)
            )

        fmt = get_format(category.format)
        if (
            is_score_correction
            and old_state
            and old_state.get("winner_id") != winner_id
            and fmt
            and hasattr(fmt, "has_completed_downstream_matches")
            and fmt.has_completed_downstream_matches(match, category, winner_id)
            and not request.form.get("confirm_downstream_reset")
        ):
            db.session.rollback()
            flash(
                "Confirmation required: Changing the winner of this match will reset completed downstream matches.",
                "warning",
            )
            return redirect(
                get_safe_return_url(url_for("category.view_category", slug=slug, category_id=category_id))
            )

        match.winner_id = winner_id
        match.status = "completed"
        completed_dt = now_utc()
        match.completed_at = completed_dt
        match.actual_end_time = completed_dt.replace(tzinfo=None)
        if getattr(match, "actual_start_time", None):
            start_naive = match.actual_start_time.replace(tzinfo=None)
            match.actual_duration_minutes = max(
                int((match.actual_end_time - start_naive).total_seconds() // 60), 0
            )

        from app.services.leaderboard import update_live_player_stats

        if not is_score_correction:
            update_live_player_stats(match, commit=False)
        elif old_state and old_state.get("winner_id") and old_state["winner_id"] != winner_id:
            from app.domain.models import Participant, Player

            prev_w = old_state["winner_id"]
            for part_id, won_delta, lost_delta in ((prev_w, -1, 1), (winner_id, 1, -1)):
                part = db.session.get(Participant, part_id)
                if not part:
                    continue
                for pid in (part.player_id, part.player2_id):
                    if pid:
                        pl = db.session.get(Player, pid)
                        if pl:
                            pl.matches_won = max(0, (pl.matches_won or 0) + won_delta)
                            pl.matches_lost = max(0, (pl.matches_lost or 0) + lost_delta)

        if fmt:
            fmt.advance_match(match, category, winner_id)
            sync_knockout_advancement(category)
            if category.status == "completed":
                fmt.calculate_final_rankings(category)

        # Auto-completion removed. Admin must click Finish Tournament.

        db.session.commit()

        # If OOP auto-scheduling is active and downstream TBD knockout matches now have both players, schedule them
        try:
            from app.services.scheduling.progression import should_auto_schedule_order_of_play

            if should_auto_schedule_order_of_play(tournament):
                has_unscheduled_decided = (
                    Match.query.filter_by(
                        tournament_id=tournament.id,
                        match_type="knockout",
                        parent_match_id=None,
                    )
                    .filter(
                        Match.status == "pending",
                        Match.scheduled_time.is_(None),
                        Match.participant1_id.isnot(None),
                        Match.participant2_id.isnot(None),
                    )
                    .first()
                )
                if has_unscheduled_decided:
                    from app.services.utils.scheduler import auto_schedule_tournament

                    auto_schedule_tournament(tournament.id, skip_tbd=True)
        except Exception:
            pass

        # Recalculate group/round-robin stats
        if category.format in [
            "group_stage",
            "round_robin",
            "doubles_round_robin",
            "team_doubles_championship",
        ]:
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

    return redirect(get_safe_return_url(url_for("category.view_category", slug=slug, category_id=category_id)))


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
        return redirect(get_safe_return_url(url_for("category.view_category", slug=slug, category_id=category_id)))

    fixture_redirect_kwargs = {"slug": slug, "category_id": category_id}
    if fixture.match_type == "knockout" and (
        category.has_group_stage or category.format == "group_stage"
    ):
        fixture_redirect_kwargs["tab"] = "knockout"
    fixture_redirect_url = (
        url_for("category.view_category", **fixture_redirect_kwargs) + f"#fixture-{fixture.id}"
    )

    user = get_current_user()
    try:
        check_fixture_lineup_access(fixture, user)
    except PermissionError as pe:
        flash(str(pe), "error")
        return redirect(fixture_redirect_url)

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

    # P0 Lineup Validation: no incomplete doubles pairs, no self-pairing, no player reuse across rubbers
    for side_idx, can_edit_side in ((1, can_edit_p1), (2, can_edit_p2)):
        if not can_edit_side:
            continue
        side_players = []
        for sub_m in sub_matches:
            is_singles_r = str(sub_m.rubber_type or "").startswith("singles")
            p_a = sub_m.p1_player1_id if side_idx == 1 else sub_m.p2_player1_id
            p_b = sub_m.p1_player2_id if side_idx == 1 else sub_m.p2_player2_id
            if not is_singles_r:
                if (p_a is None) ^ (p_b is None):
                    db.session.rollback()
                    flash(
                        "Incomplete doubles pair: select both players for each doubles rubber.",
                        "error",
                    )
                    return redirect(fixture_redirect_url)
                if p_a is not None and p_a == p_b:
                    db.session.rollback()
                    flash("A player cannot be paired with themselves in doubles.", "error")
                    return redirect(fixture_redirect_url)
            for pid in (p_a, p_b) if not is_singles_r else (p_a,):
                if pid is not None:
                    if pid in side_players:
                        db.session.rollback()
                        flash(
                            "A player cannot play multiple rubbers in the same team tie.", "error"
                        )
                        return redirect(fixture_redirect_url)
                    side_players.append(pid)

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

    return redirect(get_safe_return_url(fixture_redirect_url))


@category_bp.route(
    "/t/<slug>/categories/<int:category_id>/fixtures/<int:fixture_id>/direct_tie_score",
    methods=["POST"],
)
@category_bp.route(
    "/tournaments/<slug>/categories/<int:category_id>/fixtures/<int:fixture_id>/direct_tie_score",
    methods=["POST"],
)
@login_required
def direct_tie_score(slug, category_id, fixture_id):
    """Directly record the overall tie score and winner for a knockout team tie."""
    tournament = Tournament.query.filter_by(url_slug=slug).first_or_404()
    category = Category.query.get_or_404(category_id)
    fixture = Match.query.get_or_404(fixture_id)

    if (
        fixture.tournament_id != tournament.id
        or fixture.category_id != category.id
        or fixture.parent_match_id is not None
    ):
        flash("Invalid tie fixture.", "error")
        return redirect(
            get_safe_return_url(url_for("category.view_category", slug=slug, category_id=category_id))
        )

    check_tournament_access(tournament, min_role="scorer")

    if not fixture.participant1_id or not fixture.participant2_id:
        flash("Both teams must be assigned before entering a tie score.", "error")
        return redirect(
            get_safe_return_url(
                url_for("category.view_category", slug=slug, category_id=category_id, tab="knockout")
                + f"#fixture-{fixture.id}"
            )
        )

    score1_raw = (request.form.get("score1") or "").strip()
    score2_raw = (request.form.get("score2") or "").strip()
    winner_id = request.form.get("winner_id", type=int)
    outcome_type = (request.form.get("outcome_type") or "normal").strip().lower()

    if outcome_type == "walkover":
        if winner_id not in (fixture.participant1_id, fixture.participant2_id):
            flash("Please select the winning team for a walkover.", "error")
            return redirect(
                get_safe_return_url(
                    url_for(
                        "category.view_category", slug=slug, category_id=category_id, tab="knockout"
                    )
                    + f"#fixture-{fixture.id}"
                )
            )
        score1_raw = score1_raw or ("W/O" if winner_id == fixture.participant1_id else "0")
        score2_raw = score2_raw or ("0" if winner_id == fixture.participant1_id else "W/O")
    else:
        if score1_raw == "" or score2_raw == "":
            flash("Please enter scores for both teams.", "error")
            return redirect(
                get_safe_return_url(
                    url_for(
                        "category.view_category", slug=slug, category_id=category_id, tab="knockout"
                    )
                    + f"#fixture-{fixture.id}"
                )
            )
        if not winner_id and score1_raw.isdigit() and score2_raw.isdigit():
            s1_int, s2_int = int(score1_raw), int(score2_raw)
            if s1_int > s2_int:
                winner_id = fixture.participant1_id
            elif s2_int > s1_int:
                winner_id = fixture.participant2_id

        if winner_id not in (fixture.participant1_id, fixture.participant2_id):
            flash("Please select the winning team for this tie.", "error")
            return redirect(
                get_safe_return_url(
                    url_for(
                        "category.view_category", slug=slug, category_id=category_id, tab="knockout"
                    )
                    + f"#fixture-{fixture.id}"
                )
            )

    try:
        fixture.score1 = score1_raw
        fixture.score2 = score2_raw
        fixture.winner_id = winner_id
        fixture.status = "completed"
        fixture.completed_at = now_utc()
        db.session.commit()

        fmt = get_format(category.format)
        if fmt:
            fmt.advance_match(fixture, category, winner_id)
            sync_knockout_advancement(category)
            if category.status == "completed":
                fmt.calculate_final_rankings(category)
        db.session.commit()

        flash("Knockout tie score saved and winner advanced!", "success")
    except Exception as e:
        db.session.rollback()
        flash(f"Failed to save tie score: {str(e)}", "error")

    fallback_kwargs = {"slug": slug, "category_id": category_id}
    if fixture.match_type == "knockout" and (
        category.has_group_stage or category.format == "group_stage"
    ):
        fallback_kwargs["tab"] = "knockout"
    return redirect(
        get_safe_return_url(
            url_for("category.view_category", **fallback_kwargs) + f"#fixture-{fixture.id}"
        )
    )


@category_bp.route(
    "/t/<slug>/categories/<int:category_id>/ties/<int:fixture_id>/save-score-progress",
    methods=["POST"],
)
@category_bp.route(
    "/tournaments/<slug>/categories/<int:category_id>/ties/<int:fixture_id>/save-score-progress",
    methods=["POST"],
)
def save_tie_score_progress(slug, category_id, fixture_id):
    """
    Save partial or complete rubber scores for an entire team tie in one action,
    automatically deciding rubber winners and overall tie winner when clinch target is reached.
    """
    from app.services.format_engine.group_stage.logic import GroupStageFormat
    from app.services.leaderboard import recalculate_all_group_stats, update_live_player_stats
    from app.services.tennis_logic import calculate_team_fixture_status, validate_team_rubber_score

    tournament = Tournament.query.filter_by(url_slug=slug).first_or_404()
    check_tournament_access(tournament, min_role="scorer")
    category = Category.query.get_or_404(category_id)
    fixture = Match.query.get_or_404(fixture_id)

    if fixture.tournament_id != tournament.id or fixture.category_id != category.id:
        if request.is_json:
            return jsonify({"success": False, "error": "Invalid fixture or category."}), 400
        flash("Invalid fixture or category.", "error")
        return redirect(get_safe_return_url(url_for("category.view_category", slug=slug, category_id=category_id)))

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

    is_tdc = category.format == "team_doubles_championship"
    tdc_target, tdc_margin, tdc_cap = 21, 2, 25
    if is_tdc:
        from app.services.format_engine.team_doubles_championship.logic import (
            TeamDoublesChampionshipFormat,
        )

        stage_cfg = TeamDoublesChampionshipFormat.get_stage_scoring(category)
        stage_key = "group"
        if fixture.match_stage in ("semifinal", "final"):
            stage_key = fixture.match_stage
        elif fixture.match_type == "knockout":
            stage_key = "final" if fixture.round and fixture.round >= 2 else "semifinal"
        sc = stage_cfg.get(stage_key, stage_cfg.get("group", {}))
        tdc_target = sc.get("target", 21)
        tdc_margin = sc.get("margin", 2)
        tdc_cap = sc.get("cap", 25)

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

            if is_tdc:
                from app.services.tennis_logic import validate_points_score

                hi = max(g1, g2)
                lo = min(g1, g2)
                is_complete_candidate = (
                    g1 != g2
                    and hi >= tdc_target
                    and ((hi - lo) >= tdc_margin or (tdc_cap and hi >= tdc_cap))
                )
                cand_winner_id = (
                    (rubber.participant1_id if g1 > g2 else rubber.participant2_id)
                    if is_complete_candidate
                    else None
                )
                s1_fmt, s2_fmt, w_id = validate_points_score(
                    winner_id=cand_winner_id,
                    p1_id=rubber.participant1_id,
                    p2_id=rubber.participant2_id,
                    p1_score_raw=raw_s1,
                    p2_score_raw=raw_s2,
                    points_to_win=tdc_target,
                    is_live_update=not is_complete_candidate,
                    win_by_margin=tdc_margin,
                    score_cap=tdc_cap,
                )
                rubber.score1 = s1_fmt
                rubber.score2 = s2_fmt
                if is_complete_candidate and w_id:
                    rubber.winner_id = w_id
                    rubber.status = "completed"
                    rubber.completed_at = now_utc()
                    db.session.flush()
                    update_live_player_stats(rubber)
                    TeamDoublesChampionshipFormat.advance_match(rubber, category, w_id)
                else:
                    rubber.winner_id = None
                    rubber.status = "in_progress"
                    rubber.completed_at = None
                updated_count += 1
                continue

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
                rubber.completed_at = now_utc()
                db.session.flush()
                update_live_player_stats(rubber)
            else:
                rubber.winner_id = None
                rubber.status = "in_progress"
                rubber.completed_at = None

            updated_count += 1

        if updated_count == 0:
            raise ValueError("Enter at least one rubber score before saving progress.")

        if not is_tdc:
            status_res = calculate_team_fixture_status(
                fixture.sub_matches, total_games=total_games_t
            )
            fixture.score1 = status_res["summary_score1"]
            fixture.score2 = status_res["summary_score2"]

            if status_res["is_decided"]:
                fixture.status = "completed"
                fixture.winner_id = (
                    fixture.participant1_id
                    if status_res["winner_indicator"] == 1
                    else fixture.participant2_id
                )
                fixture.completed_at = now_utc()
                if fixture.match_type == "knockout":
                    GroupStageFormat.advance_match(fixture, category, fixture.winner_id)
            else:
                fixture.status = "in_progress"
                fixture.winner_id = None
                fixture.completed_at = None
        elif fixture.status == "pending":
            fixture.status = "in_progress"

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

    tie_redirect_kwargs = {"slug": slug, "category_id": category_id}
    if fixture.match_type == "knockout" and (
        category.has_group_stage or category.format == "group_stage"
    ):
        tie_redirect_kwargs["tab"] = "knockout"
    return redirect(
        get_safe_return_url(
            url_for("category.view_category", **tie_redirect_kwargs) + f"#fixture-{fixture.id}"
        )
    )


@category_bp.route("/tournaments/<slug>/categories/<int:category_id>/update_grid", methods=["POST"])
@login_required
@role_required("organizer", "admin", "superadmin")
def update_grid_scores(slug, category_id):
    tournament = Tournament.query.filter_by(url_slug=slug).first_or_404()
    check_tournament_ownership(tournament)
    category = Category.query.get_or_404(category_id)

    if category.status == "upcoming":
        category.status = "in_progress"
        category.started_at = now_utc()
        # Will commit at the end

    from app.domain.models import Match

    # Process form data
    # Expected format: match_{id}_p1, match_{id}_p2
    walkover_tokens = {"w/o", "wo", "walkover"}
    match_updates = {}
    for key, value in request.form.items():
        if key.startswith("match_"):
            parts = key.split("_")
            if len(parts) == 3 and parts[2] in ("p1", "p2"):
                try:
                    match_id = int(parts[1])
                except ValueError:
                    continue
                player_idx = parts[2]

                if match_id not in match_updates:
                    match_updates[match_id] = {}

                val_str = str(value or "").strip()
                match_updates[match_id][f"raw_{player_idx}"] = val_str
                if val_str == "":
                    match_updates[match_id][player_idx] = None
                    continue

                if val_str.lower() in walkover_tokens:
                    continue

                try:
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
                except ValueError:
                    continue

    def _complete_grid_match(match_obj):
        if match_obj.status != "completed":
            match_obj.status = "completed"
            completed_dt = now_utc()
            match_obj.completed_at = completed_dt
            match_obj.actual_end_time = completed_dt.replace(tzinfo=None)
            if getattr(match_obj, "actual_start_time", None):
                start_naive = match_obj.actual_start_time.replace(tzinfo=None)
                match_obj.actual_duration_minutes = max(
                    int((match_obj.actual_end_time - start_naive).total_seconds() // 60), 0
                )

    # Update matches
    action_type = (request.form.get("action_type") or "complete_match").strip().lower()
    is_live_mode = action_type == "live_score"
    updated_count = 0
    tied_errors = []
    for match_id, scores in match_updates.items():
        match = db.session.get(Match, match_id)
        if not match or match.category_id != category.id:
            continue
        if getattr(match.participant1, "withdrawal_status", None) or getattr(
            match.participant2, "withdrawal_status", None
        ):
            continue

        raw_p1 = scores.get("raw_p1", "")
        raw_p2 = scores.get("raw_p2", "")
        existing_s1 = str(getattr(match, "score1", "") or "").strip()
        existing_s2 = str(getattr(match, "score2", "") or "").strip()

        # Preserve already-completed non-numeric matches (e.g. W/O, RET, multi-set) when unchanged
        if match.status == "completed" and (raw_p1, raw_p2) == (existing_s1, existing_s2):
            if raw_p1.lower() in walkover_tokens or raw_p2.lower() in walkover_tokens:
                continue
            if scores.get("p1") is None and scores.get("p2") is None and (raw_p1 or raw_p2):
                continue

        p1_is_wo = raw_p1.lower() in walkover_tokens
        p2_is_wo = raw_p2.lower() in walkover_tokens
        if (p1_is_wo ^ p2_is_wo) and not is_live_mode:
            # Typing W/O in a player's cell means that player gave the walkover (opponent wins)
            if p1_is_wo:
                match.winner_id = match.participant2_id
                match.score1 = ""
                match.score2 = "W/O"
            else:
                match.winner_id = match.participant1_id
                match.score1 = "W/O"
                match.score2 = ""
            _complete_grid_match(match)
            updated_count += 1
            continue

        score1 = scores.get("p1")
        score2 = scores.get("p2")

        # Only update if both scores are provided, or if they were previously completed and now being updated
        if score1 is not None and score2 is not None:
            if is_live_mode:
                match.score1 = str(score1)
                match.score2 = str(score2)
                if match.status != "completed":
                    match.status = "in_progress"
                    match.winner_id = None
                    updated_count += 1
                continue

            # Determine winner based on scores
            if score1 > score2:
                winner_id = match.participant1_id
            elif score2 > score1:
                winner_id = match.participant2_id
            else:
                p1_name = match.participant1.name if match.participant1 else "Player 1"
                p2_name = match.participant2.name if match.participant2 else "Player 2"
                tied_errors.append(f"{p1_name} vs {p2_name} ({score1}-{score2})")
                continue

            match.score1 = str(score1)
            match.score2 = str(score2)
            match.winner_id = winner_id
            _complete_grid_match(match)
            updated_count += 1
        elif raw_p1 == "" and raw_p2 == "":
            # If scores are cleared, revert match to pending
            if match.status in ("completed", "in_progress"):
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
        category.completed_at = now_utc()
        if category.format in ["round_robin", "doubles_round_robin"]:
            from app.domain.models import Group
            from app.services.leaderboard import calculate_combined_round_robin_standings

            if (
                not category.qualifiers_per_group
                or category.qualifiers_per_group == 0
                or Group.query.filter_by(category_id=category.id).count() <= 1
            ):
                calculate_combined_round_robin_standings(category.id)
        db.session.commit()
        from app.services.leaderboard import assign_leaderboard_points

        assign_leaderboard_points(category)

    if tied_errors:
        flash(
            f"Could not complete tied match(es): {', '.join(tied_errors)}. Scores cannot be tied.",
            "error",
        )
    if updated_count > 0 or not tied_errors:
        flash(f"Successfully updated {updated_count} matches.", "success")
    return redirect(get_safe_return_url(url_for("category.view_category", slug=slug, category_id=category_id)))


# =========================================================================
# PARTICIPANT WITHDRAWAL / WALKOVER / RETIREMENT (WHOLE CATEGORY/GROUP)
# =========================================================================


@category_bp.route(
    "/tournaments/<slug>/categories/<int:category_id>/participants/<int:participant_id>/withdrawal",
    methods=["POST"],
)
@login_required
def set_participant_withdrawal_status(slug, category_id, participant_id):
    """Mark a participant as walkover/retired/withdrawal (or restore active) across a Round Robin / Group Stage category."""
    from app.domain.models import Group, Participant

    tournament = Tournament.query.filter_by(url_slug=slug).first_or_404()
    check_tournament_access(tournament, min_role="scorer")
    category = Category.query.get_or_404(category_id)
    participant = Participant.query.get_or_404(participant_id)
    if participant.category_id != category.id:
        flash("Participant does not belong to this category.", "error")
        return redirect(get_safe_return_url(url_for("category.view_category", slug=slug, category_id=category_id)))

    raw_status = (request.form.get("withdrawal_status") or "").strip().lower()
    allowed = {"walkover", "retired", "withdrawal", "active", ""}
    if raw_status not in allowed:
        flash("Invalid participant status.", "error")
        return redirect(get_safe_return_url(url_for("category.view_category", slug=slug, category_id=category_id)))

    participant.withdrawal_status = None if raw_status in ("active", "") else raw_status
    db.session.commit()

    if category.has_group_stage:
        from app.services.leaderboard import recalculate_all_group_stats

        recalculate_all_group_stats(category.id)
    if category.format in ("round_robin", "doubles_round_robin"):
        from app.services.leaderboard import calculate_combined_round_robin_standings

        calculate_combined_round_robin_standings(category.id)

    if check_category_auto_completion(category):
        category.status = "completed"
        category.completed_at = now_utc()
        if category.format in ("round_robin", "doubles_round_robin"):
            from app.services.leaderboard import calculate_combined_round_robin_standings

            if (
                not category.qualifiers_per_group
                or category.qualifiers_per_group == 0
                or Group.query.filter_by(category_id=category.id).count() <= 1
            ):
                calculate_combined_round_robin_standings(category.id)
        db.session.commit()

    label_map = {
        "walkover": "Walkover (W/O)",
        "retired": "Retired (RET)",
        "withdrawal": "Withdrawal (WD)",
    }
    if participant.withdrawal_status:
        flash(
            f"{participant.name} marked as {label_map[participant.withdrawal_status]}.",
            "success",
        )
    else:
        flash(f"{participant.name} restored to active status.", "success")

    return redirect(get_safe_return_url(url_for("category.view_category", slug=slug, category_id=category_id)))


# =========================================================================
# GROUP STAGE TEAM LEAGUE: TIERS, BALLOT CHIT DRAFT, AND AUTO-TEAMS
# =========================================================================
