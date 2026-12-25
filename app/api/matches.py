from app.services.utils.time_utils import now_utc
from flask import request, jsonify
from flask_jwt_extended import jwt_required, get_jwt_identity, get_jwt
from . import api_bp
from app.domain.models import Match, User, db
from app.domain.schemas import matches_schema
from app.services.format_engine import get_format
from app.services.leaderboard import update_live_player_stats, recalculate_all_group_stats
from datetime import datetime


@api_bp.route("/matches/category/<int:category_id>", methods=["GET"])
def get_matches(category_id):
    from app.domain.models import Category
    from app.api.tournaments import can_view_category_draw_api, can_view_tournament_api

    category = Category.query.get_or_404(category_id)
    if not can_view_tournament_api(category.tournament):
        return jsonify({"success": False, "message": "Forbidden: Tournament is private or unpublished"}), 403
    if not can_view_category_draw_api(category):
        return jsonify({"success": False, "message": "Forbidden: Draw is not published yet"}), 403

    matches = (
        Match.query.filter_by(category_id=category_id)
        .order_by(Match.round, Match.match_number)
        .all()
    )
    return jsonify({"success": True, "matches": matches_schema.dump(matches)}), 200


@api_bp.route("/matches/<int:match_id>/report", methods=["POST"])
@jwt_required()
def report_match(match_id):
    current_user_id = get_jwt_identity()
    jwt_claims = get_jwt() or {}
    court_pin_staff_id = jwt_claims.get("court_pin_staff_id")

    user = None
    if current_user_id and str(current_user_id).isdigit():
        user = db.session.get(User, int(current_user_id))

    match = Match.query.get_or_404(match_id)

    from app.domain.models import TournamentStaff
    from app.services.rbac_service import check_scoring_conflict_of_interest

    is_staff = False
    staff = None
    if user:
        if user.role == "superadmin" or match.tournament.user_id == user.id:
            is_staff = True
        else:
            staff = TournamentStaff.query.filter_by(
                tournament_id=match.tournament_id, user_id=user.id
            ).first()
            if staff and staff.role in (
                "manager",
                "official",
                "scorer",
                "tournament_admin",
                "desk",
                "umpire",
            ):
                is_staff = True
    elif court_pin_staff_id:
        staff = db.session.get(TournamentStaff, court_pin_staff_id)
        if staff and staff.tournament_id == match.tournament_id:
            if not staff.pin_expires_at or staff.pin_expires_at > now_utc():
                is_staff = True

    if not is_staff:
        return jsonify(
            {
                "success": False,
                "message": "Forbidden: You do not have permission to score this tournament",
            }
        ), 403

    conflict_user = user or (
        db.session.get(User, staff.user_id) if staff and staff.user_id else None
    )
    try:
        check_scoring_conflict_of_interest(match, conflict_user)
    except PermissionError as pe:
        return jsonify({"success": False, "message": str(pe)}), 403

    data = request.get_json() or {}
    client_lock_version = data.get("lock_version")
    if client_lock_version and match.lock_version and match.lock_version != client_lock_version:
        return jsonify(
            {
                "success": False,
                "message": "Conflict: Match was updated by another official. Please refresh.",
            }
        ), 409

    match.lock_version = (match.lock_version or 1) + 1

    # Determine action type (pending, live_score, complete_match)
    action_type = data.get("action_type", "complete_match")
    if action_type not in ("pending", "live_score", "complete_match"):
        db.session.rollback()
        return jsonify({"success": False, "message": f"Invalid action_type: '{action_type}'"}), 400

    if match.status == "completed" and action_type in ("pending", "live_score"):
        db.session.rollback()
        return jsonify({"success": False, "message": "Cannot reopen a completed match"}), 409

    scheduled_time_str = data.get("scheduled_time")
    if scheduled_time_str:
        try:
            match.scheduled_time = datetime.fromisoformat(scheduled_time_str.replace("Z", "+00:00"))
        except ValueError:
            pass

    if action_type == "pending":
        match.status = "pending"
        match.winner_id = None
        match.score1 = None
        match.score2 = None
        match.completed_at = None
        db.session.commit()
        return jsonify({"success": True, "message": "Match set to pending"}), 200

    # Parse scores
    try:
        # In this simplified API version, we expect the frontend to send parsed scores.
        # e.g., "6(7)", "4"
        if match.status != "completed":
            from app.services.utils.scheduler import check_match_progression_allowed

            allowed, reason = check_match_progression_allowed(match)
            if not allowed:
                return jsonify({"success": False, "message": reason}), 400

        from app.services.utils.validation import blank_to_none

        score1 = blank_to_none(data.get("score1"))
        score2 = blank_to_none(data.get("score2"))

        prev_score1, prev_score2 = match.score1, match.score2
        match.score1 = score1
        match.score2 = score2

        if action_type == "live_score":
            match.status = "in_progress"
            match.winner_id = None
            db.session.commit()
            return jsonify({"success": True, "message": "Live score updated"}), 200

        elif action_type == "complete_match":
            raw_winner_id = data.get("winner_id")
            if raw_winner_id is None:
                db.session.rollback()
                return jsonify({"success": False, "message": "Winner ID required"}), 400
            try:
                winner_id = int(raw_winner_id)
            except (TypeError, ValueError):
                db.session.rollback()
                return jsonify({"success": False, "message": "Invalid winner_id"}), 400

            valid_participants = {
                pid for pid in (match.participant1_id, match.participant2_id) if pid is not None
            }
            if winner_id not in valid_participants:
                db.session.rollback()
                return jsonify(
                    {
                        "success": False,
                        "message": "winner_id must be participant1_id or participant2_id of this match",
                    }
                ), 400

            was_completed = match.status == "completed"
            prev_winner_id = match.winner_id
            if was_completed:
                from app.domain.models import MatchScoreRevision

                reason = data.get("reason") or data.get("edit_reason") or "Score revised via API"
                revision = MatchScoreRevision(
                    match_id=match.id,
                    edited_by_id=conflict_user.id if conflict_user else None,
                    previous_score1=prev_score1,
                    previous_score2=prev_score2,
                    previous_winner_id=prev_winner_id,
                    new_score1=score1,
                    new_score2=score2,
                    new_winner_id=winner_id,
                    reason=reason,
                    created_at=now_utc(),
                )
                db.session.add(revision)

            match.winner_id = winner_id
            match.status = "completed"
            match.completed_at = now_utc()
            db.session.commit()

            if not was_completed:
                update_live_player_stats(match)
            elif prev_winner_id and prev_winner_id != winner_id:
                from app.domain.models import Participant, Player

                for part_id, won_delta, lost_delta in (
                    (prev_winner_id, -1, 1),
                    (winner_id, 1, -1),
                ):
                    part = db.session.get(Participant, part_id)
                    if not part:
                        continue
                    for pid in (part.player_id, part.player2_id):
                        if pid:
                            pl = db.session.get(Player, pid)
                            if pl:
                                pl.matches_won = max(0, (pl.matches_won or 0) + won_delta)
                                pl.matches_lost = max(0, (pl.matches_lost or 0) + lost_delta)

            fmt = get_format(match.category.format)
            if fmt:
                fmt.advance_match(match, match.category, winner_id)

            db.session.commit()

            if match.category.format in ["group_stage", "round_robin"]:
                recalculate_all_group_stats(match.category_id)

            return jsonify({"success": True, "message": "Match completed"}), 200

    except Exception as e:
        db.session.rollback()
        return jsonify({"success": False, "message": str(e)}), 500
