from flask import Blueprint, render_template, request, flash, redirect, url_for, session
from app.web.controllers.auth import login_required, get_current_user, role_required
from app.domain.models import Player, db
from app.services.utils.validation import (
    normalize_gender,
    validate_dob,
    validate_email,
    validate_mobile,
    validate_name,
)

player_bp = Blueprint("player", __name__)


def sync_player_name_to_participants(player_id: int, new_name: str) -> int:
    """Propagate a Player's updated name to all linked singles and doubles Participant rows."""
    clean_name = (new_name or "").strip()
    if not player_id or not clean_name:
        return 0

    from app.domain.models import Participant, Player, db

    rows = Participant.query.filter(
        (Participant.player_id == player_id) | (Participant.player2_id == player_id)
    ).all()
    updated = 0
    for part in rows:
        if part.player2_id or part.partner_name or " / " in (part.name or ""):
            p1_name = (
                clean_name
                if part.player_id == player_id
                else (
                    db.session.get(Player, part.player_id).name
                    if part.player_id and db.session.get(Player, part.player_id)
                    else (part.name.split(" / ", 1)[0] if " / " in (part.name or "") else "")
                )
            )
            if part.player2_id == player_id:
                p2_name = clean_name
                part.partner_name = clean_name
            elif part.player2_id and db.session.get(Player, part.player2_id):
                p2_name = db.session.get(Player, part.player2_id).name
            elif part.partner_name:
                p2_name = part.partner_name
            elif " / " in (part.name or ""):
                p2_name = part.name.split(" / ", 1)[1]
            else:
                p2_name = ""
            new_combined = f"{p1_name} / {p2_name}" if p1_name and p2_name else clean_name
            if part.name != new_combined:
                part.name = new_combined
                updated += 1
        elif part.name != clean_name:
            part.name = clean_name
            updated += 1
    return updated


@player_bp.route("/player/<int:player_id>")
def view_player(player_id):
    player = Player.query.get_or_404(player_id)
    return render_template("player/view.html", player=player)


@player_bp.route("/player/dashboard", methods=["GET", "POST"])
@login_required
def dashboard():
    current_user = get_current_user()
    if not current_user.profile_completed and current_user.role not in ["admin", "superadmin"]:
        flash("Please complete your profile to access your player dashboard.", "info")
        return redirect(url_for("auth.complete_profile", next=url_for("player.dashboard")))

    players = Player.query.filter_by(user_id=current_user.id).all()
    if not players:
        # Secure profile recovery / initialization if missing
        from app.services.user_service import ensure_user_profile

        recovered = ensure_user_profile(current_user.id)
        if recovered:
            players = [recovered]

    all_players = []
    if current_user.role == "superadmin":
        all_players = (
            Player.query.filter(Player.registration_no.isnot(None), Player.registration_no != "")
            .order_by(Player.name)
            .all()
        )

    from app.domain.models import Participant, Match, TeamMember
    from datetime import datetime

    dashboard_data = []
    for p in players:
        # 1. Direct registrations (individual events or captain participant record)
        direct_participants = Participant.query.filter(
            db.or_(Participant.player_id == p.id, Participant.player2_id == p.id)
        ).all()

        # 2. Squad team memberships (Team League events: Vice-Captains, Tiers B-E, squad members)
        team_memberships = TeamMember.query.filter_by(player_id=p.id).all()
        team_participant_ids = [tm.participant_id for tm in team_memberships if tm.participant_id]
        team_participants = (
            Participant.query.filter(Participant.id.in_(team_participant_ids)).all()
            if team_participant_ids
            else []
        )

        # Unified participants list
        participant_map = {part.id: part for part in (direct_participants + team_participants)}
        participant_ids = list(participant_map.keys())

        # Compile assigned teams for squad visibility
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
                        if team.player_id == p.id
                        else (f"Tier {tm.tier}" if tm.tier else "Player"),
                        "teammates": team.team_members,
                    }
                )

        matches = []
        if participant_ids:
            matches = (
                Match.query.filter(
                    db.or_(
                        Match.participant1_id.in_(participant_ids),
                        Match.participant2_id.in_(participant_ids),
                    )
                )
                .order_by(Match.scheduled_time.asc().nulls_last())
                .all()
            )

        upcoming_matches = [
            m
            for m in matches
            if m.status in ["pending", "in_progress"] and m.participant1_id and m.participant2_id
        ]
        match_history = [m for m in matches if m.status == "completed"]
        match_history.sort(
            key=lambda m: m.completed_at or m.scheduled_time or datetime.min, reverse=True
        )

        wins = sum(1 for m in match_history if m.winner_id in participant_ids)
        losses = len(match_history) - wins
        win_rate = (wins / len(match_history) * 100) if match_history else 0

        dashboard_data.append(
            {
                "player": p,
                "upcoming_matches": upcoming_matches,
                "match_history": match_history,
                "participant_ids": participant_ids,
                "assigned_teams": assigned_teams,
                "stats": {
                    "matches_played": len(match_history),
                    "wins": wins,
                    "losses": losses,
                    "win_rate": round(win_rate, 1),
                },
            }
        )

    if request.method == "POST":
        from datetime import datetime

        def parse_date(date_str):
            if not date_str:
                return None
            try:
                return datetime.strptime(date_str, "%Y-%m-%d").date()
            except ValueError:
                return None

        def populate_player_from_request(p):
            raw_name = request.form.get("name", p.name).strip()
            ok, clean_name = validate_name(raw_name, min_len=2, field_name="Player Name")
            if not ok:
                return False, clean_name
            p.name = clean_name

            p.gender = normalize_gender(request.form.get("gender"), default=p.gender)

            dob_str = request.form.get("dob", "").strip()
            if dob_str:
                ok, dob_res = validate_dob(dob_str, field_name="Date of Birth")
                if not ok:
                    return False, dob_res
                p.dob = dob_res
                from app.domain.constants import calculate_canonical_age_category

                p.age_category = calculate_canonical_age_category(p.dob)

            raw_email = request.form.get("email", "").strip()
            if raw_email:
                ok, clean_email = validate_email(raw_email, required=False)
                if not ok:
                    return False, clean_email
                p.email = clean_email
            else:
                p.email = None

            raw_mobile = request.form.get("contact_number", "").strip()
            if raw_mobile:
                ok, clean_mob = validate_mobile(raw_mobile, required=False)
                if not ok:
                    return False, clean_mob
                p.contact_number = clean_mob
            else:
                p.contact_number = None

            p.height = request.form.get("height", "").strip() or None
            p.weight = request.form.get("weight", "").strip() or None
            p.blood_group = request.form.get("blood_group", p.blood_group)
            p.nationality = request.form.get("nationality", p.nationality)
            p.address = request.form.get("address", p.address)
            p.coach = request.form.get("coach", p.coach)
            p.academy = request.form.get("academy", p.academy)
            return True, None

        action = request.form.get("action")

        if action == "update_profile":
            player_id = request.form.get("player_id", type=int)
            player = Player.query.filter_by(id=player_id, user_id=current_user.id).first_or_404()
            ok, err_msg = populate_player_from_request(player)
            if not ok:
                flash(err_msg, "error")
                return redirect(url_for("player.dashboard"))

            # Handle profile photo (Vercel is read-only, so we accept a URL instead of a file)
            avatar_url = request.form.get("avatar_url")
            if avatar_url:
                player.avatar_url = avatar_url

            # Sync user profile attributes & completion status
            try:
                current_user.full_name = player.name
                sync_player_name_to_participants(player.id, player.name)
                if player.contact_number:
                    current_user.phone_number = player.contact_number
                from app.domain.constants import calculate_profile_completion_percentage

                pct_info = calculate_profile_completion_percentage(
                    user_name=player.name,
                    email=player.email or current_user.email,
                    contact_number=player.contact_number,
                    dob=player.dob,
                    gender=player.gender,
                    primary_sport=player.primary_sport,
                    skill_level=player.skill_level,
                    emergency_contact_name=player.emergency_contact_name,
                    emergency_contact_phone=player.emergency_contact_phone,
                    avatar_url=player.avatar_url,
                    bio=player.bio,
                )
                current_user.completion_percentage = pct_info["percentage"]
                current_user.profile_completed = pct_info["is_complete"]
                player.profile_status = "complete" if pct_info["is_complete"] else "incomplete"
                db.session.commit()
                flash("Profile updated successfully!", "success")
            except Exception as e:
                import logging

                logging.error(f"Error saving player profile: {e}", exc_info=True)
                db.session.rollback()
                flash("An error occurred while saving your profile changes.", "error")

            return redirect(url_for("player.dashboard"))

    return render_template(
        "player/dashboard.html",
        players=players,
        dashboard_data=dashboard_data,
        all_players=all_players,
    )


@player_bp.route("/admin/players")
@login_required
@role_required("admin", "superadmin")
def admin_players():
    search_query = request.args.get("search", "").strip()

    if search_query:
        players = Player.query.filter(
            db.or_(
                Player.name.ilike(f"%{search_query}%"),
                Player.registration_no.ilike(f"%{search_query}%"),
            )
        ).all()
    else:
        players = Player.query.all()

    return render_template("admin/players.html", players=players, search_query=search_query)


@player_bp.route("/player/delete_account", methods=["POST"])
def delete_account():
    user = get_current_user()
    if not user:
        return redirect(url_for("auth.login"))

    password = request.form.get("password") or request.form.get("current_password") or ""
    if not user.check_password(password):
        flash("Incorrect password. Account deletion requires your current password.", "error")
        return redirect(url_for("player.dashboard"))

    # Soft delete and free up the email so they can register again
    import secrets
    import time

    user.role = "deleted"
    user.account_status = "DEACTIVATED"
    user.token_version = (user.token_version or 1) + 1
    user.set_password(secrets.token_urlsafe(32))
    user.full_name = None
    user.phone_number = None
    # Use a bounded, unique anonymized email to avoid String(120) overflow while freeing the original email
    user.email = f"deleted_{user.id}_{int(time.time())}@baseline.local"
    # The original username remains taken so they must pick a new one

    user_players = Player.query.filter_by(user_id=user.id).all()
    player_ids = [p.id for p in user_players]
    for p in user_players:
        p.name = f"DELETED PLAYER {p.id}"
        p.email = None
        p.contact_number = None
        p.dob = None
        p.emergency_contact_name = None
        p.emergency_contact_phone = None
        p.address = None
        p.blood_group = None
        p.bio = None
        p.avatar_url = None
        p.current_status = "Deleted"

    if player_ids:
        from app.domain.models import Participant

        linked_parts = Participant.query.filter(
            db.or_(Participant.player_id.in_(player_ids), Participant.player2_id.in_(player_ids))
        ).all()
        for part in linked_parts:
            if part.player_id in player_ids:
                part.name = f"DELETED PLAYER {part.player_id}"
                part.email = None
                part.mobile = None
                part.dob = None
            if part.player2_id in player_ids:
                if part.player_id not in player_ids:
                    part.name = (
                        part.player.name if part.player else f"DELETED PLAYER {part.player2_id}"
                    )
                part.partner_name = None
                part.partner_mobile = None

        from app.domain.models import Registration

        for r in Registration.query.filter(Registration.player2_id.in_(player_ids)).all():
            r.partner_name = None
            r.partner_mobile = None

    user.email_verification_token = None
    user.email_verified_at = None
    user.is_email_verified = False
    user.password_reset_token = None
    user.password_reset_expires_at = None

    db.session.commit()
    session.clear()

    flash(
        "Your account has been successfully deleted. Your history remains for tournament records.",
        "success",
    )
    return redirect(url_for("auth.login"))
