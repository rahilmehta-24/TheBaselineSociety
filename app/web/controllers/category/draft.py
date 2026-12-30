"""Team draft, player tiering, and manual/auto team creation routes."""

from app.services.utils.time_utils import now_ist
from flask import flash, jsonify, redirect, render_template, request, url_for

from app.core.security import (
    check_tournament_ownership,
    login_required,
    role_required,
)
from app.domain.models import (
    Category,
    Group,
    Participant,
    Player,
    PlayerCategoryTier,
    TeamMember,
    Tournament,
    db,
)


from app.web.controllers.category import category_bp
from app.web.controllers.category.helpers import _collect_draft_pool, _sync_category_groups


@category_bp.route("/tournaments/<slug>/categories/<int:category_id>/draft", methods=["GET"])
@login_required
@role_required("organizer", "admin", "superadmin")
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

    # Group existing tiers into buckets (dynamic up to k=12, or A/B/C for Team Doubles Championship)
    is_tdc = category.format == "team_doubles_championship"
    tdc_stage_scoring = None
    if is_tdc:
        from app.services.format_engine.team_doubles_championship.logic import (
            TeamDoublesChampionshipFormat,
        )

        s_count, d_count, k = 0, 1, 3
        tdc_stage_scoring = TeamDoublesChampionshipFormat.get_stage_scoring(category)
    else:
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
    dummy_slots_needed = (3 - leftover_players) % 3 if (is_tdc and total_players > 0) else 0
    if is_tdc:
        calculated_teams = max(2, (total_players + 2) // 3) if total_players >= 2 else 2
    else:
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

    from app.domain.models import Academy

    academies = Academy.query.filter_by(status="ACTIVE").order_by(Academy.name.asc()).all()

    return render_template(
        "category/team_draft.html",
        academies=academies,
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
        is_tdc=is_tdc,
        dummy_slots_needed=dummy_slots_needed,
        tdc_stage_scoring=tdc_stage_scoring,
    )


@category_bp.route(
    "/tournaments/<slug>/categories/<int:category_id>/tiers/assign", methods=["POST"]
)
@login_required
@role_required("organizer", "admin", "superadmin")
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
@role_required("organizer", "admin", "superadmin")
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
@role_required("organizer", "admin", "superadmin")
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

        saved_at = now_ist().strftime("%H:%M IST")
        clean_team_names = [
            str(n).strip()[:100] if n is not None else "" for n in (team_names or [])
        ]
        existing_teams = (
            Participant.query.filter_by(category_id=category_id)
            .order_by(Participant.id.asc())
            .all()
        )
        formed_teams = [p for p in existing_teams if p.team_members]
        for idx, team in enumerate(formed_teams):
            if idx < len(clean_team_names) and clean_team_names[idx]:
                team.name = clean_team_names[idx]

        payload = {
            "slots": normalized_slots,
            "team_names": clean_team_names,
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
    "/tournaments/<slug>/categories/<int:category_id>/teams/<int:participant_id>/rename",
    methods=["POST"],
)
@login_required
@role_required("organizer", "admin", "superadmin")
def rename_team(slug, category_id, participant_id):
    """Rename a formed team participant and sync draft_progress if present."""
    import json

    tournament = Tournament.query.filter_by(url_slug=slug).first_or_404()
    check_tournament_ownership(tournament)
    category = Category.query.get_or_404(category_id)

    if category.status != "setup":
        flash("Cannot rename teams once matches have started.", "error")
        return redirect(url_for("category.team_draft_view", slug=slug, category_id=category_id))

    team = Participant.query.filter_by(id=participant_id, category_id=category.id).first_or_404()
    new_name = (request.form.get("team_name") or "").strip()[:100]
    if not new_name:
        flash("Team name cannot be empty.", "error")
        return redirect(url_for("category.team_draft_view", slug=slug, category_id=category_id))

    team.name = new_name
    if category.draft_progress:
        try:
            dp = json.loads(category.draft_progress)
            formed_teams = [
                p
                for p in Participant.query.filter_by(category_id=category.id)
                .order_by(Participant.id.asc())
                .all()
                if p.team_members
            ]
            if team in formed_teams and isinstance(dp.get("team_names"), list):
                t_idx = formed_teams.index(team)
                while len(dp["team_names"]) <= t_idx:
                    dp["team_names"].append("")
                dp["team_names"][t_idx] = new_name
                category.draft_progress = json.dumps(dp)
        except Exception:
            pass

    db.session.commit()
    flash(f"Renamed team to '{new_name}'.", "success")
    return redirect(url_for("category.team_draft_view", slug=slug, category_id=category_id))


@category_bp.route(
    "/tournaments/<slug>/categories/<int:category_id>/teams/create-manual", methods=["POST"]
)
@login_required
@role_required("organizer", "admin", "superadmin")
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

        # Validate complete team size (K players; TDC allows 2 real players + auto Dummy Slot 3)
        is_tdc = category.format == "team_doubles_championship"
        seen_names = set()
        expected_k = 3 if is_tdc else len(tier_letters)
        min_k = 2 if is_tdc else expected_k
        for idx, t in enumerate(teams_payload, start=1):
            t_name = (t.get("name") or f"Team {idx}").strip() or f"Team {idx}"
            t_key = t_name.lower()
            if t_key in seen_names:
                raise ValueError(f"Duplicate team name detected: '{t_name}'.")
            seen_names.add(t_key)
            p_ids = [pid for pid in t["member_ids"] if pid is not None]
            if len(p_ids) < min_k:
                raise ValueError(
                    f"'{t_name}' is incomplete ({len(p_ids)}/{expected_k} players assigned)."
                )
            if len(p_ids) > expected_k:
                raise ValueError(
                    f"'{t_name}' exceeds maximum team size ({len(p_ids)}/{expected_k})."
                )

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

            if is_tdc:
                from app.services.format_engine.team_doubles_championship.logic import (
                    TeamDoublesChampionshipFormat,
                )

                db.session.flush()
                TeamDoublesChampionshipFormat.ensure_three_slot_roster(team_p)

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
                "saved_at": now_ist().strftime("%H:%M IST"),
            }
        )
        db.session.commit()
        msg = f"Successfully formed {len(created_teams)} teams via Ballot Chit Draw!"
        if request.is_json:
            return jsonify({"success": True, "message": msg})
        flash(msg, "success")
        return redirect(
            url_for("category.team_draft_view", slug=slug, category_id=category_id) + "#teams"
        )
    except Exception as e:
        db.session.rollback()
        if request.is_json:
            return jsonify({"success": False, "error": str(e)}), 400
        flash(f"Failed to create teams: {str(e)}", "error")
        return redirect(url_for("category.team_draft_view", slug=slug, category_id=category_id))


@category_bp.route("/tournaments/<slug>/categories/<int:category_id>/teams/reset", methods=["POST"])
@login_required
@role_required("organizer", "admin", "superadmin")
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
