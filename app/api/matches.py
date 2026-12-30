from app.services.utils.time_utils import now_utc
import logging
from flask import request, jsonify
from flask_jwt_extended import jwt_required, get_jwt_identity, get_jwt
from . import api_bp
from app.core.security import check_court_pin_match_scope
from app.domain.models import Match, User, db
from app.domain.schemas import matches_schema
from app.services.format_engine import get_format
from app.services.leaderboard import update_live_player_stats, recalculate_all_group_stats
from app.services.tennis_logic import validate_api_match_scores
from datetime import datetime

logger = logging.getLogger(__name__)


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

    if not user and court_pin_staff_id and not check_court_pin_match_scope(match, staff):
        return jsonify(
            {
                "success": False,
                "message": "Forbidden: Court PIN is restricted to its assigned court",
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
    if not user and court_pin_staff_id and data.get("scheduled_time"):
        return jsonify(
            {
                "success": False,
                "message": "Forbidden: Court PIN users cannot modify scheduled_time",
            }
        ), 403

    raw_lock_version = data.get("lock_version")
    if raw_lock_version is None or isinstance(raw_lock_version, bool):
        return jsonify({"success": False, "message": "lock_version is required"}), 400
    try:
        client_lock_version = int(raw_lock_version)
    except (TypeError, ValueError):
        return jsonify({"success": False, "message": "Invalid lock_version"}), 400

    # Determine action type (pending, live_score, complete_match)
    action_type = data.get("action_type", "complete_match")
    if action_type not in ("pending", "live_score", "complete_match"):
        return jsonify({"success": False, "message": f"Invalid action_type: '{action_type}'"}), 400

    if match.status == "completed" and action_type in ("pending", "live_score"):
        return jsonify({"success": False, "message": "Cannot reopen a completed match"}), 409

    scheduled_time_str = data.get("scheduled_time")
    if scheduled_time_str:
        try:
            match.scheduled_time = datetime.fromisoformat(scheduled_time_str.replace("Z", "+00:00"))
        except ValueError:
            pass

    updated_rows = (
        Match.query.filter(Match.id == match.id, Match.lock_version == client_lock_version)
        .update({"lock_version": client_lock_version + 1}, synchronize_session=False)
    )
    if updated_rows == 0:
        db.session.rollback()
        return jsonify(
            {
                "success": False,
                "message": "Conflict: Match was updated by another official. Please refresh.",
            }
        ), 409
    db.session.refresh(match)

    if action_type == "pending":
        match.status = "pending"
        match.winner_id = None
        match.score1 = None
        match.score2 = None
        match.completed_at = None
        db.session.commit()
        return jsonify({"success": True, "message": "Match set to pending"}), 200

    # Parse and validate scores
    try:
        if match.status != "completed":
            from app.services.utils.scheduler import check_match_progression_allowed

            allowed, reason = check_match_progression_allowed(match)
            if not allowed:
                db.session.rollback()
                return jsonify({"success": False, "message": reason}), 400

        from app.services.utils.validation import blank_to_none

        score1 = blank_to_none(data.get("score1"))
        score2 = blank_to_none(data.get("score2"))
        outcome_type = (data.get("outcome_type") or "normal").strip().lower()

        if action_type == "live_score":
            try:
                validate_api_match_scores(
                    match, score1, score2, None, action_type="live_score", outcome_type=outcome_type
                )
            except ValueError as ve:
                db.session.rollback()
                return jsonify({"success": False, "message": str(ve)}), 400

            match.score1 = score1
            match.score2 = score2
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

            try:
                validate_api_match_scores(
                    match,
                    score1,
                    score2,
                    winner_id,
                    action_type="complete_match",
                    outcome_type=outcome_type,
                )
            except ValueError as ve:
                db.session.rollback()
                return jsonify({"success": False, "message": str(ve)}), 400

            prev_score1, prev_score2 = match.score1, match.score2
            was_completed = match.status == "completed"
            prev_winner_id = match.winner_id

            fmt = get_format(match.category.format)
            if (
                was_completed
                and prev_winner_id != winner_id
                and fmt
                and hasattr(fmt, "has_completed_downstream_matches")
                and fmt.has_completed_downstream_matches(match, match.category, winner_id)
                and not data.get("confirm_downstream_reset")
            ):
                db.session.rollback()
                return jsonify(
                    {
                        "success": False,
                        "message": "Confirmation required: Changing the winner will reset completed downstream matches.",
                    }
                ), 409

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

            match.score1 = score1
            match.score2 = score2
            match.winner_id = winner_id
            match.status = "completed"
            match.completed_at = now_utc()

            if not was_completed:
                update_live_player_stats(match, commit=False)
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

            if fmt:
                fmt.advance_match(match, match.category, winner_id)

            if match.category.format in ["group_stage", "round_robin"]:
                recalculate_all_group_stats(match.category_id)

            db.session.commit()
            return jsonify({"success": True, "message": "Match completed"}), 200

    except Exception:
        logger.exception("Error reporting match %s via API", match_id)
        db.session.rollback()
        return jsonify({"success": False, "message": "An error occurred while reporting match score."}), 500
