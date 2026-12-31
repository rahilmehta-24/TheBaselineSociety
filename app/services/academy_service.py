"""
Academy Management, Verification, Batches, Guardian Consent & Security Service
The Baseline Society
"""

from datetime import date, datetime, time, timedelta
import csv
import hashlib
import re
import secrets
from typing import Any, Dict, List, Optional, Tuple

from app import db
from app.domain.constants import (
    ACADEMY_BATCH_ALLOWED_DURATIONS_MIN,
    ACADEMY_BATCH_CLOSE_HOUR,
    ACADEMY_BATCH_OPEN_HOUR,
    ACADEMY_ROLES,
    ACADEMY_ROLE_COACH,
    ACADEMY_ROLE_MANAGER,
    ACADEMY_ROLE_MEMBER,
    ACADEMY_ROLE_OWNER,
    PERM_ACADEMY_MEMBERS_MANAGE,
    PERM_ACADEMY_OWNERSHIP_TRANSFER,
    PERM_ACADEMY_PROFILE_EDIT,
    PERM_PLATFORM_ACADEMIES_VERIFY,
    PLATFORM_ROLE_SUPERADMIN,
    VALID_GENDERS,
)
from app.domain.models import (
    Academy,
    AcademyApplication,
    AcademyBatch,
    AcademyMember,
    AuditLog,
    GuardianConsent,
    Player,
    Registration,
    Tournament,
    User,
    calculate_age_from_dob,
    determine_age_category,
)
from app.domain.models.academy import normalize_academy_name, validate_http_url
from app.services.rbac_service import can_assign_or_edit_role, has_permission
from app.services.utils.time_utils import now_utc
from app.services.utils.validation import (
    RE_INDIAN_10,
    normalize_gender,
    normalize_phone,
    parse_date_safe,
)

MAX_CSV_BYTES = 1 * 1024 * 1024  # 1 MB
MAX_CSV_ROWS = 200
CSV_ALLOWED_ROLES = (ACADEMY_ROLE_MEMBER, ACADEMY_ROLE_COACH)
FORMULA_TRIGGER_CHARS = ("=", "+", "-", "@", "\t", "\r")


def escape_csv_cell(value: Any) -> str:
    """Escapes spreadsheet formula injection characters in CSV exports."""
    text = "" if value is None else str(value)
    if text and text[0] in FORMULA_TRIGGER_CHARS:
        return "'" + text
    return text


def _normalize_gender(gender_val: Optional[str]) -> str:
    """Normalizes gender string to canonical VALID_GENDERS value or raises ValueError."""
    cleaned = normalize_gender(gender_val)
    if not cleaned or cleaned not in VALID_GENDERS:
        raise ValueError(f"Gender must be one of: {', '.join(VALID_GENDERS)}.")
    return cleaned


def _normalize_10_digit_phone(
    phone_val: Optional[str], field_name: str = "Contact Number", required: bool = False
) -> Optional[str]:
    """Extracts and validates an exact 10-digit mobile number (stripping spaces/dashes/+91)."""
    cleaned = normalize_phone(phone_val)
    if not cleaned:
        if required:
            raise ValueError(f"{field_name} is required.")
        return None
    if not RE_INDIAN_10.match(cleaned):
        raise ValueError(f"{field_name} must be an exact 10-digit mobile number (e.g. 9876543210).")
    return cleaned


def _require_active_academy(academy_id: int) -> Academy:
    """Ensures target academy exists and is ACTIVE for staff write operations."""
    academy = db.session.get(Academy, academy_id)
    if not academy or academy.status != "ACTIVE":
        raise ValueError("Target academy does not exist or is not active.")
    return academy


def _validate_coach_assignment(academy_id: int, assigned_coach_id: Optional[int]) -> Optional[User]:
    """Validates that assigned_coach_id belongs to an active coach/manager/owner in the same academy."""
    if not assigned_coach_id:
        return None
    coach_mem = AcademyMember.query.filter_by(
        academy_id=academy_id,
        user_id=assigned_coach_id,
        membership_status="ACTIVE",
    ).first()
    if not coach_mem or coach_mem.role not in (
        ACADEMY_ROLE_OWNER,
        ACADEMY_ROLE_MANAGER,
        ACADEMY_ROLE_COACH,
    ):
        raise ValueError("Assigned coach must be an active Owner, Manager, or Coach in this academy.")
    return db.session.get(User, assigned_coach_id)


def _validate_batch_assignment(academy_id: int, batch_id: Optional[int]) -> Optional[AcademyBatch]:
    """Validates that batch_id belongs to an active batch in the same academy."""
    if not batch_id:
        return None
    batch = AcademyBatch.query.filter_by(
        id=batch_id, academy_id=academy_id, is_active=True
    ).first()
    if not batch:
        raise ValueError("Selected training batch does not exist or is inactive in this academy.")
    return batch


def _generate_unique_username(full_name: str) -> str:
    """Generates a collision-free username from a full name."""
    base = re.sub(r"[^a-z0-9]+", "_", full_name.lower()).strip("_") or "player"
    base = base[:40]
    candidate = base
    counter = 1
    while User.query.filter_by(username=candidate).first():
        candidate = f"{base}_{counter}"
        counter += 1
    return candidate


def _generate_academy_slug(name: str) -> str:
    """Generates a URL-safe, collision-free slug for an academy."""
    base_slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    if not base_slug:
        base_slug = "academy"
    slug = base_slug
    counter = 1
    while Academy.query.filter_by(url_slug=slug).first():
        slug = f"{base_slug}-{counter}"
        counter += 1
    return slug


def _log_superadmin_override(
    acting_user: Optional[User],
    academy: Academy,
    action_type: str,
    explanation: str,
) -> None:
    """Writes an explicit audit log when a superadmin performs a direct academy override."""
    if acting_user and acting_user.role == PLATFORM_ROLE_SUPERADMIN:
        db.session.add(
            AuditLog(
                user_id=acting_user.id,
                action_type=f"SUPERADMIN_OVERRIDE_{action_type}",
                target_id=academy.id,
                target_name=academy.name,
                reason="Platform Superadmin override",
                explanation=explanation,
            )
        )


def _hash_consent_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def create_guardian_consent_request(
    player: Player,
    academy_id: Optional[int],
    guardian_name: str,
    guardian_relationship: str,
    guardian_phone: Optional[str] = None,
    guardian_email: Optional[str] = None,
    recorded_by_id: Optional[int] = None,
    method: str = "link",
    notice_version: str = "v1.0",
) -> Tuple[GuardianConsent, str]:
    """
    Creates a verifiable parental/guardian consent request for an under-18 player.
    Returns (GuardianConsent, raw_token_or_otp).
    """
    clean_g_name = (guardian_name or "").strip()
    clean_g_rel = (guardian_relationship or "").strip()
    if len(clean_g_name) < 2:
        raise ValueError("Guardian full name is required for players under 18.")
    if not clean_g_rel:
        raise ValueError("Guardian relationship is required for players under 18.")

    clean_g_phone = _normalize_10_digit_phone(guardian_phone, field_name="Guardian Phone")
    clean_g_email = (guardian_email or "").strip().lower() or None
    if clean_g_email and "@" not in clean_g_email:
        raise ValueError("Please enter a valid guardian email address.")
    if not clean_g_phone and not clean_g_email:
        raise ValueError("Guardian phone number or email is required for verifiable consent.")

    norm_method = (method or "link").strip().lower()
    if norm_method not in ("link", "otp"):
        norm_method = "link"

    raw_token = (
        f"{secrets.randbelow(900000) + 100000}"
        if norm_method == "otp"
        else secrets.token_urlsafe(24)
    )
    consent = GuardianConsent(
        player_id=player.id,
        academy_id=academy_id,
        guardian_name=clean_g_name,
        guardian_relationship=clean_g_rel,
        guardian_phone=clean_g_phone,
        guardian_email=clean_g_email,
        recorded_by_id=recorded_by_id,
        token_hash=_hash_consent_token(raw_token),
        expires_at=now_utc() + timedelta(days=7),
        method=norm_method,
        notice_version=notice_version,
        created_at=now_utc(),
    )
    db.session.add(consent)
    db.session.flush()
    return consent, raw_token


def confirm_guardian_consent(raw_token: str) -> GuardianConsent:
    """
    Confirms verifiable parental consent via confirmation link token or OTP.
    Activates any linked PENDING membership if the player has no other ACTIVE membership.
    """
    token = (raw_token or "").strip()
    if not token:
        raise ValueError("Consent token or OTP is required.")

    token_hash = _hash_consent_token(token)
    consent = GuardianConsent.query.filter_by(token_hash=token_hash).first()
    if not consent:
        raise ValueError("Invalid guardian consent token or OTP.")
    if consent.revoked_at is not None:
        raise ValueError("This consent request has been revoked.")
    if consent.consented_at is not None:
        return consent
    if consent.expires_at < now_utc():
        raise ValueError("This guardian consent link or OTP has expired.")

    consent.consented_at = now_utc()
    player = db.session.get(Player, consent.player_id)
    if player and player.user_id and consent.academy_id:
        pending_mem = AcademyMember.query.filter_by(
            academy_id=consent.academy_id,
            user_id=player.user_id,
            membership_status="PENDING",
        ).first()
        if pending_mem:
            other_active = AcademyMember.query.filter_by(
                user_id=player.user_id, membership_status="ACTIVE"
            ).first()
            if not other_active:
                pending_mem.membership_status = "ACTIVE"
                pending_mem.joined_at = now_utc()

    db.session.add(
        AuditLog(
            user_id=consent.recorded_by_id or (player.user_id if player else 0),
            action_type="GUARDIAN_CONSENT_CONFIRMED",
            target_id=consent.id,
            target_name=consent.guardian_name,
            reason="Verifiable parental consent confirmed",
            explanation=f"Consent #{consent.id} confirmed via {consent.method} for player #{consent.player_id}",
        )
    )
    db.session.commit()
    return consent


def has_valid_guardian_consent(player_id: int, academy_id: Optional[int] = None) -> bool:
    """Checks whether an under-18 player has an active, unrevoked guardian consent."""
    query = GuardianConsent.query.filter(
        GuardianConsent.player_id == player_id,
        GuardianConsent.consented_at.isnot(None),
        GuardianConsent.revoked_at.is_(None),
    )
    if academy_id is not None:
        query = query.filter(
            db.or_(GuardianConsent.academy_id == academy_id, GuardianConsent.academy_id.is_(None))
        )
    return query.first() is not None


def submit_academy_application(
    user_id: int, data: Dict[str, Any], claim_academy_id: Optional[int] = None
) -> AcademyApplication:
    """
    Submits a new academy application (or claim for an UNVERIFIED academy) for superadmin review.
    Enforces that applicant cannot have an existing pending application or active academy ownership.
    """
    user = db.session.get(User, user_id)
    if not user:
        raise ValueError("Authenticated applicant user not found.")

    existing_pending = AcademyApplication.query.filter_by(
        applicant_id=user_id, status="PENDING"
    ).first()
    if existing_pending:
        raise ValueError("You already have an academy application pending review.")

    existing_owned = Academy.query.filter_by(owner_id=user_id, status="ACTIVE").first()
    if existing_owned:
        raise ValueError(f"You already own an active academy ({existing_owned.name}).")

    name = (data.get("name") or "").strip()
    if not name or len(name) < 3:
        raise ValueError("Academy name must be at least 3 characters long.")

    contact_email = (data.get("contact_email") or user.email or "").strip().lower()
    if not contact_email or "@" not in contact_email:
        raise ValueError("A valid contact email is required.")

    website_url = validate_http_url(data.get("website_url"))
    claimed_acad = None
    if claim_academy_id:
        claimed_acad = db.session.get(Academy, claim_academy_id)
        if not claimed_acad or claimed_acad.status != "UNVERIFIED":
            raise ValueError("Only unverified academies can be claimed.")

    application = AcademyApplication(
        applicant_id=user_id,
        name=name,
        description=(data.get("description") or "").strip(),
        address=(data.get("address") or "").strip(),
        city=(data.get("city") or "").strip(),
        state=(data.get("state") or "").strip(),
        country=(data.get("country") or "").strip(),
        contact_email=contact_email,
        contact_phone=(data.get("contact_phone") or "").strip(),
        sports_offered=(data.get("sports_offered") or "").strip(),
        website_url=website_url,
        academy_id=claimed_acad.id if claimed_acad else None,
        status="PENDING",
        created_at=now_utc(),
    )
    db.session.add(application)
    db.session.flush()

    db.session.add(
        AuditLog(
            user_id=user_id,
            action_type="ACADEMY_APPLICATION_SUBMITTED",
            target_id=application.id,
            target_name=application.name,
            reason="Academy verification application submitted",
            explanation=f"Applicant {user.username} submitted academy application for '{name}'",
        )
    )
    db.session.commit()
    return application


def review_academy_application(
    application_id: int, reviewer_user: User, decision: str, rejection_reason: Optional[str] = None
) -> Tuple[AcademyApplication, Optional[Academy]]:
    """
    Platform Superadmin reviews an academy application.
    - If APPROVED: Creates or activates Academy and appoints applicant as Academy Owner (never mutating user.role).
    - If REJECTED: Mandatory rejection reason stored.
    """
    if not has_permission(reviewer_user, PERM_PLATFORM_ACADEMIES_VERIFY):
        raise PermissionError("Only Platform Superadmins can verify academy applications.")

    decision_norm = decision.strip().upper()
    if decision_norm not in ("APPROVED", "REJECTED"):
        raise ValueError("Decision must be either 'APPROVED' or 'REJECTED'.")

    app_record = db.session.get(AcademyApplication, application_id)
    if not app_record:
        raise ValueError("Academy application not found.")
    if app_record.status != "PENDING":
        raise ValueError(
            f"Application has already been reviewed (current status: {app_record.status})."
        )

    if decision_norm == "REJECTED":
        reason = (rejection_reason or "").strip()
        if not reason:
            raise ValueError("A rejection reason is mandatory when declining an application.")

        app_record.status = "REJECTED"
        app_record.rejection_reason = reason
        app_record.reviewed_by_id = reviewer_user.id
        app_record.reviewed_at = now_utc()

        db.session.add(
            AuditLog(
                user_id=reviewer_user.id,
                action_type="ACADEMY_APPLICATION_REJECTED",
                target_id=app_record.id,
                target_name=app_record.name,
                reason="Platform Superadmin rejected application",
                explanation=f"Rejection reason: {reason}",
            )
        )
        try:
            from app.services.notification_service import notify_academy_application_status

            notify_academy_application_status(app_record, "REJECTED", reason)
        except Exception:
            pass

        db.session.commit()
        return app_record, None

    # APPROVED Branch (either claiming an UNVERIFIED academy or creating a new ACTIVE academy)
    academy = db.session.get(Academy, app_record.academy_id) if app_record.academy_id else None
    if academy and academy.status == "UNVERIFIED":
        academy.name = app_record.name
        academy.description = app_record.description
        academy.owner_id = app_record.applicant_id
        academy.status = "ACTIVE"
        academy.address = app_record.address
        academy.city = app_record.city
        academy.state = app_record.state
        academy.country = app_record.country
        academy.contact_email = app_record.contact_email
        academy.contact_phone = app_record.contact_phone
        academy.sports_offered = app_record.sports_offered
        academy.website_url = app_record.website_url
        academy.verified_at = now_utc()
        academy.verified_by_id = reviewer_user.id
    else:
        slug = _generate_academy_slug(app_record.name)
        academy = Academy(
            name=app_record.name,
            url_slug=slug,
            description=app_record.description,
            owner_id=app_record.applicant_id,
            status="ACTIVE",
            address=app_record.address,
            city=app_record.city,
            state=app_record.state,
            country=app_record.country,
            contact_email=app_record.contact_email,
            contact_phone=app_record.contact_phone,
            sports_offered=app_record.sports_offered,
            website_url=app_record.website_url,
            verified_at=now_utc(),
            verified_by_id=reviewer_user.id,
            created_at=now_utc(),
        )
        db.session.add(academy)
        db.session.flush()

    existing_memberships = AcademyMember.query.filter_by(
        user_id=app_record.applicant_id, membership_status="ACTIVE"
    ).all()
    for em in existing_memberships:
        if em.academy_id != academy.id:
            em.membership_status = "TRANSFERRED"
            em.left_at = now_utc()

    existing_in_target = AcademyMember.query.filter_by(
        academy_id=academy.id, user_id=app_record.applicant_id
    ).first()
    if existing_in_target:
        existing_in_target.role = ACADEMY_ROLE_OWNER
        existing_in_target.membership_status = "ACTIVE"
        existing_in_target.source = "application"
        existing_in_target.left_at = None
    else:
        db.session.add(
            AcademyMember(
                academy_id=academy.id,
                user_id=app_record.applicant_id,
                role=ACADEMY_ROLE_OWNER,
                membership_status="ACTIVE",
                source="application",
                joined_at=now_utc(),
            )
        )

    app_record.status = "APPROVED"
    app_record.academy_id = academy.id
    app_record.reviewed_by_id = reviewer_user.id
    app_record.reviewed_at = now_utc()

    db.session.add(
        AuditLog(
            user_id=reviewer_user.id,
            action_type="ACADEMY_APPLICATION_APPROVED",
            target_id=academy.id,
            target_name=academy.name,
            reason="Platform Superadmin approved application",
            explanation=f"Academy '{academy.name}' activated with slug '{academy.url_slug}' for owner {app_record.applicant.username}",
        )
    )
    try:
        from app.services.notification_service import notify_academy_application_status

        notify_academy_application_status(app_record, "APPROVED")
    except Exception:
        pass

    db.session.commit()
    return app_record, academy


def get_user_active_academy_membership(user_id: int) -> Optional[AcademyMember]:
    """Retrieves the single active academy membership for the user, if one exists."""
    return AcademyMember.query.filter_by(user_id=user_id, membership_status="ACTIVE").first()


def create_academy_directly(
    creator_user: User,
    data: Dict[str, Any],
    head_coach_email: Optional[str] = None,
    head_coach_name: Optional[str] = None,
    head_coach_phone: Optional[str] = None,
    owner_role: str = ACADEMY_ROLE_OWNER,
) -> Academy:
    """
    Platform Superadmin creates and immediately activates a verified Academy.
    Never mutates user.role.
    """
    if not has_permission(creator_user, PERM_PLATFORM_ACADEMIES_VERIFY):
        raise PermissionError("Only Platform Superadmins can directly create verified academies.")

    name = (data.get("name") or "").strip()
    if not name or len(name) < 3:
        raise ValueError("Academy name must be at least 3 characters long.")

    website_url = validate_http_url(data.get("website_url"))
    clean_acad_phone = _normalize_10_digit_phone(
        data.get("contact_phone"), field_name="Official Contact Phone"
    )
    clean_hc_phone = _normalize_10_digit_phone(
        head_coach_phone, field_name="Owner / Lead Contact Number"
    )
    clean_hc_name = (head_coach_name or "").strip()
    target_email = (head_coach_email or "").strip().lower()
    if target_email and "@" not in target_email:
        raise ValueError("Please enter a valid email address.")

    normalized_owner_role = (owner_role or ACADEMY_ROLE_OWNER).strip().lower()
    if normalized_owner_role in ("head_coach", "admin"):
        normalized_owner_role = ACADEMY_ROLE_MANAGER
    if normalized_owner_role not in (ACADEMY_ROLE_OWNER, ACADEMY_ROLE_MANAGER):
        normalized_owner_role = ACADEMY_ROLE_OWNER

    owner_user = None
    if target_email:
        owner_user = User.query.filter(db.func.lower(User.email) == target_email).first()
    if not owner_user and clean_hc_phone:
        owner_user = User.query.filter_by(phone_number=clean_hc_phone).first()

    if owner_user:
        if clean_hc_name and not owner_user.full_name:
            owner_user.full_name = clean_hc_name
        if clean_hc_phone and not owner_user.phone_number:
            owner_user.phone_number = clean_hc_phone
    elif clean_hc_name or target_email or clean_hc_phone:
        resolved_name = (
            clean_hc_name
            or (target_email.split("@")[0].replace(".", " ").title() if target_email else "")
            or f"Academy Lead {clean_hc_phone}"
        )
        gen_username = _generate_unique_username(resolved_name)
        owner_user = User(
            username=gen_username,
            email=target_email or f"{gen_username}.{secrets.token_hex(3)}@academy.local",
            full_name=resolved_name,
            phone_number=clean_hc_phone,
            role="user",
            registration_intent="user",
            profile_completed=True,
            account_status="ACTIVE",
        )
        owner_user.set_password(secrets.token_urlsafe(16))
        db.session.add(owner_user)
        db.session.flush()
    else:
        owner_user = creator_user

    slug = _generate_academy_slug(name)
    academy = Academy(
        name=name,
        url_slug=slug,
        description=(data.get("description") or "").strip(),
        owner_id=owner_user.id,
        status="ACTIVE",
        address=(data.get("address") or "").strip(),
        city=(data.get("city") or "").strip(),
        state=(data.get("state") or "").strip(),
        country=(data.get("country") or "").strip(),
        contact_email=(data.get("contact_email") or owner_user.email or "").strip().lower(),
        contact_phone=clean_acad_phone or clean_hc_phone or "",
        sports_offered=(data.get("sports_offered") or "Tennis").strip(),
        website_url=website_url,
        verified_at=now_utc(),
        verified_by_id=creator_user.id,
        created_at=now_utc(),
    )
    db.session.add(academy)
    db.session.flush()

    existing_memberships = AcademyMember.query.filter_by(
        user_id=owner_user.id, membership_status="ACTIVE"
    ).all()
    for em in existing_memberships:
        em.membership_status = "TRANSFERRED"
        em.left_at = now_utc()

    db.session.add(
        AcademyMember(
            academy_id=academy.id,
            user_id=owner_user.id,
            role=normalized_owner_role,
            membership_status="ACTIVE",
            source="direct",
            joined_at=now_utc(),
        )
    )
    db.session.add(
        AuditLog(
            user_id=creator_user.id,
            action_type="ACADEMY_CREATED_DIRECTLY",
            target_id=academy.id,
            target_name=academy.name,
            reason="Platform Superadmin created academy directly",
            explanation=(
                f"Academy '{academy.name}' created ACTIVE with slug '{slug}'; "
                f"Lead: {owner_user.username} ({normalized_owner_role})"
            ),
        )
    )
    db.session.commit()
    return academy


def edit_academy_profile(academy_id: int, acting_user: User, data: Dict[str, Any]) -> Academy:
    """Updates academy profile fields. Requires ACTIVE academy and academy.profile.edit."""
    academy = _require_active_academy(academy_id)
    scope = {"academy_id": academy.id, "academy": academy}
    if not has_permission(acting_user, PERM_ACADEMY_PROFILE_EDIT, scope=scope):
        raise PermissionError("You do not have permission to edit this academy profile.")

    if "name" in data and (data["name"] or "").strip():
        clean_name = data["name"].strip()
        if len(clean_name) < 3:
            raise ValueError("Academy name must be at least 3 characters long.")
        academy.name = clean_name
    for field in ("description", "address", "city", "state", "country", "sports_offered"):
        if field in data:
            setattr(academy, field, (data[field] or "").strip())
    if "contact_email" in data:
        email = (data["contact_email"] or "").strip().lower()
        if email and "@" not in email:
            raise ValueError("Please enter a valid contact email.")
        academy.contact_email = email
    if "contact_phone" in data:
        academy.contact_phone = _normalize_10_digit_phone(
            data["contact_phone"], field_name="Contact Phone"
        )
    if "website_url" in data:
        academy.website_url = validate_http_url(data["website_url"])

    _log_superadmin_override(acting_user, academy, "PROFILE_EDIT", f"Updated profile of '{academy.name}'")
    db.session.add(
        AuditLog(
            user_id=acting_user.id,
            action_type="ACADEMY_PROFILE_UPDATED",
            target_id=academy.id,
            target_name=academy.name,
            reason="Updated academy profile",
            explanation=f"Updated profile details for '{academy.name}'",
        )
    )
    db.session.commit()
    return academy


def add_academy_member(
    academy_id: int,
    user_id: int,
    role: str = ACADEMY_ROLE_MEMBER,
    acting_user: Optional[User] = None,
    assigned_coach_id: Optional[int] = None,
    batch_id: Optional[int] = None,
    source: str = "direct",
) -> AcademyMember:
    """
    Enrolls a user into an ACTIVE academy.
    Enforces Single Active Academy Membership and role rank rule when acting_user is provided.
    """
    academy = _require_active_academy(academy_id)
    norm_role = (role or ACADEMY_ROLE_MEMBER).strip().lower()
    if norm_role not in ACADEMY_ROLES:
        raise ValueError(f"Invalid academy role '{role}'.")

    if acting_user:
        scope = {"academy_id": academy.id, "academy": academy}
        if not has_permission(acting_user, PERM_ACADEMY_MEMBERS_MANAGE, scope=scope):
            raise PermissionError("You do not have permission to manage members for this academy.")
        if not can_assign_or_edit_role(acting_user, academy, norm_role):
            raise PermissionError("You can only assign roles strictly below your own role.")

    user = db.session.get(User, user_id)
    if not user:
        raise ValueError("User not found.")

    # Enforce guardian consent for minors (< 18) before creating ACTIVE academy membership
    linked_players = Player.query.filter_by(user_id=user_id).all()
    for lp in linked_players:
        age = lp.age
        if age is not None and age < 18 and not has_valid_guardian_consent(lp.id, academy_id):
            raise PermissionError(
                "Guardian consent is required before a minor can join an academy."
            )

    coach_user = _validate_coach_assignment(academy_id, assigned_coach_id)
    batch = _validate_batch_assignment(academy_id, batch_id)

    active_membership = get_user_active_academy_membership(user_id)
    if active_membership:
        if active_membership.academy_id == academy_id:
            return active_membership
        other_academy = db.session.get(Academy, active_membership.academy_id)
        other_name = (
            other_academy.name if other_academy else f"Academy #{active_membership.academy_id}"
        )
        raise ValueError(
            f"User '{user.username}' is already an active member of '{other_name}'. "
            "A formal transfer or departure is required before joining another academy."
        )

    existing_in_target = AcademyMember.query.filter_by(
        academy_id=academy_id, user_id=user_id
    ).first()
    if existing_in_target:
        existing_in_target.membership_status = "ACTIVE"
        existing_in_target.role = norm_role
        existing_in_target.assigned_coach_id = coach_user.id if coach_user else None
        existing_in_target.batch_id = batch.id if batch else None
        existing_in_target.source = source
        existing_in_target.left_at = None
        new_member = existing_in_target
    else:
        new_member = AcademyMember(
            academy_id=academy_id,
            user_id=user_id,
            role=norm_role,
            assigned_coach_id=coach_user.id if coach_user else None,
            batch_id=batch.id if batch else None,
            membership_status="ACTIVE",
            source=source,
            joined_at=now_utc(),
        )
        db.session.add(new_member)

    if acting_user:
        _log_superadmin_override(
            acting_user, academy, "MEMBER_ADDED", f"Added {user.username} as {norm_role}"
        )
        db.session.add(
            AuditLog(
                user_id=acting_user.id,
                action_type="ACADEMY_MEMBER_ADDED",
                target_id=academy_id,
                target_name=academy.name,
                reason="Added member to academy",
                explanation=f"Added {user.username} as {norm_role}",
            )
        )

    db.session.commit()
    return new_member


def invite_academy_member(
    academy_id: int,
    acting_user: User,
    email: str,
    role: str = ACADEMY_ROLE_MEMBER,
    assigned_coach_id: Optional[int] = None,
    batch_id: Optional[int] = None,
    source: str = "invite",
) -> AcademyMember:
    """
    Sends an academy invitation (INVITED status) to an existing account rather than
    granting instant ACTIVE membership without user consent.
    """
    academy = _require_active_academy(academy_id)
    scope = {"academy_id": academy.id, "academy": academy}
    if not has_permission(acting_user, PERM_ACADEMY_MEMBERS_MANAGE, scope=scope):
        raise PermissionError("You do not have permission to invite members for this academy.")

    norm_role = (role or ACADEMY_ROLE_MEMBER).strip().lower()
    if norm_role not in ACADEMY_ROLES:
        raise ValueError(f"Invalid academy role '{role}'.")
    if not can_assign_or_edit_role(acting_user, academy, norm_role):
        raise PermissionError("You can only invite users to roles strictly below your own role.")

    clean_email = (email or "").strip().lower()
    if not clean_email or "@" not in clean_email:
        raise ValueError("A valid email address is required.")
    user = User.query.filter(db.func.lower(User.email) == clean_email).first()
    if not user:
        raise ValueError("User with that email not found. Use Quick Add to create a profile.")

    coach_user = _validate_coach_assignment(academy_id, assigned_coach_id)
    batch = _validate_batch_assignment(academy_id, batch_id)

    existing = AcademyMember.query.filter_by(academy_id=academy_id, user_id=user.id).first()
    if existing:
        if existing.membership_status == "ACTIVE":
            raise ValueError(f"{user.full_name or user.username} is already an active member.")
        existing.membership_status = "INVITED"
        existing.role = norm_role
        existing.assigned_coach_id = coach_user.id if coach_user else None
        existing.batch_id = batch.id if batch else None
        existing.source = source
        existing.left_at = None
        invite_rec = existing
    else:
        invite_rec = AcademyMember(
            academy_id=academy_id,
            user_id=user.id,
            role=norm_role,
            assigned_coach_id=coach_user.id if coach_user else None,
            batch_id=batch.id if batch else None,
            membership_status="INVITED",
            source=source,
            joined_at=now_utc(),
        )
        db.session.add(invite_rec)

    _log_superadmin_override(
        acting_user, academy, "MEMBER_INVITED", f"Invited {user.username} as {norm_role}"
    )
    db.session.add(
        AuditLog(
            user_id=acting_user.id,
            action_type="ACADEMY_MEMBER_INVITED",
            target_id=academy_id,
            target_name=academy.name,
            reason="Sent academy membership invitation",
            explanation=f"Invited {user.username} as {norm_role} (source={source})",
        )
    )
    db.session.commit()
    return invite_rec


def respond_to_academy_invitation(academy_id: int, user_id: int, accept: bool) -> AcademyMember:
    """User accepts or declines an INVITED academy membership."""
    invite = AcademyMember.query.filter_by(
        academy_id=academy_id, user_id=user_id, membership_status="INVITED"
    ).first()
    if not invite:
        raise ValueError("No pending invitation found for this academy.")

    if not accept:
        invite.membership_status = "INACTIVE"
        invite.left_at = now_utc()
        db.session.add(
            AuditLog(
                user_id=user_id,
                action_type="ACADEMY_INVITATION_DECLINED",
                target_id=academy_id,
                target_name=invite.academy.name if invite.academy else "Academy",
                reason="User declined academy invitation",
                explanation=f"User #{user_id} declined invitation to academy #{academy_id}",
            )
        )
        db.session.commit()
        return invite

    academy = _require_active_academy(academy_id)
    active_elsewhere = get_user_active_academy_membership(user_id)
    if active_elsewhere and active_elsewhere.academy_id != academy_id:
        other_name = active_elsewhere.academy.name if active_elsewhere.academy else "another academy"
        raise ValueError(
            f"You are currently an active member of '{other_name}'. Leave or transfer before accepting."
        )

    invite.membership_status = "ACTIVE"
    invite.joined_at = now_utc()
    invite.left_at = None
    db.session.add(
        AuditLog(
            user_id=user_id,
            action_type="ACADEMY_INVITATION_ACCEPTED",
            target_id=academy_id,
            target_name=academy.name,
            reason="User accepted academy invitation",
            explanation=f"User #{user_id} accepted invitation to '{academy.name}' as {invite.role}",
        )
    )
    db.session.commit()
    return invite


def onboard_academy_member(
    academy_id: int,
    acting_user: User,
    full_name: str,
    dob_val: Any,
    gender: str,
    contact_number: str = "",
    email: str = "",
    role: str = ACADEMY_ROLE_MEMBER,
    assigned_coach_id: Optional[int] = None,
    batch_id: Optional[int] = None,
    guardian_name: Optional[str] = None,
    guardian_relationship: Optional[str] = None,
    guardian_phone: Optional[str] = None,
    guardian_email: Optional[str] = None,
    consent_method: str = "link",
    source: str = "direct",
) -> Tuple[AcademyMember, Player, bool]:
    """
    Quick-onboards a player/coach into an ACTIVE academy without login credentials
    (`account_status='PROFILE_ONLY'`).
    If server-side age < 18, requires guardian details, creates a GuardianConsent
    request (link/OTP), and keeps membership PENDING until guardian confirms.
    If email matches an existing login-enabled user, creates an INVITED membership instead.
    """
    academy = _require_active_academy(academy_id)
    scope = {"academy_id": academy.id, "academy": academy}
    if not has_permission(acting_user, PERM_ACADEMY_MEMBERS_MANAGE, scope=scope):
        raise PermissionError("You do not have permission to manage members for this academy.")

    clean_name = (full_name or "").strip()
    if len(clean_name) < 2:
        raise ValueError("Full name must be at least 2 characters.")

    dob = parse_date_safe(dob_val)
    if not dob:
        raise ValueError("A valid Date of Birth (YYYY-MM-DD) is required.")
    if dob > date.today():
        raise ValueError("Date of Birth cannot be in the future.")

    norm_gender = _normalize_gender(gender)
    norm_role = (role or ACADEMY_ROLE_MEMBER).strip().lower()
    if norm_role not in ACADEMY_ROLES:
        raise ValueError(f"Invalid role '{role}'.")
    if not can_assign_or_edit_role(acting_user, academy, norm_role):
        raise PermissionError("You can only assign roles strictly below your own role.")

    coach_user = _validate_coach_assignment(academy_id, assigned_coach_id)
    coach_name = (coach_user.full_name or coach_user.username) if coach_user else None
    batch = _validate_batch_assignment(academy_id, batch_id)

    clean_email = (email or "").strip().lower()
    clean_phone = _normalize_10_digit_phone(contact_number, field_name="Contact Number") or ""
    created_new_user = False

    user = None
    if clean_email:
        if "@" not in clean_email:
            raise ValueError("Please enter a valid email address or leave email blank.")
        user = User.query.filter(db.func.lower(User.email) == clean_email).first()

    # Existing login-enabled user must receive an invitation, never instant ACTIVE membership
    if user and user.account_status == "ACTIVE":
        invite_rec = invite_academy_member(
            academy_id=academy_id,
            acting_user=acting_user,
            email=clean_email,
            role=norm_role,
            assigned_coach_id=assigned_coach_id,
            batch_id=batch_id,
            source=source,
        )
        existing_player = Player.query.filter_by(user_id=user.id).first()
        if not existing_player:
            existing_player = Player(
                user_id=user.id,
                name=user.full_name or clean_name,
                dob=dob,
                gender=norm_gender,
                contact_number=clean_phone or user.phone_number,
                email=clean_email,
                age_category=determine_age_category(dob=dob),
                current_status="Active",
                profile_status="complete",
            )
            db.session.add(existing_player)
            db.session.commit()
        return invite_rec, existing_player, False

    if not user:
        created_new_user = True
        username = _generate_unique_username(clean_name)
        generated_email = clean_email or f"{username}.{secrets.token_hex(3)}@academy.local"
        user = User(
            username=username,
            email=generated_email,
            full_name=clean_name,
            phone_number=clean_phone or None,
            role="player" if norm_role in (ACADEMY_ROLE_MEMBER, ACADEMY_ROLE_COACH) else "user",
            registration_intent="player",
            profile_completed=True,
            account_status="PROFILE_ONLY",  # Profile without login
        )
        user.set_password(secrets.token_urlsafe(24))
        db.session.add(user)
        db.session.flush()
    else:
        if not user.full_name:
            user.full_name = clean_name
        if clean_phone and not user.phone_number:
            user.phone_number = clean_phone

    active_membership = get_user_active_academy_membership(user.id)
    if active_membership and active_membership.academy_id != academy_id:
        other_academy = db.session.get(Academy, active_membership.academy_id)
        other_name = (
            other_academy.name if other_academy else f"Academy #{active_membership.academy_id}"
        )
        raise ValueError(f"User '{user.username}' is already an active member of '{other_name}'.")

    age_years = calculate_age_from_dob(dob)
    is_minor = age_years is not None and age_years < 18

    age_category = determine_age_category(dob=dob)
    player = Player.query.filter_by(user_id=user.id).first()
    if not player:
        player = Player(
            user_id=user.id,
            name=clean_name,
            dob=dob,
            gender=norm_gender,
            contact_number=clean_phone or None,
            email=clean_email or user.email,
            age_category=age_category,
            academy=academy.name,
            coach=coach_name,
            current_status="Active",
            profile_status="complete",
        )
        db.session.add(player)
        db.session.flush()
    else:
        player.name = clean_name
        player.dob = dob
        player.gender = norm_gender
        player.age_category = age_category
        player.academy = academy.name
        if clean_phone:
            player.contact_number = clean_phone
        if coach_name:
            player.coach = coach_name

    target_status = "ACTIVE"
    consent_token = None
    if is_minor and not has_valid_guardian_consent(player.id, academy.id):
        _consent, consent_token = create_guardian_consent_request(
            player=player,
            academy_id=academy.id,
            guardian_name=guardian_name or "",
            guardian_relationship=guardian_relationship or "",
            guardian_phone=guardian_phone,
            guardian_email=guardian_email,
            recorded_by_id=acting_user.id,
            method=consent_method,
        )
        target_status = "PENDING"

    existing_in_target = AcademyMember.query.filter_by(
        academy_id=academy_id, user_id=user.id
    ).first()
    if existing_in_target:
        existing_in_target.membership_status = target_status
        existing_in_target.role = norm_role
        existing_in_target.assigned_coach_id = coach_user.id if coach_user else None
        existing_in_target.batch_id = batch.id if batch else None
        existing_in_target.source = source
        existing_in_target.left_at = None
        member = existing_in_target
    else:
        member = AcademyMember(
            academy_id=academy_id,
            user_id=user.id,
            role=norm_role,
            assigned_coach_id=coach_user.id if coach_user else None,
            batch_id=batch.id if batch else None,
            membership_status=target_status,
            source=source,
            joined_at=now_utc(),
        )
        db.session.add(member)

    member._pending_consent_token = consent_token
    _log_superadmin_override(
        acting_user,
        academy,
        "MEMBER_ONBOARDED",
        f"Onboarded '{clean_name}' as {norm_role} (status={target_status})",
    )
    db.session.add(
        AuditLog(
            user_id=acting_user.id,
            action_type="ACADEMY_MEMBER_ONBOARDED",
            target_id=academy_id,
            target_name=academy.name,
            reason="Onboarded member with DOB and Gender",
            explanation=(
                f"Onboarded '{clean_name}' as {norm_role} (Gender: {norm_gender}, "
                f"DOB: {dob.isoformat()}, status={target_status})"
            ),
        )
    )
    db.session.commit()
    return member, player, created_new_user


def update_academy_member_hierarchy(
    academy_id: int,
    member_id: int,
    acting_user: User,
    new_role: Optional[str] = None,
    assigned_coach_id: Optional[int] = None,
    clear_coach: bool = False,
    batch_id: Optional[int] = None,
    clear_batch: bool = False,
) -> AcademyMember:
    """Updates an academy member's role, batch, and/or assigned coach with rank checks."""
    academy = _require_active_academy(academy_id)
    scope = {"academy_id": academy.id, "academy": academy}
    if not has_permission(acting_user, PERM_ACADEMY_MEMBERS_MANAGE, scope=scope):
        raise PermissionError("You do not have permission to manage members for this academy.")

    member = AcademyMember.query.filter_by(
        id=member_id, academy_id=academy_id, membership_status="ACTIVE"
    ).first()
    if not member:
        raise ValueError("Active academy member record not found.")

    if new_role:
        norm_role = new_role.strip().lower()
        if norm_role not in ACADEMY_ROLES:
            raise ValueError(f"Invalid role '{new_role}'.")
        if not can_assign_or_edit_role(acting_user, academy, norm_role, target_member=member):
            raise PermissionError("You can only edit or assign roles strictly below your own role.")
        if member.user_id == academy.owner_id and norm_role != ACADEMY_ROLE_OWNER:
            raise ValueError("Cannot demote the primary academy owner. Transfer ownership first.")
        member.role = norm_role

    player = Player.query.filter_by(user_id=member.user_id).first()
    if clear_coach:
        member.assigned_coach_id = None
        if player:
            player.coach = None
    elif assigned_coach_id is not None:
        if assigned_coach_id == member.user_id:
            raise ValueError("A member cannot be assigned as their own coach.")
        coach_user = _validate_coach_assignment(academy_id, assigned_coach_id)
        member.assigned_coach_id = coach_user.id if coach_user else None
        if player and coach_user:
            player.coach = coach_user.full_name or coach_user.username

    if clear_batch:
        member.batch_id = None
    elif batch_id is not None:
        batch = _validate_batch_assignment(academy_id, batch_id)
        member.batch_id = batch.id if batch else None

    _log_superadmin_override(
        acting_user,
        academy,
        "MEMBER_UPDATED",
        f"Member #{member.id} updated (role={member.role}, coach_id={member.assigned_coach_id}, batch_id={member.batch_id})",
    )
    db.session.add(
        AuditLog(
            user_id=acting_user.id,
            action_type="ACADEMY_MEMBER_UPDATED",
            target_id=academy_id,
            target_name=academy.name,
            reason="Updated member role, batch, or coach assignment",
            explanation=f"Member #{member.id} updated (role={member.role}, coach_id={member.assigned_coach_id}, batch_id={member.batch_id})",
        )
    )
    db.session.commit()
    return member


def remove_academy_member(academy_id: int, member_id: int, acting_user: User) -> None:
    """Removes an active member from an ACTIVE academy (sets status REMOVED)."""
    academy = _require_active_academy(academy_id)
    scope = {"academy_id": academy.id, "academy": academy}
    if not has_permission(acting_user, PERM_ACADEMY_MEMBERS_MANAGE, scope=scope):
        raise PermissionError("You do not have permission to manage members for this academy.")

    member = AcademyMember.query.filter_by(
        id=member_id, academy_id=academy_id, membership_status="ACTIVE"
    ).first()
    if not member:
        raise ValueError("Active academy member record not found.")
    if member.user_id == academy.owner_id or member.role == ACADEMY_ROLE_OWNER:
        raise ValueError("Cannot remove the primary academy owner. Transfer ownership first.")
    if not can_assign_or_edit_role(acting_user, academy, ACADEMY_ROLE_MEMBER, target_member=member):
        raise PermissionError("You can only remove members with a role strictly below your own.")

    member.membership_status = "REMOVED"
    member.left_at = now_utc()

    _log_superadmin_override(
        acting_user, academy, "MEMBER_REMOVED", f"Removed user #{member.user_id}"
    )
    db.session.add(
        AuditLog(
            user_id=acting_user.id,
            action_type="ACADEMY_MEMBER_REMOVED",
            target_id=academy_id,
            target_name=academy.name,
            reason="Removed member from academy",
            explanation=f"Removed user #{member.user_id} from '{academy.name}'",
        )
    )
    db.session.commit()


def transfer_academy_ownership(
    academy_id: int, acting_user: User, target_member_id: int
) -> AcademyMember:
    """Transfers primary ownership to another ACTIVE member of the same ACTIVE academy."""
    academy = _require_active_academy(academy_id)
    scope = {"academy_id": academy.id, "academy": academy}
    if not has_permission(acting_user, PERM_ACADEMY_OWNERSHIP_TRANSFER, scope=scope):
        raise PermissionError("Only the current Academy Owner or Superadmin can transfer ownership.")

    target = AcademyMember.query.filter_by(
        id=target_member_id, academy_id=academy_id, membership_status="ACTIVE"
    ).first()
    if not target:
        raise ValueError("Target member must be an active member of this academy.")
    if target.user_id == academy.owner_id:
        return target

    old_owner_id = academy.owner_id
    if old_owner_id:
        old_owner_mem = AcademyMember.query.filter_by(
            academy_id=academy_id, user_id=old_owner_id, membership_status="ACTIVE"
        ).first()
        if old_owner_mem:
            old_owner_mem.role = ACADEMY_ROLE_MANAGER

    academy.owner_id = target.user_id
    target.role = ACADEMY_ROLE_OWNER

    _log_superadmin_override(
        acting_user,
        academy,
        "OWNERSHIP_TRANSFERRED",
        f"Transferred ownership from user #{old_owner_id} to user #{target.user_id}",
    )
    db.session.add(
        AuditLog(
            user_id=acting_user.id,
            action_type="ACADEMY_OWNERSHIP_TRANSFERRED",
            target_id=academy.id,
            target_name=academy.name,
            reason="Academy ownership transferred",
            explanation=f"Ownership transferred from user #{old_owner_id} to user #{target.user_id}",
        )
    )
    db.session.commit()
    return target


def transfer_user_academy_membership(
    user_id: int,
    target_academy_id: int,
    acting_user: Optional[User] = None,
    new_role: str = ACADEMY_ROLE_MEMBER,
    reason: str = "Player requested transfer",
) -> AcademyMember:
    """
    Transactionally transfers a user from their current active academy to a target active academy.
    Blocks academy owners from transferring until ownership is handed over.
    """
    user = db.session.get(User, user_id)
    if not user:
        raise ValueError("User not found.")

    # Enforce guardian consent for minors (< 18) before transferring to target academy
    linked_players = Player.query.filter_by(user_id=user_id).all()
    for lp in linked_players:
        age = lp.age
        if age is not None and age < 18 and not has_valid_guardian_consent(lp.id, target_academy_id):
            raise PermissionError(
                "Guardian consent is required before a minor can join an academy."
            )

    target_academy = _require_active_academy(target_academy_id)
    current_membership = get_user_active_academy_membership(user_id)
    if current_membership and current_membership.academy_id == target_academy_id:
        return current_membership

    source_name = "None"
    if current_membership:
        source_academy = db.session.get(Academy, current_membership.academy_id)
        if source_academy and (
            source_academy.owner_id == user_id or current_membership.role == ACADEMY_ROLE_OWNER
        ):
            raise ValueError(
                "Academy owners cannot transfer to another academy until ownership is handed over."
            )
        source_name = (
            source_academy.name if source_academy else f"Academy #{current_membership.academy_id}"
        )
        current_membership.membership_status = "TRANSFERRED"
        current_membership.left_at = now_utc()

    existing_in_target = AcademyMember.query.filter_by(
        academy_id=target_academy_id, user_id=user_id
    ).first()
    if existing_in_target:
        existing_in_target.membership_status = "ACTIVE"
        existing_in_target.role = new_role
        existing_in_target.source = "transfer"
        existing_in_target.left_at = None
        new_membership = existing_in_target
    else:
        new_membership = AcademyMember(
            academy_id=target_academy_id,
            user_id=user_id,
            role=new_role,
            membership_status="ACTIVE",
            source="transfer",
            joined_at=now_utc(),
        )
        db.session.add(new_membership)

    audit_user_id = acting_user.id if acting_user else user_id
    db.session.add(
        AuditLog(
            user_id=audit_user_id,
            action_type="ACADEMY_MEMBERSHIP_TRANSFERRED",
            target_id=target_academy_id,
            target_name=target_academy.name,
            reason=reason,
            explanation=f"Transferred user '{user.username}' from '{source_name}' to '{target_academy.name}'",
        )
    )
    db.session.commit()
    return new_membership


def leave_academy_membership(user_id: int, academy_id: int) -> None:
    """Sets active membership to INACTIVE. Blocked for primary academy owners until ownership handover."""
    membership = AcademyMember.query.filter_by(
        academy_id=academy_id, user_id=user_id, membership_status="ACTIVE"
    ).first()
    if not membership:
        raise ValueError("No active membership found in this academy.")

    academy = db.session.get(Academy, academy_id)
    if academy and (academy.owner_id == user_id or membership.role == ACADEMY_ROLE_OWNER):
        raise ValueError("Academy owners cannot leave until ownership is transferred to another member.")

    membership.membership_status = "INACTIVE"
    membership.left_at = now_utc()

    db.session.add(
        AuditLog(
            user_id=user_id,
            action_type="ACADEMY_MEMBERSHIP_LEFT",
            target_id=academy_id,
            target_name=academy.name if academy else "Academy",
            reason="User left academy",
            explanation=f"User ID {user_id} left academy ID {academy_id}",
        )
    )
    db.session.commit()


# --- Training Batches (6:00 AM - 9:00 PM, 1h or 2h) ---


def _parse_batch_times(start_str: str, duration_minutes: int) -> Tuple[time, time]:
    try:
        parts = (start_str or "").strip().split(":")
        start_t = time(int(parts[0]), int(parts[1]))
    except (ValueError, IndexError):
        raise ValueError("Invalid batch start time. Use HH:MM format (e.g., 06:00).")

    if duration_minutes not in ACADEMY_BATCH_ALLOWED_DURATIONS_MIN:
        raise ValueError("Batch duration must be either 1 hour (60 min) or 2 hours (120 min).")

    start_dt = datetime.combine(date.today(), start_t)
    end_dt = start_dt + timedelta(minutes=duration_minutes)
    open_dt = datetime.combine(date.today(), time(ACADEMY_BATCH_OPEN_HOUR, 0))
    close_dt = datetime.combine(date.today(), time(ACADEMY_BATCH_CLOSE_HOUR, 0))

    if start_dt < open_dt or end_dt > close_dt:
        raise ValueError("Batch timings must be between 6:00 AM and 9:00 PM closing.")

    return start_t, end_dt.time()


def create_academy_batch(
    academy_id: int,
    acting_user: User,
    name: str,
    start_time_str: str,
    duration_minutes: int,
    days_of_week: Optional[str] = None,
    coach_id: Optional[int] = None,
) -> AcademyBatch:
    """Creates a training batch (6 AM - 9 PM, 1h or 2h) for an ACTIVE academy."""
    academy = _require_active_academy(academy_id)
    scope = {"academy_id": academy.id, "academy": academy}
    if not has_permission(acting_user, PERM_ACADEMY_MEMBERS_MANAGE, scope=scope):
        raise PermissionError("You do not have permission to manage batches for this academy.")

    clean_name = (name or "").strip()
    if len(clean_name) < 2:
        raise ValueError("Batch name must be at least 2 characters.")

    start_t, end_t = _parse_batch_times(start_time_str, int(duration_minutes))
    coach_user = _validate_coach_assignment(academy_id, coach_id)

    batch = AcademyBatch(
        academy_id=academy_id,
        name=clean_name,
        days_of_week=(days_of_week or "").strip() or None,
        start_time=start_t,
        end_time=end_t,
        coach_id=coach_user.id if coach_user else None,
        is_active=True,
        created_at=now_utc(),
    )
    db.session.add(batch)
    db.session.flush()

    _log_superadmin_override(
        acting_user, academy, "BATCH_CREATED", f"Created batch '{clean_name}' ({start_t}-{end_t})"
    )
    db.session.add(
        AuditLog(
            user_id=acting_user.id,
            action_type="ACADEMY_BATCH_CREATED",
            target_id=academy_id,
            target_name=academy.name,
            reason="Created training batch",
            explanation=f"Batch '{clean_name}' ({start_t.strftime('%H:%M')}-{end_t.strftime('%H:%M')})",
        )
    )
    db.session.commit()
    return batch


def toggle_academy_batch(
    academy_id: int, batch_id: int, acting_user: User, is_active: bool
) -> AcademyBatch:
    """Activates or deactivates an academy batch."""
    academy = _require_active_academy(academy_id)
    scope = {"academy_id": academy.id, "academy": academy}
    if not has_permission(acting_user, PERM_ACADEMY_MEMBERS_MANAGE, scope=scope):
        raise PermissionError("You do not have permission to manage batches for this academy.")

    batch = AcademyBatch.query.filter_by(id=batch_id, academy_id=academy_id).first()
    if not batch:
        raise ValueError("Batch not found in this academy.")
    batch.is_active = bool(is_active)
    db.session.add(
        AuditLog(
            user_id=acting_user.id,
            action_type="ACADEMY_BATCH_TOGGLED",
            target_id=academy_id,
            target_name=academy.name,
            reason="Updated batch status",
            explanation=f"Batch '{batch.name}' set is_active={batch.is_active}",
        )
    )
    db.session.commit()
    return batch


# --- CSV Preview & Import (Size/Row Limits, Role Restriction, Formula Escaping) ---


def preview_academy_csv(academy_id: int, acting_user: User, raw_bytes: bytes) -> Dict[str, Any]:
    """
    Parses and validates CSV without writing to the database.
    Enforces 1 MB max size, 200 max rows, and player/coach roles only.
    """
    academy = _require_active_academy(academy_id)
    scope = {"academy_id": academy.id, "academy": academy}
    if not has_permission(acting_user, PERM_ACADEMY_MEMBERS_MANAGE, scope=scope):
        raise PermissionError("You do not have permission to import members for this academy.")

    if len(raw_bytes) > MAX_CSV_BYTES:
        raise ValueError("CSV file exceeds the 1 MB maximum size limit.")

    lines = raw_bytes.decode("utf-8", errors="ignore").splitlines()
    reader = list(csv.reader(lines))
    data_rows = [r for idx, r in enumerate(reader) if idx > 0 and any(c.strip() for c in r)]
    if len(data_rows) > MAX_CSV_ROWS:
        raise ValueError(f"CSV exceeds the maximum limit of {MAX_CSV_ROWS} rows.")

    parsed_rows: List[Dict[str, Any]] = []
    valid_count = 0
    error_count = 0

    for row_num, row in enumerate(data_rows, start=2):
        # Format A: Email-only
        if len(row) == 1 or ("@" in row[0] and len(row) < 4):
            email = row[0].strip().lower()
            user = User.query.filter(db.func.lower(User.email) == email).first()
            if not user:
                parsed_rows.append(
                    {"row": row_num, "email": email, "status": "ERROR", "message": "User not found"}
                )
                error_count += 1
            else:
                parsed_rows.append(
                    {
                        "row": row_num,
                        "action": "INVITE_EXISTING",
                        "full_name": user.full_name or user.username,
                        "email": email,
                        "role": ACADEMY_ROLE_MEMBER,
                        "status": "READY",
                        "message": "Will send invitation (INVITED)",
                    }
                )
                valid_count += 1
            continue

        # Format B: Name, Email, Mobile, DOB (YYYY-MM-DD), Gender, Role, Coach Email, Guardian Name, Guardian Rel, Guardian Contact
        full_name = row[0].strip() if len(row) > 0 else ""
        email = row[1].strip().lower() if len(row) > 1 else ""
        mobile = row[2].strip() if len(row) > 2 else ""
        dob_str = row[3].strip() if len(row) > 3 else ""
        gender = row[4].strip() if len(row) > 4 else "Male"
        role = (row[5].strip().lower() if len(row) > 5 and row[5].strip() else ACADEMY_ROLE_MEMBER)
        coach_email = row[6].strip().lower() if len(row) > 6 else ""
        g_name = row[7].strip() if len(row) > 7 else ""
        g_rel = row[8].strip() if len(row) > 8 else ""
        g_contact = row[9].strip() if len(row) > 9 else ""

        if role not in CSV_ALLOWED_ROLES:
            parsed_rows.append(
                {
                    "row": row_num,
                    "full_name": full_name,
                    "email": email,
                    "role": role,
                    "status": "ERROR",
                    "message": "CSV import allows 'member' (Player) and 'coach' roles only.",
                }
            )
            error_count += 1
            continue

        existing_user = (
            User.query.filter(db.func.lower(User.email) == email).first() if email else None
        )
        if existing_user and existing_user.account_status == "ACTIVE":
            parsed_rows.append(
                {
                    "row": row_num,
                    "action": "INVITE_EXISTING",
                    "full_name": existing_user.full_name or existing_user.username,
                    "email": email,
                    "role": role,
                    "status": "READY",
                    "message": "Existing account -> will send invitation (INVITED)",
                }
            )
            valid_count += 1
            continue

        dob = parse_date_safe(dob_str)
        if len(full_name) < 2 or not dob or dob > date.today():
            parsed_rows.append(
                {
                    "row": row_num,
                    "full_name": full_name,
                    "email": email,
                    "role": role,
                    "status": "ERROR",
                    "message": "Valid full name and past DOB (YYYY-MM-DD) required.",
                }
            )
            error_count += 1
            continue

        age = calculate_age_from_dob(dob)
        if age is not None and age < 18 and (not g_name or not g_rel or not g_contact):
            parsed_rows.append(
                {
                    "row": row_num,
                    "full_name": full_name,
                    "email": email,
                    "role": role,
                    "status": "ERROR",
                    "message": "Under-18 requires Guardian Name, Relationship, and Phone/Email.",
                }
            )
            error_count += 1
            continue

        parsed_rows.append(
            {
                "row": row_num,
                "action": "NEW_PROFILE",
                "full_name": full_name,
                "email": email,
                "mobile": mobile,
                "dob": dob.isoformat(),
                "gender": gender,
                "role": role,
                "coach_email": coach_email,
                "guardian_name": g_name,
                "guardian_relationship": g_rel,
                "guardian_contact": g_contact,
                "status": "READY",
                "message": "Pending guardian consent" if (age is not None and age < 18) else "Ready to onboard",
            }
        )
        valid_count += 1

    return {"rows": parsed_rows, "valid_count": valid_count, "error_count": error_count}


def commit_academy_csv(
    academy_id: int, acting_user: User, preview_rows: List[Dict[str, Any]]
) -> Tuple[int, int]:
    """Commits validated preview rows from CSV import."""
    academy = _require_active_academy(academy_id)
    scope = {"academy_id": academy.id, "academy": academy}
    if not has_permission(acting_user, PERM_ACADEMY_MEMBERS_MANAGE, scope=scope):
        raise PermissionError("You do not have permission to import members for this academy.")

    if len(preview_rows) > MAX_CSV_ROWS:
        raise ValueError(f"CSV exceeds maximum limit of {MAX_CSV_ROWS} rows.")

    added = 0
    skipped = 0
    for item in preview_rows:
        if item.get("status") != "READY":
            skipped += 1
            continue
        role = (item.get("role") or ACADEMY_ROLE_MEMBER).strip().lower()
        if role not in CSV_ALLOWED_ROLES:
            skipped += 1
            continue

        try:
            if item.get("action") == "INVITE_EXISTING":
                invite_academy_member(
                    academy_id=academy_id,
                    acting_user=acting_user,
                    email=item.get("email", ""),
                    role=role,
                    source="csv_import",
                )
                added += 1
            elif item.get("action") == "NEW_PROFILE":
                coach_email = (item.get("coach_email") or "").strip().lower()
                coach_user = (
                    User.query.filter(db.func.lower(User.email) == coach_email).first()
                    if coach_email
                    else None
                )
                g_contact = (item.get("guardian_contact") or "").strip()
                g_email = g_contact if "@" in g_contact else None
                g_phone = None if "@" in g_contact else g_contact
                onboard_academy_member(
                    academy_id=academy_id,
                    acting_user=acting_user,
                    full_name=item.get("full_name", ""),
                    dob_val=item.get("dob"),
                    gender=item.get("gender", "Male"),
                    contact_number=item.get("mobile", ""),
                    email=item.get("email", ""),
                    role=role,
                    assigned_coach_id=coach_user.id if coach_user else None,
                    guardian_name=item.get("guardian_name"),
                    guardian_relationship=item.get("guardian_relationship"),
                    guardian_phone=g_phone,
                    guardian_email=g_email,
                    source="csv_import",
                )
                added += 1
        except (ValueError, PermissionError):
            skipped += 1

    return added, skipped


# --- Unverified Academies, Close Matches, Pending Requests & Duplicate Merges ---


def find_close_academy_matches(name: str, city: Optional[str] = None, limit: int = 8) -> List[Academy]:
    """Finds close ACTIVE or UNVERIFIED academy matches by normalized_name and optional city."""
    norm = normalize_academy_name(name)
    query = Academy.query.filter(Academy.status.in_(("ACTIVE", "UNVERIFIED")))
    if norm:
        tokens = [t for t in norm.split() if len(t) >= 2]
        if tokens:
            filters = [Academy.normalized_name.ilike(f"%{t}%") for t in tokens[:4]]
            query = query.filter(db.or_(*filters))
    if city:
        clean_city = city.strip()
        if clean_city:
            query = query.order_by(
                db.case((db.func.lower(Academy.city) == clean_city.lower(), 0), else_=1),
                Academy.name.asc(),
            )
    else:
        query = query.order_by(Academy.name.asc())
    return query.limit(limit).all()


def create_unverified_academy(
    name: str, city: Optional[str] = None, sports_offered: Optional[str] = None
) -> Academy:
    """Creates an UNVERIFIED academy with no owner during tournament registration."""
    clean_name = (name or "").strip()
    if len(clean_name) < 2:
        raise ValueError("Academy name must be at least 2 characters.")
    slug = _generate_academy_slug(clean_name)
    academy = Academy(
        name=clean_name,
        url_slug=slug,
        owner_id=None,
        status="UNVERIFIED",
        city=(city or "").strip() or None,
        sports_offered=(sports_offered or "").strip() or None,
        created_at=now_utc(),
    )
    db.session.add(academy)
    db.session.flush()
    return academy


def create_pending_membership_from_registration(
    academy_id: int,
    user_id: int,
    player: Optional[Player] = None,
    guardian_data: Optional[Dict[str, Any]] = None,
) -> Optional[AcademyMember]:
    """
    Creates a PENDING membership (source='registration') when a player registers
    under an academy they are not yet on the roster for.
    Never grants a role or ACTIVE membership, and avoids duplicate PENDING rows.
    """
    existing_active = get_user_active_academy_membership(user_id)
    if existing_active and existing_active.academy_id == academy_id:
        return existing_active

    existing_pending = AcademyMember.query.filter_by(
        academy_id=academy_id, user_id=user_id, membership_status="PENDING"
    ).first()
    if existing_pending:
        return existing_pending

    if player and player.dob:
        age = calculate_age_from_dob(player.dob)
        if age is not None and age < 18 and not has_valid_guardian_consent(player.id, academy_id):
            if guardian_data and guardian_data.get("guardian_name"):
                create_guardian_consent_request(
                    player=player,
                    academy_id=academy_id,
                    guardian_name=guardian_data.get("guardian_name", ""),
                    guardian_relationship=guardian_data.get("guardian_relationship", "Parent"),
                    guardian_phone=guardian_data.get("guardian_phone"),
                    guardian_email=guardian_data.get("guardian_email"),
                    recorded_by_id=user_id,
                    method=guardian_data.get("method", "link"),
                )

    pending = AcademyMember(
        academy_id=academy_id,
        user_id=user_id,
        role=ACADEMY_ROLE_MEMBER,
        membership_status="PENDING",
        source="registration",
        joined_at=now_utc(),
    )
    db.session.add(pending)
    db.session.flush()
    return pending


def review_pending_membership(
    academy_id: int, member_id: int, acting_user: User, decision: str
) -> AcademyMember:
    """Academy leadership approves or declines a PENDING membership request."""
    academy = _require_active_academy(academy_id)
    scope = {"academy_id": academy.id, "academy": academy}
    if not has_permission(acting_user, PERM_ACADEMY_MEMBERS_MANAGE, scope=scope):
        raise PermissionError("You do not have permission to review membership requests.")

    pending = AcademyMember.query.filter_by(
        id=member_id, academy_id=academy_id, membership_status="PENDING"
    ).first()
    if not pending:
        raise ValueError("Pending membership request not found.")

    norm_decision = decision.strip().upper()
    if norm_decision not in ("APPROVED", "DECLINED"):
        raise ValueError("Decision must be APPROVED or DECLINED.")

    if norm_decision == "DECLINED":
        pending.membership_status = "REMOVED"
        pending.left_at = now_utc()
        db.session.add(
            AuditLog(
                user_id=acting_user.id,
                action_type="ACADEMY_PENDING_MEMBER_DECLINED",
                target_id=academy_id,
                target_name=academy.name,
                reason="Declined pending membership request",
                explanation=f"Declined user #{pending.user_id} for '{academy.name}'",
            )
        )
        db.session.commit()
        return pending

    player = Player.query.filter_by(user_id=pending.user_id).first()
    if player and player.dob:
        age = calculate_age_from_dob(player.dob)
        if age is not None and age < 18 and not has_valid_guardian_consent(player.id, academy_id):
            raise ValueError("Cannot activate under-18 member until guardian consent is confirmed.")

    other_active = get_user_active_academy_membership(pending.user_id)
    if other_active and other_active.academy_id != academy_id:
        raise ValueError("User is already active in another academy and must transfer first.")

    pending.membership_status = "ACTIVE"
    pending.joined_at = now_utc()
    pending.left_at = None
    db.session.add(
        AuditLog(
            user_id=acting_user.id,
            action_type="ACADEMY_PENDING_MEMBER_APPROVED",
            target_id=academy_id,
            target_name=academy.name,
            reason="Approved pending membership request",
            explanation=f"Approved user #{pending.user_id} into '{academy.name}'",
        )
    )
    db.session.commit()
    return pending


def merge_academies(
    source_academy_id: int, target_academy_id: int, superadmin_user: User
) -> Academy:
    """
    Merges a duplicate/unverified source academy into a target academy.
    Moves non-conflicting members, tournaments, and registration snapshots.
    """
    if not has_permission(superadmin_user, PERM_PLATFORM_ACADEMIES_VERIFY):
        raise PermissionError("Only Platform Superadmins can merge duplicate academies.")
    if source_academy_id == target_academy_id:
        raise ValueError("Source and target academies must be different.")

    source = db.session.get(Academy, source_academy_id)
    target = db.session.get(Academy, target_academy_id)
    if not source or not target:
        raise ValueError("Source or target academy not found.")
    if target.status == "MERGED":
        raise ValueError("Target academy is already merged.")

    # Move non-conflicting memberships
    for mem in AcademyMember.query.filter_by(academy_id=source.id).all():
        exists_in_target = AcademyMember.query.filter_by(
            academy_id=target.id, user_id=mem.user_id
        ).first()
        if not exists_in_target:
            mem.academy_id = target.id
        else:
            db.session.delete(mem)

    # Move tournaments and registration snapshots
    Tournament.query.filter_by(academy_id=source.id).update({"academy_id": target.id})
    Registration.query.filter_by(academy_id_snapshot=source.id).update(
        {"academy_id_snapshot": target.id}
    )

    source.status = "MERGED"
    source.merged_into_id = target.id

    db.session.add(
        AuditLog(
            user_id=superadmin_user.id,
            action_type="ACADEMY_MERGED",
            target_id=target.id,
            target_name=target.name,
            reason="Platform Superadmin merged duplicate academy",
            explanation=f"Merged academy #{source.id} ('{source.name}') into #{target.id} ('{target.name}')",
        )
    )
    db.session.commit()
    return target


def resolve_registration_academy_choice(
    user_id: Optional[int],
    player: Optional[Player],
    tournament: Tournament,
    academy_choice: str,
    other_academy_name: str = "",
    other_academy_city: str = "",
    guardian_data: Optional[Dict[str, Any]] = None,
) -> Tuple[Optional[int], Optional[str], bool]:
    """
    Applies Section 4 Registration Rules consistently across web and mobile API:
    - Already on roster: save academy_snapshot
    - Not on roster: save academy_snapshot + create PENDING membership (with under-18 consent if needed)
    - New academy: create UNVERIFIED academy (no owner) + PENDING membership
    - Active elsewhere: do NOT move them; return offer_transfer=True
    - Independent: None / 'Independent'
    Never grants a role or ACTIVE membership.
    """
    if tournament.academy_id and getattr(tournament, "is_internal", False):
        return tournament.academy_id, (tournament.academy.name if tournament.academy else None), False

    active_mem = get_user_active_academy_membership(user_id) if user_id else None
    choice = (academy_choice or "").strip()

    if choice == "independent":
        return None, "Independent", False

    if choice in ("other", "new"):
        clean_new_name = (other_academy_name or "").strip()
        if len(clean_new_name) < 2:
            raise ValueError("Please enter your academy or club name.")
        norm_new = normalize_academy_name(clean_new_name)
        existing_match = Academy.query.filter(
            db.or_(
                Academy.normalized_name == norm_new,
                db.func.lower(Academy.name) == clean_new_name.lower(),
            ),
            Academy.status.in_(("ACTIVE", "UNVERIFIED", "MERGED")),
        ).first()
        while existing_match and existing_match.status == "MERGED" and existing_match.merged_into_id:
            existing_match = db.session.get(Academy, existing_match.merged_into_id)

        if existing_match and existing_match.status in ("ACTIVE", "UNVERIFIED"):
            if active_mem and active_mem.academy_id == existing_match.id:
                return existing_match.id, existing_match.name, False
            if active_mem and active_mem.academy_id != existing_match.id:
                return existing_match.id, existing_match.name, True
            if user_id:
                create_pending_membership_from_registration(
                    existing_match.id, user_id, player=player, guardian_data=guardian_data
                )
            return existing_match.id, existing_match.name, False

        new_acad = create_unverified_academy(
            clean_new_name[:200], city=(other_academy_city or "").strip() or None
        )
        if active_mem:
            return new_acad.id, new_acad.name, True
        if user_id:
            create_pending_membership_from_registration(
                new_acad.id, user_id, player=player, guardian_data=guardian_data
            )
        return new_acad.id, new_acad.name, False

    if choice:
        try:
            chosen_id = int(choice)
        except (ValueError, TypeError):
            chosen_id = None
        if chosen_id:
            chosen = Academy.query.filter(
                Academy.id == chosen_id, Academy.status.in_(("ACTIVE", "UNVERIFIED"))
            ).first()
            if chosen:
                if active_mem and active_mem.academy_id == chosen.id:
                    return chosen.id, chosen.name, False
                if active_mem and active_mem.academy_id != chosen.id:
                    return chosen.id, chosen.name, True
                if user_id:
                    create_pending_membership_from_registration(
                        chosen.id, user_id, player=player, guardian_data=guardian_data
                    )
                return chosen.id, chosen.name, False

    if active_mem:
        return active_mem.academy_id, (active_mem.academy.name if active_mem.academy else None), False

    if tournament.academy_id:
        return tournament.academy_id, (tournament.academy.name if tournament.academy else None), False

    return None, None, False
