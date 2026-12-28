"""
REST API Endpoints for Academies, Verification, Search Picker, Hub, and Guardian Consent
The Baseline Society
"""

from flask import jsonify, request
from flask_jwt_extended import get_jwt_identity, jwt_required

from app import db
from app.api import api_bp
from app.domain.constants import (
    ACADEMY_ROLE_MEMBER,
    PERM_PLATFORM_ACADEMIES_VERIFY,
    PERM_PLATFORM_ACADEMIES_VIEW,
)
from app.domain.models import (
    Academy,
    AcademyAnnouncement,
    AcademyApplication,
    AcademyBatch,
    AcademyMember,
    Tournament,
    User,
)
from app.services.academy_service import (
    add_academy_member,
    confirm_guardian_consent,
    find_close_academy_matches,
    leave_academy_membership,
    review_academy_application,
    submit_academy_application,
    transfer_user_academy_membership,
)
from app.services.rbac_service import has_permission
from app.services.utils.rate_limiter import check_rate_limit, get_client_ip


def _serialize_academy(academy: Academy, include_internal: bool = False) -> dict:
    data = {
        "id": academy.id,
        "name": academy.name,
        "url_slug": academy.url_slug,
        "description": academy.description,
        "status": academy.status,
        "city": academy.city,
        "state": academy.state,
        "country": academy.country,
        "sports_offered": academy.sports_offered,
        "website_url": academy.website_url,
        "created_at": academy.created_at.isoformat() if academy.created_at else None,
    }
    if include_internal:
        data["owner_id"] = academy.owner_id
    return data


def _serialize_application(app_rec: AcademyApplication) -> dict:
    return {
        "id": app_rec.id,
        "applicant_id": app_rec.applicant_id,
        "applicant_username": app_rec.applicant.username if app_rec.applicant else None,
        "name": app_rec.name,
        "description": app_rec.description,
        "address": app_rec.address,
        "city": app_rec.city,
        "state": app_rec.state,
        "country": app_rec.country,
        "contact_email": app_rec.contact_email,
        "contact_phone": app_rec.contact_phone,
        "sports_offered": app_rec.sports_offered,
        "website_url": app_rec.website_url,
        "status": app_rec.status,
        "reviewed_by_id": app_rec.reviewed_by_id,
        "reviewed_at": app_rec.reviewed_at.isoformat() if app_rec.reviewed_at else None,
        "rejection_reason": app_rec.rejection_reason,
        "academy_id": app_rec.academy_id,
        "created_at": app_rec.created_at.isoformat() if app_rec.created_at else None,
    }


def _enforce_rate_limit(key_prefix: str, max_requests: int = 30, window_seconds: int = 60):
    client_ip = get_client_ip()
    allowed, retry_after = check_rate_limit(
        f"{key_prefix}_{client_ip}", max_requests=max_requests, window_seconds=window_seconds
    )
    if not allowed:
        return jsonify({"error": f"Rate limit exceeded. Retry after {retry_after}s."}), 429
    return None


@api_bp.route("/academies", methods=["GET"])
def list_academies():
    """Returns all verified active academies (public fields only)."""
    q = (request.args.get("q") or "").strip()
    city = (request.args.get("city") or "").strip()
    query = Academy.query.filter_by(status="ACTIVE")
    if q:
        query = query.filter(Academy.name.ilike(f"%{q}%"))
    if city:
        query = query.filter(db.func.lower(Academy.city) == city.lower())
    academies = query.order_by(Academy.created_at.desc()).all()
    return jsonify([_serialize_academy(a) for a in academies]), 200


@api_bp.route("/academies/search", methods=["GET"])
def search_academies_picker():
    """Search ACTIVE and UNVERIFIED academies for the registration academy picker."""
    limited = _enforce_rate_limit("api_acad_search", max_requests=60, window_seconds=60)
    if limited:
        return limited
    q = (request.args.get("q") or "").strip()
    city = (request.args.get("city") or "").strip()
    matches = find_close_academy_matches(q, city=city or None, limit=15)
    return jsonify([_serialize_academy(a) for a in matches]), 200


@api_bp.route("/academies/<int:academy_id>", methods=["GET"])
def get_academy(academy_id: int):
    """Retrieve public details for a single verified active academy."""
    academy = db.session.get(Academy, academy_id)
    if not academy or academy.status != "ACTIVE":
        return jsonify({"error": "Academy not found or not active"}), 404
    return jsonify(_serialize_academy(academy)), 200


@api_bp.route("/academies/<int:academy_id>/hub", methods=["GET"])
def get_academy_hub(academy_id: int):
    """Returns structured hub data (overview, batches, events, notices) for web/mobile."""
    academy = db.session.get(Academy, academy_id)
    if not academy or academy.status != "ACTIVE":
        return jsonify({"error": "Academy not found or not active"}), 404

    batches = (
        AcademyBatch.query.filter_by(academy_id=academy.id, is_active=True)
        .order_by(AcademyBatch.start_time.asc())
        .all()
    )
    tournaments = (
        Tournament.query.filter_by(academy_id=academy.id, is_internal=False)
        .order_by(Tournament.created_at.desc())
        .limit(20)
        .all()
    )
    notices = (
        AcademyAnnouncement.query.filter_by(academy_id=academy.id)
        .order_by(AcademyAnnouncement.created_at.desc())
        .limit(10)
        .all()
    )
    active_count = AcademyMember.query.filter_by(
        academy_id=academy.id, membership_status="ACTIVE"
    ).count()

    return jsonify(
        {
            "academy": _serialize_academy(academy),
            "active_member_count": active_count,
            "batches": [
                {
                    "id": b.id,
                    "name": b.name,
                    "days_of_week": b.days_of_week,
                    "start_time": b.start_time.strftime("%H:%M"),
                    "end_time": b.end_time.strftime("%H:%M"),
                }
                for b in batches
            ],
            "events": [
                {
                    "id": t.id,
                    "name": t.name,
                    "url_slug": t.url_slug,
                    "status": t.status,
                    "start_date": t.start_date.isoformat() if t.start_date else None,
                }
                for t in tournaments
            ],
            "notices": [
                {
                    "id": n.id,
                    "title": n.title,
                    "content": n.content,
                    "created_at": n.created_at.isoformat() if n.created_at else None,
                }
                for n in notices
            ],
        }
    ), 200


@api_bp.route("/academies/apply", methods=["POST"])
@jwt_required()
def apply_academy():
    """Submit a formal academy verification application."""
    limited = _enforce_rate_limit("api_acad_apply", max_requests=10, window_seconds=300)
    if limited:
        return limited
    user_id = int(get_jwt_identity())
    data = request.get_json() or {}

    try:
        app_rec = submit_academy_application(
            user_id, data, claim_academy_id=data.get("claim_academy_id")
        )
        return jsonify(
            {
                "message": "Academy verification application submitted successfully.",
                "application": _serialize_application(app_rec),
            }
        ), 201
    except ValueError as e:
        return jsonify({"error": str(e)}), 400


@api_bp.route("/academies/my-application", methods=["GET"])
@jwt_required()
def get_my_application():
    """Fetch the authenticated user's latest academy application."""
    user_id = int(get_jwt_identity())
    app_rec = (
        AcademyApplication.query.filter_by(applicant_id=user_id)
        .order_by(AcademyApplication.created_at.desc())
        .first()
    )
    if not app_rec:
        return jsonify({"application": None}), 200
    return jsonify({"application": _serialize_application(app_rec)}), 200


@api_bp.route("/academies/guardian-consent/confirm", methods=["POST"])
def api_confirm_guardian_consent():
    """Confirm verifiable parental consent via link token or OTP."""
    limited = _enforce_rate_limit("api_guardian_consent", max_requests=20, window_seconds=300)
    if limited:
        return limited
    data = request.get_json() or {}
    token = data.get("token", "")
    try:
        consent = confirm_guardian_consent(token)
        return jsonify(
            {
                "message": "Parental consent confirmed.",
                "consent_id": consent.id,
                "consented_at": consent.consented_at.isoformat() if consent.consented_at else None,
            }
        ), 200
    except ValueError as e:
        return jsonify({"error": str(e)}), 400


@api_bp.route("/admin/academies/applications", methods=["GET"])
@jwt_required()
def platform_list_applications():
    """Platform Superadmin / Support view of all academy verification applications."""
    user_id = int(get_jwt_identity())
    user = db.session.get(User, user_id)
    if not user or not has_permission(user, PERM_PLATFORM_ACADEMIES_VIEW):
        return jsonify({"error": "Forbidden"}), 403

    status_filter = request.args.get("status")
    query = AcademyApplication.query
    if status_filter:
        query = query.filter_by(status=status_filter.upper())
    applications = query.order_by(AcademyApplication.created_at.desc()).all()
    return jsonify([_serialize_application(a) for a in applications]), 200


@api_bp.route("/admin/academies/applications/<int:app_id>/review", methods=["POST"])
@jwt_required()
def platform_review_application(app_id: int):
    """Platform Superadmin verifies or rejects an application."""
    user_id = int(get_jwt_identity())
    user = db.session.get(User, user_id)
    if not user or not has_permission(user, PERM_PLATFORM_ACADEMIES_VERIFY):
        return jsonify(
            {"error": "Forbidden: Superadmin permission required to verify academies."}
        ), 403

    data = request.get_json() or {}
    decision = data.get("decision", "").strip().upper()
    rejection_reason = data.get("rejection_reason", "").strip()

    try:
        app_rec, academy = review_academy_application(
            application_id=app_id,
            reviewer_user=user,
            decision=decision,
            rejection_reason=rejection_reason,
        )
        resp = {
            "message": f"Application {decision.lower()} successfully.",
            "application": _serialize_application(app_rec),
        }
        if academy:
            resp["academy"] = _serialize_academy(academy)
        return jsonify(resp), 200
    except (ValueError, PermissionError) as e:
        return jsonify({"error": str(e)}), 400


@api_bp.route("/academies/<int:academy_id>/join", methods=["POST"])
@jwt_required()
def join_academy(academy_id: int):
    """Join an active academy under Single Active Academy Membership."""
    limited = _enforce_rate_limit("api_acad_join", max_requests=20, window_seconds=300)
    if limited:
        return limited
    user_id = int(get_jwt_identity())
    try:
        member = add_academy_member(
            academy_id=academy_id, user_id=user_id, role=ACADEMY_ROLE_MEMBER
        )
        return jsonify(
            {
                "message": "Successfully joined academy.",
                "membership_id": member.id,
                "academy_id": member.academy_id,
                "role": member.role,
                "status": member.membership_status,
            }
        ), 200
    except ValueError as e:
        return jsonify({"error": str(e)}), 400


@api_bp.route("/academies/<int:academy_id>/transfer", methods=["POST"])
@jwt_required()
def transfer_academy(academy_id: int):
    """Transfer active academy membership."""
    limited = _enforce_rate_limit("api_acad_transfer", max_requests=20, window_seconds=300)
    if limited:
        return limited
    user_id = int(get_jwt_identity())
    data = request.get_json() or {}
    reason = data.get("reason", "API requested transfer")
    try:
        member = transfer_user_academy_membership(
            user_id=user_id, target_academy_id=academy_id, reason=reason
        )
        return jsonify(
            {
                "message": "Membership successfully transferred.",
                "membership_id": member.id,
                "academy_id": member.academy_id,
                "status": member.membership_status,
            }
        ), 200
    except ValueError as e:
        return jsonify({"error": str(e)}), 400


@api_bp.route("/academies/<int:academy_id>/leave", methods=["POST"])
@jwt_required()
def leave_academy(academy_id: int):
    """Leave current active academy."""
    limited = _enforce_rate_limit("api_acad_leave", max_requests=20, window_seconds=300)
    if limited:
        return limited
    user_id = int(get_jwt_identity())
    try:
        leave_academy_membership(user_id=user_id, academy_id=academy_id)
        return jsonify({"message": "Successfully left academy."}), 200
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
