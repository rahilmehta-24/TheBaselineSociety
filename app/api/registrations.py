from app.services.utils.time_utils import now_utc
import logging
from flask import request, jsonify
from flask_jwt_extended import jwt_required, get_jwt_identity
from . import api_bp
from app.services.utils.validation import validate_partner_name, validate_transaction_id
from app.domain.models import (
    db,
    Tournament,
    Category,
    Player,
    Participant,
    Registration,
    TournamentStaff,
    User,
)
from app.domain.schemas import registration_schema, registrations_schema

logger = logging.getLogger(__name__)


@api_bp.route("/tournaments/<slug>/register", methods=["POST"])
@jwt_required()
def register_for_tournament(slug):
    """Register a player for a tournament category via mobile app."""
    current_user_id = int(get_jwt_identity())
    tournament = Tournament.query.filter_by(url_slug=slug).first_or_404()

    if not getattr(tournament, "is_published", True):
        return jsonify({"success": False, "message": "Tournament is not published"}), 400

    reg_status = getattr(tournament, "registration_status", None)
    is_open = (
        reg_status == "OPEN" or tournament.status in ["registration", "setup", "in_progress"]
    ) and reg_status != "CLOSED"
    if not is_open:
        return jsonify({"success": False, "message": "Tournament registration is closed"}), 400

    now = now_utc()
    if tournament.registration_opens_at and tournament.registration_opens_at > now:
        return jsonify(
            {"success": False, "message": "Tournament registration has not opened yet"}
        ), 400

    if tournament.registration_closes_at and tournament.registration_closes_at < now:
        return jsonify(
            {"success": False, "message": "Tournament registration deadline has passed"}
        ), 400

    data = request.get_json() or {}
    category_id = data.get("category_id")
    player_id = data.get("player_id")

    if not category_id or not player_id:
        return jsonify({"success": False, "message": "category_id and player_id are required"}), 400

    category = Category.query.filter_by(id=category_id, tournament_id=tournament.id).first()
    if not category:
        return jsonify({"success": False, "message": "Invalid category for this tournament"}), 400

    if (
        not getattr(category, "is_registration_open", True)
        or getattr(category, "registration_status", "OPEN") != "OPEN"
    ):
        return jsonify(
            {"success": False, "message": f"Registration for category '{category.name}' is closed"}
        ), 400

    if category.max_participants:
        current_parts = Participant.query.filter_by(category_id=category.id).count()
        pending_regs = Registration.query.filter_by(category_id=category.id, status="pending").count()
        if (current_parts + pending_regs) >= category.max_participants:
            return jsonify(
                {
                    "success": False,
                    "message": f"Category '{category.name}' has reached maximum participant capacity",
                }
            ), 400

    player = db.session.get(Player, player_id)
    if not player:
        return jsonify({"success": False, "message": "Player profile not found"}), 404

    caller = db.session.get(User, current_user_id)
    is_authorized = player.user_id == current_user_id or (
        caller and (caller.role == "superadmin" or tournament.user_id == caller.id)
    )
    if not is_authorized:
        return jsonify(
            {
                "success": False,
                "message": "Forbidden: You may only register player profiles associated with your account",
            }
        ), 403

    payment_method = (data.get("payment_method") or "online").strip().lower()
    if payment_method == "cash":
        return jsonify(
            {
                "success": False,
                "message": "Cash payment is no longer supported. Please use online payment.",
            }
        ), 400
    if payment_method not in ["online", "free"]:
        payment_method = "online"

    raw_player2_id = data.get("player2_id")
    player2_id = None
    if raw_player2_id is not None and str(raw_player2_id).strip() != "":
        try:
            player2_id = int(raw_player2_id)
        except (TypeError, ValueError):
            return jsonify({"success": False, "message": "Invalid player2_id"}), 400

        if player2_id == player.id:
            return jsonify(
                {"success": False, "message": "Partner cannot be the same as primary player"}
            ), 400

        player2 = db.session.get(Player, player2_id)
        if not player2:
            return jsonify({"success": False, "message": "Partner player profile not found"}), 404

        is_p2_authorized = player2.user_id == current_user_id or (
            caller and (caller.role == "superadmin" or tournament.user_id == caller.id)
        )
        if not is_p2_authorized:
            return jsonify(
                {
                    "success": False,
                    "message": "Forbidden: You cannot attach another user's player profile as partner",
                }
            ), 403

    # Duplicate check (active pending/approved across both player_id and player2_id)
    check_ids = [player.id]
    if player2_id is not None:
        check_ids.append(player2_id)

    existing_reg = Registration.query.filter(
        Registration.tournament_id == tournament.id,
        Registration.category_id == category_id,
        Registration.status.in_(("pending", "approved")),
        db.or_(
            Registration.player_id.in_(check_ids),
            Registration.player2_id.in_(check_ids),
        ),
    ).first()
    existing_part = Participant.query.filter(
        Participant.tournament_id == tournament.id,
        Participant.category_id == category_id,
        db.or_(
            Participant.player_id.in_(check_ids),
            Participant.player2_id.in_(check_ids),
        ),
    ).first()
    if existing_reg or existing_part:
        return jsonify(
            {"success": False, "message": "Player or partner is already registered for this category"}
        ), 409

    expected_fee = float(
        getattr(
            category,
            "team_entry_fee",
            (category.entry_fee or 0.0) * (2 if getattr(category, "is_doubles", False) else 1),
        )
    )

    if expected_fee > 0 and payment_method == "free":
        return jsonify(
            {
                "success": False,
                "message": "This category requires an entry fee. Free registration is not permitted.",
            }
        ), 400

    if expected_fee > 0 and not tournament.payment_upi_id:
        return jsonify(
            {
                "success": False,
                "message": "Online payment is not configured for this tournament yet.",
            }
        ), 400

    amount_due = expected_fee

    # Require email and mobile number for notifications
    req_email = (
        data.get("email")
        or (player.email if player else None)
        or (caller.email if caller else "")
        or ""
    ).strip()
    req_mobile = (
        data.get("mobile")
        or data.get("contact_number")
        or (player.contact_number if player else None)
        or (getattr(caller, "phone_number", None) if caller else "")
        or ""
    ).strip()

    from app.services.utils.validation import validate_email, validate_mobile

    ok, clean_email = validate_email(req_email, required=True, field_name="Email Address")
    if not ok:
        return jsonify({"success": False, "message": clean_email}), 400

    ok, clean_mobile = validate_mobile(req_mobile, required=True, field_name="Mobile Number")
    if not ok:
        return jsonify({"success": False, "message": clean_mobile}), 400

    if player:
        if not player.email:
            player.email = clean_email
        if not player.contact_number:
            player.contact_number = clean_mobile

    transaction_id = (data.get("transaction_id") or "").strip()
    if expected_fee > 0:
        ok, tx_res = validate_transaction_id(transaction_id, required=True)
        if not ok:
            return jsonify({"success": False, "message": tx_res}), 400
        transaction_id = tx_res
    else:
        payment_method = "free"
        transaction_id = None
    partner_name = (data.get("partner_name") or "").strip() or None
    partner_mobile = (data.get("partner_mobile") or "").strip() or None
    if partner_mobile:
        ok_pmob, clean_pmob = validate_mobile(
            partner_mobile, required=False, field_name="Partner Mobile"
        )
        if not ok_pmob:
            return jsonify({"success": False, "message": clean_pmob}), 400
        partner_mobile = clean_pmob

    needs_partner = bool(getattr(category, "requires_partner_registration", False))
    if needs_partner:
        ok, clean_pname = validate_partner_name(
            partner_name,
            primary_player_name=player.name,
            category_name=category.name,
            required=True,
        )
        if not ok:
            return jsonify({"success": False, "message": clean_pname}), 400
        partner_name = clean_pname
    elif partner_name:
        ok, clean_pname = validate_partner_name(
            partner_name,
            primary_player_name=player.name,
            category_name=category.name,
            required=False,
        )
        if not ok:
            return jsonify({"success": False, "message": clean_pname}), 400
        partner_name = clean_pname

    payment_status = "pending"
    if payment_method == "free":
        payment_status = "paid"

    from app.domain.models import AcademyMember

    active_mem = AcademyMember.query.filter_by(
        user_id=current_user_id, membership_status="ACTIVE"
    ).first()
    academy_snapshot_id = active_mem.academy_id if active_mem else None

    from app.services.academy_service import resolve_registration_academy_choice

    academy_choice = str(data.get("academy_choice") or data.get("academy_id") or "").strip()
    other_academy_name = (data.get("other_academy_name") or "").strip()
    other_academy_city = (data.get("other_academy_city") or "").strip()
    guardian_data = data.get("guardian_data")

    try:
        resolved_snapshot_id, resolved_academy_name, offer_transfer = (
            resolve_registration_academy_choice(
                user_id=current_user_id,
                player=player,
                tournament=tournament,
                academy_choice=academy_choice,
                other_academy_name=other_academy_name,
                other_academy_city=other_academy_city,
                guardian_data=guardian_data,
            )
        )
    except ValueError as e:
        return jsonify({"success": False, "message": str(e)}), 400

    if resolved_snapshot_id is not None:
        academy_snapshot_id = resolved_snapshot_id

    reusable_reg = Registration.query.filter(
        Registration.tournament_id == tournament.id,
        Registration.category_id == category.id,
        Registration.player_id == player.id,
        Registration.status.in_(("rejected", "cancelled")),
    ).first()
    if reusable_reg:
        registration = reusable_reg
        registration.user_id = current_user_id
        registration.player2_id = player2_id
        registration.partner_name = partner_name
        registration.partner_mobile = partner_mobile
        registration.status = "pending"
        registration.payment_status = payment_status
        registration.amount_due = amount_due
        registration.transaction_id = transaction_id
        registration.payment_method = payment_method
        registration.academy_id_snapshot = academy_snapshot_id
    else:
        registration = Registration(
            tournament_id=tournament.id,
            category_id=category.id,
            user_id=current_user_id,
            player_id=player.id,
            player2_id=player2_id,
            partner_name=partner_name,
            partner_mobile=partner_mobile,
            status="pending",
            payment_status=payment_status,
            amount_due=amount_due,
            transaction_id=transaction_id,
            payment_method=payment_method,
            academy_id_snapshot=academy_snapshot_id,
        )
        db.session.add(registration)
    db.session.commit()

    # Dispatch email notifications to Player, Organizer, and Superadmin
    try:
        from app.services.email_service import notify_registration_created

        notify_registration_created(registration.id)
    except Exception as e:
        logger.error("[API] Failed to dispatch registration email notification: %s", e)

    return jsonify(
        {
            "success": True,
            "message": "Registration submitted successfully",
            "registration": registration_schema.dump(registration),
            "offer_transfer": offer_transfer,
            "selected_academy_id": resolved_snapshot_id,
            "selected_academy_name": resolved_academy_name,
        }
    ), 201


@api_bp.route("/registrations/<int:registration_id>/review", methods=["POST"])
@jwt_required()
def review_registration(registration_id):
    """Tournament organizer/admin reviews and approves or rejects a registration."""
    current_user_id = int(get_jwt_identity())
    user = db.session.get(User, current_user_id)
    if not user:
        return jsonify({"success": False, "message": "Unauthorized"}), 403

    reg = Registration.query.get_or_404(registration_id)
    tournament = reg.tournament

    # Verify authorization
    is_staff = False
    staff = TournamentStaff.query.filter_by(tournament_id=tournament.id, user_id=user.id).first()
    if staff and staff.role in ("manager", "official"):
        is_staff = True

    if user.role != "superadmin" and tournament.user_id != user.id and not is_staff:
        return jsonify(
            {
                "success": False,
                "message": "Forbidden: Only tournament organizers can review entries",
            }
        ), 403

    data = request.get_json() or {}
    status = data.get("status", "").strip().lower()
    if status not in ["approved", "rejected"]:
        return jsonify(
            {"success": False, "message": "Status must be 'approved' or 'rejected'"}
        ), 400

    if "payment_status" in data:
        raw_ps = data.get("payment_status")
        if not isinstance(raw_ps, str) or not raw_ps.strip():
            return jsonify(
                {
                    "success": False,
                    "message": "Invalid payment_status. Must be one of: pending, paid, free, refunded",
                }
            ), 400
        payment_status = raw_ps.strip().lower()
        if payment_status not in ("pending", "paid", "free", "refunded"):
            return jsonify(
                {
                    "success": False,
                    "message": "Invalid payment_status. Must be one of: pending, paid, free, refunded",
                }
            ), 400
    else:
        payment_status = (reg.payment_status or "pending").strip().lower()

    payment_method = (data.get("payment_method") or reg.payment_method or "online").strip().lower()
    if payment_method not in ["online", "free"]:
        payment_method = "online"

    if status == "approved" and reg.category_id:
        try:
            locked_cat = (
                Category.query.filter_by(id=reg.category_id).with_for_update().first()
            )
        except Exception:
            locked_cat = db.session.get(Category, reg.category_id)

        check_ids = [pid for pid in (reg.player_id, reg.player2_id) if pid]
        existing_part = Participant.query.filter(
            Participant.tournament_id == tournament.id,
            Participant.category_id == reg.category_id,
            db.or_(
                Participant.player_id.in_(check_ids),
                Participant.player2_id.in_(check_ids),
            ),
        ).first()
        if (
            not existing_part
            and locked_cat
            and locked_cat.max_participants
            and Participant.query.filter_by(category_id=reg.category_id).count()
            >= locked_cat.max_participants
        ):
            db.session.rollback()
            return jsonify(
                {
                    "success": False,
                    "message": f"Category '{locked_cat.name}' has reached maximum participant capacity",
                }
            ), 409

    reg.status = status
    reg.payment_status = payment_status
    if payment_method:
        reg.payment_method = payment_method

    if status == "approved":
        # Add participant to category if not already exists
        participant_name = (
            f"{reg.player.name}{' / ' + reg.partner_name if reg.partner_name else ''}"
        )
        existing_part = Participant.query.filter(
            Participant.tournament_id == tournament.id,
            Participant.category_id == reg.category_id,
            db.or_(
                Participant.player_id == reg.player_id,
                Participant.player2_id == reg.player_id,
            ),
        ).first()

        if not existing_part:
            participant = Participant(
                tournament_id=tournament.id,
                category_id=reg.category_id,
                name=participant_name,
                player_id=reg.player_id,
                player2_id=reg.player2_id,
                partner_name=reg.partner_name,
                partner_mobile=reg.partner_mobile,
                email=reg.player.email or "",
                mobile=reg.player.contact_number or "",
                gender=reg.player.gender or "",
                dob=reg.player.dob,
                payment_status=payment_status,
                payment_method=payment_method,
            )
            db.session.add(participant)

        # Notify player via notification service
        try:
            from app.services.notification_service import notify_registration_status

            notify_registration_status(reg, "approved")
        except Exception:
            pass

    elif status == "rejected":
        existing_part = Participant.query.filter_by(
            tournament_id=tournament.id, category_id=reg.category_id, player_id=reg.player_id
        ).first()
        if existing_part:
            from app.domain.models import Match

            has_matches = Match.query.filter(
                Match.category_id == reg.category_id,
                db.or_(
                    Match.participant1_id == existing_part.id,
                    Match.participant2_id == existing_part.id,
                ),
            ).first()
            if has_matches:
                db.session.rollback()
                return jsonify(
                    {
                        "success": False,
                        "message": "Cannot reject an approved registration after matches have been generated for this participant",
                    }
                ), 409
            db.session.delete(existing_part)

        reason = data.get("reason", "Entry could not be accepted")
        try:
            from app.services.notification_service import notify_registration_status

            notify_registration_status(reg, "rejected", reason=reason)
        except Exception:
            pass

    db.session.commit()
    return jsonify(
        {
            "success": True,
            "message": f"Registration {status}",
            "registration": registration_schema.dump(reg),
        }
    ), 200


@api_bp.route("/users/my-registrations", methods=["GET"])
@jwt_required()
def get_my_registrations():
    """Return all tournament registrations for the currently authenticated user."""
    current_user_id = int(get_jwt_identity())
    user = db.session.get(User, current_user_id)
    if (
        not user
        or user.username == "anonymous_registrations"
        or user.email in ("anonymous@tourneypro.com", "anonymous@thebaselinesociety.com")
    ):
        return jsonify({"success": False, "message": "Forbidden"}), 403

    registrations = (
        Registration.query.filter_by(user_id=current_user_id)
        .order_by(Registration.created_at.desc())
        .all()
    )

    return jsonify(
        {"success": True, "registrations": registrations_schema.dump(registrations)}
    ), 200


@api_bp.route("/tournaments/<slug>/registrations", methods=["GET"])
@jwt_required()
def get_tournament_registrations(slug):
    """Organizer view: return all registrations for this tournament."""
    current_user_id = int(get_jwt_identity())
    user = db.session.get(User, current_user_id)
    tournament = Tournament.query.filter_by(url_slug=slug).first_or_404()

    is_staff = False
    if user:
        staff = TournamentStaff.query.filter_by(
            tournament_id=tournament.id, user_id=user.id
        ).first()
        if staff and staff.role in ("manager", "official"):
            is_staff = True

    if user.role != "superadmin" and tournament.user_id != user.id and not is_staff:
        return jsonify({"success": False, "message": "Forbidden"}), 403

    status_filter = request.args.get("status")
    query = Registration.query.filter_by(tournament_id=tournament.id)
    if status_filter:
        query = query.filter_by(status=status_filter)

    registrations = query.order_by(Registration.created_at.desc()).all()
    return jsonify(
        {"success": True, "registrations": registrations_schema.dump(registrations)}
    ), 200
