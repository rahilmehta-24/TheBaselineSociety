"""Group structure, timings, doubles pairing, format finalization, and category OOP routes."""

from flask import flash, jsonify, redirect, render_template, request, url_for

from app.core.security import (
    check_tournament_ownership,
    get_current_user,
    login_required,
    role_required,
)
from app.domain.models import (
    Category,
    Group,
    Match,
    Participant,
    Player,
    PlayerCategoryTier,
    Registration,
    TeamMember,
    Tournament,
    db,
)
from app.services.format_engine import TOURNAMENT_FORMATS
from app.services.utils.audit import log_audit


from app.web.controllers.category import category_bp
from app.web.controllers.category.helpers import (
    _extract_category_scoring_config,
    _sync_category_groups,
    get_safe_return_url,
)


@category_bp.route(
    "/tournaments/<slug>/categories/<int:category_id>/groups/timings", methods=["POST"]
)
@login_required
@role_required("organizer", "admin", "superadmin")
def update_group_timings(slug, category_id):
    """Update group session start timings, session labels, and assigned courts."""
    tournament = Tournament.query.filter_by(url_slug=slug).first_or_404()
    check_tournament_ownership(tournament)
    category = Category.query.get_or_404(category_id)
    next_target = request.form.get("next_target", "draft")

    if category.status != "setup" and (
        request.form.get("launch_after_save") == "1"
        or (
            next_target != "view"
            and category.format not in ("round_robin", "doubles_round_robin")
        )
    ):
        flash("Cannot modify group session timings once category matches have started.", "error")
        if next_target == "manage":
            return redirect(
                url_for("category.manage_category", slug=slug, category_id=category_id)
                + "#timings_tab"
            )
        return redirect(
            url_for("category.team_draft_view", slug=slug, category_id=category_id) + "#schedule"
        )

    try:
        groups = Group.query.filter_by(category_id=category_id).all()
        for g in groups:
            if f"start_time_{g.id}" in request.form:
                start_t = request.form.get(f"start_time_{g.id}", "").strip()
                g.start_time = start_t or None
            if f"assigned_courts_{g.id}" in request.form:
                courts_str = request.form.get(f"assigned_courts_{g.id}", "").strip()
                g.assigned_courts = courts_str or None
            if f"session_label_{g.id}" in request.form:
                session_str = request.form.get(f"session_label_{g.id}", "").strip()
                g.session_label = session_str or None

        db.session.commit()
        from app.services.pdf.pdf_generator import DrawPdfService
        DrawPdfService.clear_cache()

        if request.form.get("launch_after_save") == "1":
            teams = Participant.query.filter_by(category_id=category.id).all()
            if len(teams) < 2:
                flash(
                    "Timings saved! Please finalize at least 2 teams in Team Formation before launching fixtures.",
                    "warning",
                )
                return redirect(
                    url_for("category.team_draft_view", slug=slug, category_id=category_id)
                    + "#schedule"
                )
            if groups:
                valid_group_ids = {g.id for g in groups}
                unassigned_teams = [t for t in teams if t.group_id not in valid_group_ids]
                if unassigned_teams:
                    flash(
                        f"Timings saved! {len(unassigned_teams)} team(s) are not assigned to a group. Assign all teams before launching.",
                        "warning",
                    )
                    return redirect(
                        url_for("category.team_draft_view", slug=slug, category_id=category_id)
                        + "#teams"
                    )
                group_counts = {g.id: 0 for g in groups}
                for t in teams:
                    group_counts[t.group_id] = group_counts.get(t.group_id, 0) + 1
                underfilled = [g.name for g in groups if group_counts.get(g.id, 0) < 2]
                if underfilled:
                    flash(
                        f"Timings saved! Every group needs at least 2 teams before launch (check: {', '.join(underfilled)}).",
                        "warning",
                    )
                    return redirect(
                        url_for("category.team_draft_view", slug=slug, category_id=category_id)
                        + "#teams"
                    )
            from app.web.controllers.category import start_single_category
            from app.services.utils.time_utils import now_utc

            start_single_category(category, tournament)
            if tournament.status not in ["in_progress", "completed"]:
                tournament.status = "in_progress"
                tournament.started_at = now_utc()
                db.session.commit()
            flash(
                "Group timings saved and fixtures launched! Proceed with Captain Lineup Allotment.",
                "success",
            )
            return redirect(
                url_for("category.view_category", slug=slug, category_id=category_id, tab="lineups")
            )

        flash("Group session timings and court assignments saved!", "success")
    except Exception as e:
        db.session.rollback()
        flash(f"Failed to update group timings: {str(e)}", "error")

    if next_target == "view":
        return redirect(url_for("category.view_category", slug=slug, category_id=category_id))
    if next_target == "manage":
        return redirect(
            url_for("category.manage_category", slug=slug, category_id=category_id) + "#timings_tab"
        )
    return redirect(
        url_for("category.team_draft_view", slug=slug, category_id=category_id) + "#schedule"
    )


@category_bp.route(
    "/tournaments/<slug>/categories/<int:category_id>/swap-team-groups", methods=["POST"]
)
@login_required
@role_required("organizer", "admin", "superadmin")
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
                url_for("category.team_draft_view", slug=slug, category_id=category_id)
                + "#schedule"
            )
        if next_target in ("draft", "draft_teams"):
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
    "/tournaments/<slug>/categories/<int:category_id>/allocate-rr-groups", methods=["POST"]
)
@login_required
@role_required("organizer", "admin", "superadmin")
def allocate_rr_groups(slug, category_id):
    """Create Round Robin groups and auto-distribute players before fixtures are generated."""
    from app.services.format_engine.group_stage.logic import GroupStageFormat

    tournament = Tournament.query.filter_by(url_slug=slug).first_or_404()
    check_tournament_ownership(tournament)
    category = Category.query.get_or_404(category_id)

    def _back():
        return redirect(
            url_for("category.manage_category", slug=slug, category_id=category_id)
            + "#rr_groups_card"
        )

    if (
        category.status != "setup"
        or Match.query.filter_by(category_id=category_id).count() > 0
    ):
        flash("Cannot re-allocate groups once fixtures are generated.", "error")
        return _back()

    participants = (
        Participant.query.filter_by(category_id=category.id).order_by(Participant.id.asc()).all()
    )
    if not participants:
        flash("Add participants before allocating groups.", "info")
        return _back()

    num_groups = max(2, int(category.num_groups or 2))
    existing_groups = Group.query.filter_by(category_id=category.id).order_by(Group.id).all()
    groups = []
    for i in range(num_groups):
        g_name = f"Group {chr(65 + i)}"
        matched = next((g for g in existing_groups if g.name == g_name), None)
        if matched:
            groups.append(matched)
        else:
            new_g = Group(category_id=category.id, name=g_name)
            db.session.add(new_g)
            db.session.flush()
            groups.append(new_g)

    for eg in existing_groups:
        if eg not in groups:
            for p in participants:
                if p.group_id == eg.id:
                    p.group_id = None
            db.session.delete(eg)
    db.session.flush()

    force = request.form.get("force") == "1"
    valid_gids = {g.id for g in groups}
    if force or any(p.group_id not in valid_gids for p in participants):
        for p in participants:
            p.group_id = None
        GroupStageFormat._assign_groups_snake(
            participants, groups, teams_per_group=category.teams_per_group
        )

    db.session.commit()
    flash(f"Allocated {len(participants)} players across {len(groups)} groups.", "success")
    return _back()


@category_bp.route(
    "/tournaments/<slug>/categories/<int:category_id>/swap-rr-players", methods=["POST"]
)
@login_required
@role_required("organizer", "admin", "superadmin")
def swap_rr_players(slug, category_id):
    """Swap two players between Round Robin groups or move one player to another group (pre-launch only)."""
    tournament = Tournament.query.filter_by(url_slug=slug).first_or_404()
    check_tournament_ownership(tournament)
    category = Category.query.get_or_404(category_id)
    next_target = (request.form.get("next_target") or "view").strip().lower()

    def _back():
        if next_target == "manage":
            return redirect(
                url_for("category.manage_category", slug=slug, category_id=category_id)
                + "#rr_groups_card"
            )
        return redirect(url_for("category.view_category", slug=slug, category_id=category_id))

    if (
        category.status == "completed"
        or Match.query.filter(
            Match.category_id == category_id,
            Match.status.in_(["in_progress", "completed"]),
        ).count()
        > 0
    ):
        flash("Cannot swap or move players once matches have started.", "error")
        return _back()

    if (
        category.status != "setup"
        or Match.query.filter_by(category_id=category_id).count() > 0
    ):
        flash("Cannot swap or move players once fixtures are generated.", "error")
        return _back()

    mode = (request.form.get("mode") or "swap").strip().lower()
    if mode == "move":
        player_id = request.form.get("player_id", type=int)
        target_group_id = request.form.get("target_group_id", type=int)
        if not player_id or not target_group_id:
            flash("Select a player and target group to move.", "error")
            return _back()
        p = Participant.query.filter_by(id=player_id, category_id=category.id).first_or_404()
        target_grp = Group.query.filter_by(id=target_group_id, category_id=category.id).first_or_404()
        if p.group_id == target_grp.id:
            flash(f"{p.name} is already in {target_grp.name}.", "info")
            return _back()
        p.group_id = target_grp.id
        db.session.commit()
        flash(f"Moved {p.name} to {target_grp.name}.", "success")
        return _back()

    player_a_id = request.form.get("player_a_id", type=int)
    player_b_id = request.form.get("player_b_id", type=int)
    if not player_a_id or not player_b_id or player_a_id == player_b_id:
        flash("Select two different players to swap.", "error")
        return _back()

    pa = Participant.query.filter_by(id=player_a_id, category_id=category.id).first_or_404()
    pb = Participant.query.filter_by(id=player_b_id, category_id=category.id).first_or_404()
    if pa.group_id == pb.group_id:
        flash("Both players are already in the same group.", "info")
        return _back()

    pa.group_id, pb.group_id = pb.group_id, pa.group_id
    db.session.commit()
    flash(f"Swapped {pa.name} and {pb.name} between groups.", "success")
    return _back()


@category_bp.route(
    "/tournaments/<slug>/categories/<int:category_id>/knockout/update-matchups",
    methods=["POST"],
)
@login_required
@role_required("organizer", "admin", "superadmin")
def update_knockout_matchups(slug, category_id):
    """Allow admin to reorder Round 1 knockout matchups before any knockout match starts."""
    tournament = Tournament.query.filter_by(url_slug=slug).first_or_404()
    check_tournament_ownership(tournament)
    category = Category.query.get_or_404(category_id)

    def _back():
        return redirect(url_for("category.view_category", slug=slug, category_id=category_id))

    ko_matches = (
        Match.query.filter_by(
            category_id=category.id,
            match_type="knockout",
            bracket_type="main",
            parent_match_id=None,
        )
        .order_by(Match.round.asc(), Match.match_number.asc())
        .all()
    )
    if not ko_matches:
        flash("No knockout bracket found.", "error")
        return _back()

    if any(m.status in ("completed", "in_progress") for m in ko_matches):
        flash("Cannot edit knockout matchups after knockout matches have started.", "error")
        return _back()

    r1_matches = [m for m in ko_matches if m.round == 1]
    allowed_ids = {
        pid for m in r1_matches for pid in (m.participant1_id, m.participant2_id) if pid
    }

    assignments = {}
    seen_ids = set()
    for m in r1_matches:
        p1_id = request.form.get(f"match_{m.id}_p1", type=int)
        p2_id = request.form.get(f"match_{m.id}_p2", type=int)
        if p1_id and p2_id and p1_id == p2_id:
            flash("A player cannot play against themselves.", "error")
            return _back()
        for pid in (p1_id, p2_id):
            if pid is None:
                continue
            if pid not in allowed_ids:
                flash("Invalid participant selected for knockout bracket.", "error")
                return _back()
            if pid in seen_ids:
                flash("Each qualified player can only be assigned once in Round 1.", "error")
                return _back()
            seen_ids.add(pid)
        assignments[m.id] = (p1_id, p2_id)

    if len(seen_ids) != len(allowed_ids):
        flash("All qualified players must remain assigned in Round 1.", "error")
        return _back()

    for m in r1_matches:
        m.participant1_id, m.participant2_id = assignments[m.id]

    db.session.commit()
    flash("Knockout bracket matchups updated successfully.", "success")
    return _back()


@category_bp.route(
    "/tournaments/<slug>/categories/<int:category_id>/configure-structure", methods=["POST"]
)
@login_required
@role_required("organizer", "admin", "superadmin")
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
@role_required("organizer", "admin", "superadmin")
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
    next_target = payload.get("next_target", "draft_teams")
    target_hash = "#schedule" if next_target == "draft_timings" else "#teams"
    return redirect(
        url_for("category.team_draft_view", slug=slug, category_id=category_id) + target_hash
    )


@category_bp.route(
    "/tournaments/<slug>/categories/<int:category_id>/quick-late-entry", methods=["POST"]
)
@login_required
@role_required("organizer", "admin", "superadmin")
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

    from app.services.utils.validation import validate_standardized_player_fields

    raw_name = request.form.get("player_name", "").strip()
    mobile = request.form.get("player_mobile", "").strip()
    dob_str = request.form.get("player_dob", "").strip()
    gender = request.form.get("player_gender", "").strip()
    academy_choice = request.form.get("player_academy_choice", "").strip()
    other_academy_name = request.form.get("player_other_academy_name", "").strip()

    ok_std, std_res = validate_standardized_player_fields(
        name=raw_name,
        mobile=mobile,
        dob_str=dob_str,
        gender=gender,
        academy_choice=academy_choice,
        other_academy_name=other_academy_name,
        field_prefix="Player",
    )
    if not ok_std:
        flash(std_res, "error")
        return redirect(url_for("category.team_draft_view", slug=slug, category_id=category_id))

    clean_name = std_res["name"]
    mobile = std_res["mobile"]
    dob = std_res["dob"]
    age_cat = std_res["age_category"]
    gender = std_res["gender"]
    academy_name = std_res["academy"]
    replace_dummy_id = request.form.get("replace_dummy_id", type=int)

    try:
        if replace_dummy_id:
            dummy_player = Player.query.get_or_404(replace_dummy_id)
            old_name = dummy_player.name
            dummy_player.name = clean_name
            dummy_player.contact_number = mobile
            dummy_player.gender = gender
            dummy_player.dob = dob
            dummy_player.age_category = age_cat
            dummy_player.academy = academy_name
            db.session.commit()
            flash(
                f'Replaced placeholder "{old_name}" with late-entry player {clean_name}!', "success"
            )
            return redirect(url_for("category.team_draft_view", slug=slug, category_id=category_id))

        current_u = get_current_user()
        player_obj = Player(
            name=clean_name,
            contact_number=mobile,
            gender=gender,
            dob=dob,
            age_category=age_cat,
            academy=academy_name,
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
@role_required("organizer", "admin", "superadmin")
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
@role_required("organizer", "admin", "superadmin")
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
@role_required("organizer", "admin", "superadmin")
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
    Category.query.filter_by(id=category_id, tournament_id=tournament.id).first_or_404()

    if request.method == "POST":
        action = request.form.get("action")
        user = get_current_user()
        from app.core.security import is_tournament_manager

        if not user or not is_tournament_manager(tournament, user):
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
@role_required("organizer", "admin", "superadmin")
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
@role_required("organizer", "admin", "superadmin")
def doubles_pair_entries(slug, category_id):
    """Admin Pair Builder for Doubles categories when singular entries are allowed."""
    tournament = Tournament.query.filter_by(url_slug=slug).first_or_404()
    check_tournament_ownership(tournament)
    category = Category.query.filter_by(id=category_id, tournament_id=tournament.id).first_or_404()

    redirect_target = get_safe_return_url(
        url_for("category.view_category", slug=slug, category_id=category_id)
    )

    if not (
        category.is_doubles or category.format in ("doubles_elimination", "doubles_round_robin")
    ):
        flash("Admin pairing is only supported for Doubles categories.", "error")
        return redirect(redirect_target)

    action = request.form.get("action")
    if action == "pair_selected":
        raw_ids = request.form.getlist("participant_ids")
        if len(raw_ids) != 2:
            flash("Select exactly 2 unpaired players to create a doubles pair.", "error")
            return redirect(redirect_target)
        try:
            id1, id2 = int(raw_ids[0]), int(raw_ids[1])
        except ValueError:
            flash("Invalid participant selection.", "error")
            return redirect(redirect_target)
        if id1 == id2:
            flash("Cannot pair a player with themselves.", "error")
            return redirect(redirect_target)

        p1 = Participant.query.filter_by(id=id1, category_id=category.id).first()
        p2 = Participant.query.filter_by(id=id2, category_id=category.id).first()
        if not p1 or not p2 or p1.partner_name or p1.player2_id or p2.partner_name or p2.player2_id:
            flash(
                "Both selected entries must be unpaired singular players in this category.", "error"
            )
            return redirect(redirect_target)

        p1.partner_name = p2.name
        p1.player2_id = p2.player_id
        db.session.delete(p2)
        log_audit(
            action_type="DOUBLES_PAIR_CREATED",
            target_id=category.id,
            target_name=f"{tournament.name} - {category.name}",
            reason="Admin paired two singular entries for Doubles",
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
            from app.domain.models import Player

            pl2 = db.session.get(Player, p1.player2_id) if p1.player2_id else None
            p2 = Participant(
                tournament_id=tournament.id,
                category_id=category.id,
                name=(p1.partner_name or (pl2.name if pl2 else "Partner")).strip().upper(),
                player_id=p1.player2_id,
                mobile=pl2.contact_number if pl2 else None,
                dob=pl2.dob if pl2 else None,
            )
            p1.partner_name = None
            p1.player2_id = None
            db.session.add(p2)
            db.session.commit()
            flash(f"Unpaired {p1.name} and {p2.name}.", "info")

    return redirect(redirect_target)


@category_bp.route(
    "/tournaments/<slug>/categories/<int:category_id>/team-doubles/action", methods=["POST"]
)
@category_bp.route("/t/<slug>/categories/<int:category_id>/team-doubles/action", methods=["POST"])
@login_required
@role_required("organizer", "admin", "superadmin")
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

    raw_return_to = (request.form.get("return_to") or "").strip()
    return_to = raw_return_to.lower()
    next_stage = (request.form.get("next_stage") or "").strip()
    if return_to == "draft":
        target_hash = (
            next_stage if next_stage.startswith("#") else f"#{next_stage}" if next_stage else ""
        )
        return redirect(
            url_for("category.team_draft_view", slug=slug, category_id=category_id) + target_hash
        )
    if raw_return_to.startswith("/") and not raw_return_to.startswith("//"):
        return redirect(raw_return_to)
    return redirect(url_for("category.view_category", slug=slug, category_id=category_id))


@category_bp.route("/tournaments/<slug>/categories/combine", methods=["POST"])
@category_bp.route("/t/<slug>/categories/combine", methods=["POST"])
@login_required
@role_required("organizer", "admin", "superadmin")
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
