"""Tournament match reporting, court schedule, and Order of Play routes."""

from app.services.utils.time_utils import now_utc
from app.web.controllers.category.helpers import get_safe_return_url
from datetime import datetime

from flask import (
    abort,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    url_for,
)

from app.core.security import (
    check_tournament_access,
    check_tournament_ownership,
    get_current_user,
    login_required,
    role_required,
)
from app.domain.models import (
    Category,
    Match,
    Tournament,
    db,
)
from app.services.rbac_service import check_scoring_conflict_of_interest
from app.services.tennis_logic import validate_and_format_score
from app.services.utils.validation import (
    parse_date_safe,
)


from app.web.controllers.tournament import tournament_bp


@tournament_bp.route("/tournaments/<slug>/match/<int:match_id>/report", methods=["POST"])
@tournament_bp.route("/t/<slug>/match/<int:match_id>/report", methods=["POST"])
def report_match_result(slug, match_id):
    """Report match result with RBAC and anti-conflict check"""
    tournament = Tournament.query.filter_by(url_slug=slug).first_or_404()
    check_tournament_access(tournament, min_role="scorer")

    match = Match.query.get_or_404(match_id)

    # 1. Anti-Conflict of Interest Check
    current_u = get_current_user()
    try:
        check_scoring_conflict_of_interest(match, current_u)
    except PermissionError as pe:
        flash(str(pe), "error")
        return redirect(get_safe_return_url(url_for("tournament.view_tournament", slug=slug)))

    # 2. Optimistic Concurrency Locking Check
    client_lock_version = request.form.get("lock_version", type=int)
    if client_lock_version and match.lock_version and match.lock_version != client_lock_version:
        flash(
            "Conflict detected: This match was recently updated by another official. Please review the updated score.",
            "warning",
        )
        return redirect(get_safe_return_url(url_for("tournament.view_tournament", slug=slug)))

    match.lock_version = (match.lock_version or 1) + 1

    match = Match.query.get_or_404(match_id)

    action = request.form.get("action")
    is_live_update = action == "live_score"
    winner_id = request.form.get("winner_id", type=int) if not is_live_update else None

    is_score_modification = match.status == "completed"
    old_score1 = match.score1
    old_score2 = match.score2
    old_winner_id = match.winner_id
    reason = "Standard entry"
    explanation = None

    # Check Day-to-Day and Bracket progression if match is not already completed
    if match.status != "completed":
        from app.services.utils.scheduler import check_match_progression_allowed

        allowed, reason = check_match_progression_allowed(match)
        if not allowed:
            flash(f"Progression locked: {reason}", "error")
            return redirect(get_safe_return_url(url_for("tournament.view_tournament", slug=slug)))
    else:
        from app.services.utils.audit import log_audit

        reason = request.form.get("audit_reason") or "Score Entry Mistake"
        explanation = request.form.get("audit_explanation", "")
        if not explanation or len(explanation.strip()) < 20:
            explanation = "Score modification submitted by tournament administrator."
        p1_label = match.participant1.name if match.participant1 else "TBD"
        p2_label = match.participant2.name if match.participant2 else "TBD"
        log_audit(
            action_type="modify_match",
            target_id=match.id,
            target_name=f"Match {match.match_number or match.id} ({p1_label} vs {p2_label})",
            reason=reason,
            explanation=explanation,
        )

    # Extract set scores from request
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

    try:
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

        outcome_type = request.form.get("outcome_type", "normal")
        retiring_player = request.form.get("retiring_player", type=int)

        if match.category_id:
            category = db.session.get(Category, match.category_id)

            scoring_format = match.scoring_format or (
                category.scoring_format if category else "games"
            )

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

                p1_tb = form_data.get("tb1_p1") or request.form.get("tb1_p1")
                p2_tb = form_data.get("tb1_p2") or request.form.get("tb1_p2")
                score1, score2, winner_ind = validate_team_rubber_score(
                    p1_games=form_data.get("set1_p1"),
                    p2_games=form_data.get("set1_p2"),
                    p1_tb_pts=p1_tb,
                    p2_tb_pts=p2_tb,
                    total_games=category.total_games or 7,
                    is_live_update=is_live_update,
                    is_walkover=(outcome_type == "walkover"),
                    is_retired=(outcome_type == "retired"),
                    retiring_player=retiring_player,
                )
                if not is_live_update and winner_ind:
                    actual_winner = (
                        match.participant1_id if winner_ind == 1 else match.participant2_id
                    )
                    if winner_id and winner_id != actual_winner:
                        raise ValueError("Selected winner does not match the scores.")
                    winner_id = actual_winner
                match.score1 = score1
                match.score2 = score2

            elif scoring_format == "points" or (
                category
                and category.format in ["round_robin", "doubles_round_robin"]
                and scoring_format != "games"
            ):
                from app.services.tennis_logic import validate_points_score

                points_to_win = match.points_to_win or (category.points_to_win if category else 11)
                if scoring_format == "points":
                    g1_val = request.form.get("points_p1")
                    g2_val = request.form.get("points_p2")
                else:
                    g1_val = form_data.get("set1_p1")
                    g2_val = form_data.get("set1_p2")

                score1, score2, winner_id = validate_points_score(
                    winner_id=winner_id,
                    p1_id=match.participant1_id,
                    p2_id=match.participant2_id,
                    p1_score_raw=g1_val,
                    p2_score_raw=g2_val,
                    points_to_win=points_to_win,
                    is_live_update=is_live_update,
                    outcome_type=outcome_type,
                    retiring_player=retiring_player,
                )
                match.score1 = score1
                match.score2 = score2

            else:
                # Legacy set scoring
                num_sets = match.num_sets or (
                    category.num_sets
                    if category and category.num_sets
                    else (tournament.num_sets or 3)
                )
                games_per_set = match.games_per_set or (
                    category.games_per_set
                    if category and category.games_per_set
                    else (tournament.games_per_set or 6)
                )
                if (
                    not is_live_update
                    and outcome_type in ("walkover", "retired")
                    and not winner_id
                    and retiring_player in (1, 2)
                ):
                    winner_id = (
                        match.participant2_id if retiring_player == 1 else match.participant1_id
                    )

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
                    scoring_format=getattr(match, "scoring_format", None)
                    or getattr(match.category, "scoring_format", "games"),
                )

                match.score1 = score1
                match.score2 = score2
        else:
            # Fallback for tournaments without categories
            num_sets = tournament.num_sets or 3
            games_per_set = tournament.games_per_set or 6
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
            return redirect(get_safe_return_url(url_for("tournament.view_tournament", slug=slug)))

        if is_score_modification:
            from app.domain.models import MatchScoreRevision

            revision = MatchScoreRevision(
                match_id=match.id,
                edited_by_id=current_u.id if current_u else None,
                previous_score1=old_score1,
                previous_score2=old_score2,
                previous_winner_id=old_winner_id,
                new_score1=score1,
                new_score2=score2,
                new_winner_id=winner_id,
                reason=reason,
                explanation=explanation,
                created_at=now_utc(),
            )
            db.session.add(revision)

        match.winner_id = winner_id
        match.status = "completed"
        match.completed_at = now_utc()
        db.session.commit()

        from app.services.leaderboard import update_live_player_stats

        update_live_player_stats(match)

        # Update next round match
        if match.category_id:
            from app.services.format_engine import get_format

            cat = match.category or db.session.get(Category, match.category_id)
            if cat:
                fmt = get_format(cat.format)
                if fmt:
                    fmt.advance_match(match, cat, winner_id)
        elif tournament.format == "single_elimination" or match.match_type == "knockout":
            from app.services.format_engine.single_elimination.logic import (
                SingleEliminationFormat,
            )

            SingleEliminationFormat.advance_match(match, None, winner_id)

        db.session.commit()

        flash("Match result reported successfully!", "success")
    except ValueError as ve:
        db.session.rollback()
        flash(f"Invalid Tennis Score: {str(ve)}", "error")
    except Exception as e:
        db.session.rollback()
        flash(f"Failed to report match result: {str(e)}", "error")

    return redirect(get_safe_return_url(url_for("tournament.view_tournament", slug=slug)))


@tournament_bp.route("/match/<int:match_id>/toggle-status", methods=["POST"])
def toggle_match_status(match_id):
    """Toggle match status between pending and in_progress"""
    match = Match.query.get_or_404(match_id)
    if match.tournament:
        check_tournament_access(match.tournament, min_role="scorer")
    else:
        abort(403)

    if match.status == "completed":
        return jsonify({"success": False, "message": "Cannot toggle a completed match."}), 400

    data = request.get_json()
    new_status = data.get("status")

    if new_status not in ["pending", "in_progress"]:
        return jsonify({"success": False, "message": "Invalid status."}), 400

    if new_status == "in_progress":
        from app.services.utils.scheduler import check_match_progression_allowed

        allowed, reason = check_match_progression_allowed(match)
        if not allowed:
            return jsonify({"success": False, "message": reason}), 400

    match.status = new_status

    try:
        db.session.commit()
        return jsonify({"success": True, "status": match.status})
    except Exception as e:
        db.session.rollback()
        return jsonify({"success": False, "message": str(e)}), 500


@tournament_bp.route("/match/<int:match_id>/schedule", methods=["POST"])
@login_required
@role_required("organizer", "admin", "superadmin")
def schedule_match(match_id):
    """Set the scheduled time/court for a match with full conflict and boundary validation."""
    import json
    from datetime import time as dt_time
    from datetime import timedelta

    from app.services.scheduling.common import (
        get_court_names_list,
        get_court_windows,
        get_participant_player_keys,
        get_tournament_daily_schedule,
    )
    from app.services.utils.audit import log_audit
    from app.services.utils.time_utils import now_utc

    match = Match.query.get_or_404(match_id)
    tournament = match.tournament
    if tournament:
        check_tournament_ownership(tournament)

    if match.status == "completed":
        return jsonify({"success": False, "message": "Cannot schedule a completed match."}), 400

    data = request.get_json() or {}
    scheduled_time_str = data.get("scheduled_time")
    new_court = (data.get("court_name") or match.court_name or "").strip() or None
    override_reason = (data.get("override_reason") or "").strip()
    expected_version = data.get("expected_schedule_version")

    if (
        tournament
        and expected_version is not None
        and int(expected_version) != int(getattr(tournament, "schedule_version", 1) or 1)
    ):
        return (
            jsonify(
                {
                    "success": False,
                    "message": "Schedule was modified by another organizer. Refresh and retry.",
                }
            ),
            409,
        )

    prev_time = match.scheduled_time.isoformat() if match.scheduled_time else None
    prev_court = match.court_name

    if scheduled_time_str:
        parsed_dt = None
        for fmt in (
            "%d/%m/%Y %H:%M",
            "%d/%m/%Y %H:%M %p",
            "%Y-%m-%dT%H:%M",
            "%Y-%m-%d %H:%M:%S",
            "%Y-%m-%d %H:%M",
        ):
            try:
                parsed_dt = datetime.strptime(scheduled_time_str.strip(), fmt)
                break
            except (ValueError, TypeError):
                pass
        if not parsed_dt:
            try:
                parsed_dt = datetime.fromisoformat(scheduled_time_str)
            except Exception as e:
                return (
                    jsonify({"success": False, "message": f"Invalid datetime format: {str(e)}"}),
                    400,
                )

        cat = match.category
        dur_mins = (
            getattr(match, "estimated_duration_minutes", None)
            or (getattr(cat, "planning_duration_minutes", None) if cat else None)
            or (cat.avg_match_duration if cat else None)
            or (tournament.avg_match_duration if tournament else None)
            or 45
        )
        end_dt = parsed_dt + timedelta(minutes=dur_mins)
        target_d = parsed_dt.date()

        conflicts: list[str] = []
        if tournament:
            if tournament.start_date and target_d < tournament.start_date:
                conflicts.append(
                    f"Date {target_d} is before tournament start ({tournament.start_date})."
                )
            if tournament.end_date and target_d > tournament.end_date:
                conflicts.append(f"Date {target_d} exceeds tournament end ({tournament.end_date}).")
        if cat:
            if cat.start_date and target_d < cat.start_date:
                conflicts.append(f"Date {target_d} is before {cat.name} start ({cat.start_date}).")
            if cat.end_date and target_d > cat.end_date:
                conflicts.append(f"Date {target_d} exceeds {cat.name} end ({cat.end_date}).")

        if tournament and new_court:
            t_days = [target_d]
            d_sched = get_tournament_daily_schedule(tournament, t_days).get(
                target_d, {"start": dt_time(8, 0), "end": dt_time(20, 0)}
            )
            courts = get_court_names_list(tournament.court_names, tournament.num_courts or 1)
            cw = get_court_windows(tournament, courts, d_sched["start"], d_sched["end"])
            if new_court in cw:
                close_dt = datetime.combine(target_d, cw[new_court]["close"])
                if end_dt > close_dt:
                    conflicts.append(
                        f"Match ends at {end_dt.strftime('%H:%M')} past {new_court} closing ({close_dt.strftime('%H:%M')})."
                    )

        # Check court & player overlaps on target_d
        if tournament:
            court_buf = timedelta(
                minutes=tournament.court_buffer_minutes
                if tournament.court_buffer_minutes is not None
                else 6
            )
            rest_buf = timedelta(0)
            my_keys = get_participant_player_keys(match.participant1).union(
                get_participant_player_keys(match.participant2)
            )
            same_day_matches = (
                Match.query.filter_by(tournament_id=tournament.id, parent_match_id=None)
                .filter(Match.id != match.id, Match.scheduled_time.isnot(None))
                .all()
            )
            for om in same_day_matches:
                om_d = om.scheduled_date or om.scheduled_time.date()
                if om_d != target_d:
                    continue
                om_end = om.scheduled_end_time or (om.scheduled_time + timedelta(minutes=dur_mins))
                if (
                    new_court
                    and om.court_name == new_court
                    and parsed_dt < om_end + court_buf
                    and end_dt + court_buf > om.scheduled_time
                ):
                    conflicts.append(
                        f"Court conflict on {new_court} with Match #{om.match_number} ({om.scheduled_time.strftime('%H:%M')})."
                    )
                if my_keys:
                    om_keys = get_participant_player_keys(om.participant1).union(
                        get_participant_player_keys(om.participant2)
                    )
                    if my_keys.intersection(om_keys):
                        if parsed_dt < om_end + rest_buf and end_dt + rest_buf > om.scheduled_time:
                            conflicts.append(
                                f"Player overlap/recovery conflict with Match #{om.match_number} ({om.scheduled_time.strftime('%H:%M')})."
                            )

        if conflicts and not override_reason:
            return jsonify({"success": False, "message": " ".join(conflicts)}), 400

        match.scheduled_time = parsed_dt
        match.scheduled_date = target_d
        match.scheduled_end_time = end_dt
        if new_court:
            match.court_name = new_court
        match.manual_lock = True
        match.unscheduled_reason = None
        for rb in getattr(match, "sub_matches", []) or []:
            rb.scheduled_time = parsed_dt
            rb.scheduled_date = target_d
            rb.scheduled_end_time = end_dt
            if new_court:
                rb.court_name = new_court
            rb.manual_lock = True
            rb.unscheduled_reason = None
    else:
        match.scheduled_time = None
        match.scheduled_date = None
        match.scheduled_end_time = None

    if tournament:
        tournament.schedule_version = (getattr(tournament, "schedule_version", 1) or 1) + 1

    try:
        hist = []
        if getattr(match, "rescheduling_history_json", None):
            try:
                hist = json.loads(match.rescheduling_history_json) or []
            except Exception:
                hist = []
        hist.append(
            {
                "at": now_utc().isoformat(),
                "prev_time": prev_time,
                "new_time": match.scheduled_time.isoformat() if match.scheduled_time else None,
                "prev_court": prev_court,
                "new_court": match.court_name,
                "override_reason": override_reason or None,
            }
        )
        match.rescheduling_history_json = json.dumps(hist)
        db.session.commit()
        if override_reason:
            log_audit(
                action_type="MANUAL_SCHEDULE_OVERRIDE",
                target_id=match.id,
                target_name=f"Match #{match.match_number}",
                reason=override_reason,
                details={"prev_time": prev_time, "new_time": str(match.scheduled_time)},
            )
        return jsonify(
            {
                "success": True,
                "scheduled_time": match.scheduled_time.isoformat()
                if match.scheduled_time
                else None,
                "schedule_version": getattr(tournament, "schedule_version", 1) if tournament else 1,
            }
        )
    except Exception as e:
        db.session.rollback()
        return jsonify({"success": False, "message": str(e)}), 500


@tournament_bp.route("/t/<slug>/schedule")
@tournament_bp.route("/tournaments/<slug>/schedule")
def court_schedule(slug):
    """Public Court Schedule — shows all scheduled matches across all courts."""
    from app.core.security import has_tournament_access
    from app.services.utils.scheduler import get_order_of_play

    t_check = Tournament.query.filter_by(url_slug=slug).first_or_404()
    filter_date = parse_date_safe(request.args.get("date"))

    data = get_order_of_play(
        slug,
        filter_date=filter_date,
        include_unpublished=has_tournament_access(t_check, min_role="scorer"),
    )
    selected_court = request.args.get("court", None)
    session_filter = request.args.get("session", "all")
    if session_filter not in ("all", "day", "evening"):
        session_filter = "all"

    courts = data["courts"]
    if selected_court and selected_court in courts:
        filtered_courts = {selected_court: courts[selected_court]}
    else:
        filtered_courts = courts

    timeline_matches = data.get("timeline_matches", [])
    if selected_court and selected_court in courts:
        timeline_matches = [m for m in timeline_matches if m.get("court") == selected_court]

    return render_template(
        "tournament/order_of_play.html",
        courts=filtered_courts,
        timeline_matches=timeline_matches,
        court_lane_tracks=data.get("court_lane_tracks", {}),
        lane_bounds=data.get("lane_bounds", {}),
        all_courts=list(courts.keys()),
        tournament=data["tournament"],
        days_meta=data.get("days_meta", []),
        active_date=data.get("active_date"),
        active_day_start=data.get("active_day_start"),
        active_day_end=data.get("active_day_end"),
        evening_session_start=data.get("evening_session_start", "16:00"),
        day_session_count=data.get("day_session_count", 0),
        evening_session_count=data.get("evening_session_count", 0),
        session_filter=session_filter,
        total_matches_scheduled=data.get("total_matches_scheduled", 0),
        total_team_ties_scheduled=data.get("total_team_ties_scheduled", 0),
        total_rubbers_scheduled=data.get("total_rubbers_scheduled", 0),
        active_day_matches_count=data.get("active_day_matches_count", 0),
        active_day_team_ties_count=data.get("active_day_team_ties_count", 0),
        active_day_rubbers_count=data.get("active_day_rubbers_count", 0),
        active_day_overflow_count=data.get("active_day_overflow_count", 0),
        is_provisional=data.get("is_provisional", False),
        earlier_pending_count=data.get("earlier_pending_count", 0),
        current_day_number=data.get("current_day_number", 1),
        previous_day_number=data.get("previous_day_number", 1),
        previous_day_label=data.get("previous_day_label", "Day 1"),
        selected_court=selected_court,
        is_export=request.args.get("export", "0") == "1",
    )


@tournament_bp.route("/t/<slug>/order-of-play", methods=["GET", "POST"])
@tournament_bp.route("/tournaments/<slug>/order-of-play", methods=["GET", "POST"])
def order_of_play(slug):
    """Order of Play page — Multi-day, PDF-ready, filterable by day & court."""
    from app.services.utils.scheduler import (
        get_order_of_play,
        auto_schedule_tournament,
        apply_weather_delay,
        reassign_match_court,
        publish_next_day_order_of_play,
        shift_unplayable_to_next_day,
    )

    tournament = Tournament.query.filter_by(url_slug=slug).first_or_404()

    # Handle organizer actions: Rain delay, regenerate schedule, move match
    if request.method == "POST":
        action = request.form.get("action")
        user = get_current_user()
        from app.core.security import is_tournament_manager

        if not user or not is_tournament_manager(tournament, user):
            flash("Unauthorized to manage schedule.", "error")
            return redirect(url_for("tournament.order_of_play", slug=slug))

        if action == "set_order_of_play_mode":
            new_mode = (request.form.get("order_of_play_mode") or "").strip().lower()
            if new_mode in ("order_of_play", "manual", "dynamic"):
                tournament.order_of_play_mode = new_mode
                db.session.commit()
                mode_labels = {
                    "dynamic": "Dynamic Order of Play",
                    "order_of_play": "Order of Play (Strict Day Lock)",
                    "manual": "Manual",
                }
                flash(f"Play mode updated to {mode_labels[new_mode]}.", "success")
            else:
                flash("Invalid play mode selected.", "error")
            return redirect(
                url_for(
                    "tournament.order_of_play",
                    slug=slug,
                    date=request.form.get("active_date") or "",
                )
            )

        elif action == "reschedule_all":
            res = auto_schedule_tournament(tournament.id)
            hard_failures = res.get("hard_failures") or []
            opt_warnings = res.get("opt_warnings") or []
            flash_cat = "warning" if (hard_failures or res.get("unscheduled", 0) > 0) else "success"
            flash(res.get("message", "Tournament matches scheduled!"), flash_cat)
            for msg in hard_failures[:3]:
                err_text = msg.get("reason") if isinstance(msg, dict) else str(msg)
                if err_text:
                    flash(err_text, "error")
            for msg in opt_warnings[:2]:
                flash(msg, "info")
            return redirect(url_for("tournament.order_of_play", slug=slug))

        elif action == "publish_next_day":
            res = publish_next_day_order_of_play(tournament.id)
            flash_msg = res.get("reason") or res.get("message") or "Order of play published."
            flash(
                flash_msg,
                "success" if res.get("published") else "info",
            )
            for w in (res.get("warnings") or [])[:2]:
                flash(w, "warning")
            return redirect(
                url_for("tournament.order_of_play", slug=slug, date=res.get("date") or "")
            )

        elif action == "shift_to_next_day":
            from_date = parse_date_safe(request.form.get("from_date")) or tournament.start_date
            if from_date:
                shifted = shift_unplayable_to_next_day(tournament.id, from_date)
                flash(
                    f"Shifted {shifted} unplayable match(es) to the next day.",
                    "success" if shifted else "info",
                )
            return redirect(
                url_for(
                    "tournament.order_of_play", slug=slug, date=request.form.get("from_date") or ""
                )
            )

        elif action == "apply_delay":
            minutes = request.form.get("delay_minutes", type=int, default=30)
            court_filter = request.form.get("delay_court") or None
            count = apply_weather_delay(tournament.id, minutes, court_filter=court_filter)
            court_str = f" on {court_filter}" if court_filter else " across all courts"
            flash(f"Shifted {count} pending matches by +{minutes} minutes{court_str}.", "info")
            return redirect(url_for("tournament.order_of_play", slug=slug))

        elif action == "reassign_court":
            match_id = request.form.get("match_id", type=int)
            new_court = request.form.get("new_court")
            if match_id and new_court:
                moved = reassign_match_court(match_id, new_court, validate=True)
                if moved:
                    flash(f"Match moved to {new_court}.", "success")
                else:
                    flash(
                        f"Cannot move match to {new_court}: court or player time conflict.",
                        "error",
                    )
            return redirect(url_for("tournament.order_of_play", slug=slug))

        elif action == "set_match_status":
            match_id = request.form.get("match_id", type=int)
            new_status = request.form.get("status")
            if match_id and new_status in ["pending", "in_progress"]:
                match = db.session.get(Match, match_id)
                if match and match.tournament_id == tournament.id and match.status != "completed":
                    if new_status == "in_progress":
                        from app.services.utils.scheduler import check_match_progression_allowed

                        allowed, reason = check_match_progression_allowed(match)
                        if not allowed:
                            flash(reason, "error")
                            date_arg = request.form.get("date") or request.args.get("date") or ""
                            court_arg = request.form.get("court") or request.args.get("court") or ""
                            return redirect(
                                url_for(
                                    "tournament.order_of_play",
                                    slug=slug,
                                    date=date_arg,
                                    court=court_arg,
                                )
                            )
                        if not match.actual_start_time:
                            from app.services.utils.time_utils import now_utc

                            match.actual_start_time = now_utc().replace(tzinfo=None)
                    match.status = new_status
                    db.session.commit()
                    status_label = "In Progress" if new_status == "in_progress" else "To Play"
                    flash(f"Match #{match.match_number} marked as {status_label}.", "success")
            date_arg = request.form.get("date") or request.args.get("date") or ""
            court_arg = request.form.get("court") or request.args.get("court") or ""
            return redirect(
                url_for("tournament.order_of_play", slug=slug, date=date_arg, court=court_arg)
            )

    # Parse optional date filter
    from app.core.security import has_tournament_access

    date_param = request.args.get("date")
    filter_date = parse_date_safe(date_param)

    data = get_order_of_play(
        slug,
        filter_date=filter_date,
        include_unpublished=has_tournament_access(tournament, min_role="scorer"),
    )
    selected_court = request.args.get("court", None)
    session_filter = request.args.get("session", "all")
    if session_filter not in ("all", "day", "evening"):
        session_filter = "all"
    if request.args.get("export", "0") == "1":
        return redirect(
            url_for(
                "export.export_order_of_play_pdf",
                slug=slug,
                date=date_param or "",
                court=selected_court or "",
                session=session_filter or "all",
            )
        )
    is_export = False

    courts = data["courts"]
    if selected_court and selected_court in courts:
        filtered_courts = {selected_court: courts[selected_court]}
    else:
        filtered_courts = courts

    timeline_matches = data.get("timeline_matches", [])
    if selected_court and selected_court in courts:
        timeline_matches = [m for m in timeline_matches if m.get("court") == selected_court]

    return render_template(
        "tournament/order_of_play.html",
        courts=filtered_courts,
        timeline_matches=timeline_matches,
        court_lane_tracks=data.get("court_lane_tracks", {}),
        lane_bounds=data.get("lane_bounds", {}),
        all_courts=list(courts.keys()),
        selected_court=selected_court,
        tournament=data["tournament"],
        days_meta=data["days_meta"],
        active_date=data["active_date"],
        active_day_start=data.get("active_day_start"),
        active_day_end=data.get("active_day_end"),
        evening_session_start=data.get("evening_session_start", "16:00"),
        day_session_count=data.get("day_session_count", 0),
        evening_session_count=data.get("evening_session_count", 0),
        session_filter=session_filter,
        total_matches_scheduled=data["total_matches_scheduled"],
        total_team_ties_scheduled=data.get("total_team_ties_scheduled", 0),
        total_rubbers_scheduled=data.get("total_rubbers_scheduled", 0),
        active_day_matches_count=data.get("active_day_matches_count", 0),
        active_day_team_ties_count=data.get("active_day_team_ties_count", 0),
        active_day_rubbers_count=data.get("active_day_rubbers_count", 0),
        is_provisional=data.get("is_provisional", False),
        earlier_pending_count=data.get("earlier_pending_count", 0),
        current_day_number=data.get("current_day_number", 1),
        previous_day_number=data.get("previous_day_number", 1),
        previous_day_label=data.get("previous_day_label", "Day 1"),
        unscheduled_count=data.get("unscheduled_count", 0),
        overflow_count=data.get("overflow_count", 0),
        active_day_overflow_count=data.get("active_day_overflow_count", 0),
        detected_violations=data.get("detected_violations", []),
        next_unpublished_day=data.get("next_unpublished_day"),
        is_export=is_export,
    )


# ---------------------------------------------------------------------------
# Organizer Bulk CSV Import Routes (SEC-ENFORCED)
# ---------------------------------------------------------------------------
