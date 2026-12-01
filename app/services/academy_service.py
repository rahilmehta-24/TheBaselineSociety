"""
Academy Management & Verification Service
The Baseline Society
"""

import re
import secrets
from datetime import date, datetime
from typing import Optional, Dict, Any, Tuple
from app import db
from app.domain.models import (
    Academy,
    AcademyMember,
    AcademyApplication,
    User,
    Player,
    AuditLog,
    determine_age_category,
)
from app.domain.constants import (
    PERM_PLATFORM_ACADEMIES_VERIFY,
    PERM_ACADEMY_MEMBERS_MANAGE,
    ACADEMY_ROLE_OWNER,
    ACADEMY_ROLE_ADMIN,
    ACADEMY_ROLE_HEAD_COACH,
    ACADEMY_ROLE_COACH,
    ACADEMY_ROLE_MEMBER,
    ACADEMY_ROLES,
    VALID_GENDERS,
)
from app.services.rbac_service import has_permission
from app.services.utils.validation import parse_date_safe


def _normalize_gender(gender_val: Optional[str]) -> str:
    """Normalizes gender string to canonical VALID_GENDERS value or raises ValueError."""
    cleaned = (gender_val or "").strip().title()
    if cleaned not in VALID_GENDERS:
        raise ValueError(f"Gender must be one of: {', '.join(VALID_GENDERS)}.")
    return cleaned


def _normalize_10_digit_phone(
    phone_val: Optional[str], field_name: str = "Contact Number", required: bool = False
) -> Optional[str]:
    """Extracts and validates an exact 10-digit mobile number (stripping spaces/dashes/+91)."""
    raw = (phone_val or "").strip()
    if not raw:
        if required:
            raise ValueError(f"{field_name} is required.")
        return None
    digits = re.sub(r"\D", "", raw)
    if len(digits) == 11 and digits.startswith("0"):
        digits = digits[1:]
    elif len(digits) == 12 and digits.startswith("91"):
        digits = digits[2:]
    if len(digits) != 10:
        raise ValueError(f"{field_name} must be an exact 10-digit mobile number (e.g. 9876543210).")
    return digits


def _promote_organizer_if_needed(user: User, academy_role: str) -> None:
    """Ensures academy leads/admins hold tournament organizer access globally without altering superadmin."""
    if not user:
        return
    if academy_role in (ACADEMY_ROLE_OWNER, ACADEMY_ROLE_HEAD_COACH, ACADEMY_ROLE_ADMIN):
        if user.role in ("user", "player", "participant", "", None):
            user.role = "admin"


def _validate_coach_assignment(academy_id: int, assigned_coach_id: Optional[int]) -> Optional[User]:
    """Validates that assigned_coach_id belongs to an active coach/head_coach/owner in the same academy."""
    if not assigned_coach_id:
        return None
    coach_mem = AcademyMember.query.filter_by(
        academy_id=academy_id,
        user_id=assigned_coach_id,
        membership_status="ACTIVE",
    ).first()
    if not coach_mem or coach_mem.role not in (
        ACADEMY_ROLE_OWNER,
        ACADEMY_ROLE_HEAD_COACH,
        ACADEMY_ROLE_COACH,
        ACADEMY_ROLE_ADMIN,
    ):
        raise ValueError("Assigned coach must be an active Head Coach or Coach in this academy.")
    return db.session.get(User, assigned_coach_id)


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


def submit_academy_application(user_id: int, data: Dict[str, Any]) -> AcademyApplication:
    """
    Submits a new academy application for platform superadmin review.
    Enforces that applicant cannot have an existing pending application or active academy ownership.
    """
    user = db.session.get(User, user_id)
    if not user:
        raise ValueError("Authenticated applicant user not found.")

    # 1. Check for pending application
    existing_pending = AcademyApplication.query.filter_by(
        applicant_id=user_id, status="PENDING"
    ).first()
    if existing_pending:
        raise ValueError("You already have an academy application pending review.")

    # 2. Check if user already owns an active academy
    existing_owned = Academy.query.filter_by(owner_id=user_id, status="ACTIVE").first()
    if existing_owned:
        raise ValueError(f"You already own an active academy ({existing_owned.name}).")

    name = (data.get("name") or "").strip()
    if not name or len(name) < 3:
        raise ValueError("Academy name must be at least 3 characters long.")

    contact_email = (data.get("contact_email") or user.email or "").strip().lower()
    if not contact_email or "@" not in contact_email:
        raise ValueError("A valid contact email is required.")

    application = AcademyApplication(
        applicant_id=user_id,
        name=name,
        description=data.get("description", "").strip(),
        address=data.get("address", "").strip(),
        city=data.get("city", "").strip(),
        state=data.get("state", "").strip(),
        country=data.get("country", "").strip(),
        contact_email=contact_email,
        contact_phone=data.get("contact_phone", "").strip(),
        sports_offered=data.get("sports_offered", "").strip(),
        website_url=data.get("website_url", "").strip(),
        status="PENDING",
        created_at=datetime.utcnow(),
    )
    db.session.add(application)
    db.session.flush()

    audit = AuditLog(
        user_id=user_id,
        action_type="ACADEMY_APPLICATION_SUBMITTED",
        target_id=application.id,
        target_name=application.name,
        reason="Academy verification application submitted",
        explanation=f"Applicant {user.username} submitted academy application for '{name}'",
    )
    db.session.add(audit)
    db.session.commit()

    return application


def review_academy_application(
    application_id: int, reviewer_user: User, decision: str, rejection_reason: Optional[str] = None
) -> Tuple[AcademyApplication, Optional[Academy]]:
    """
    Platform Superadmin reviews an academy application.
    - If APPROVED: Creates active Academy and appoints applicant as Academy Owner.
    - If REJECTED: Mandatory rejection reason stored, applicant receives no admin rights.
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
        app_record.reviewed_at = datetime.utcnow()

        audit = AuditLog(
            user_id=reviewer_user.id,
            action_type="ACADEMY_APPLICATION_REJECTED",
            target_id=app_record.id,
            target_name=app_record.name,
            reason="Platform Superadmin rejected application",
            explanation=f"Rejection reason: {reason}",
        )
        db.session.add(audit)

        # Notify applicant
        try:
            from app.services.notification_service import notify_academy_application_status

            notify_academy_application_status(app_record, "REJECTED", reason)
        except Exception:
            pass

        db.session.commit()
        return app_record, None

    # APPROVED Branch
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
        verified_at=datetime.utcnow(),
        verified_by_id=reviewer_user.id,
        created_at=datetime.utcnow(),
    )
    db.session.add(academy)
    db.session.flush()

    # Enforce Single Active Membership rule: de-activate any existing active membership for applicant
    existing_memberships = AcademyMember.query.filter_by(
        user_id=app_record.applicant_id, membership_status="ACTIVE"
    ).all()
    for em in existing_memberships:
        em.membership_status = "TRANSFERRED"
        em.left_at = datetime.utcnow()

    # Create Owner membership in the new verified academy & ensure tournament organizer rights
    owner_member = AcademyMember(
        academy_id=academy.id,
        user_id=app_record.applicant_id,
        role=ACADEMY_ROLE_OWNER,
        membership_status="ACTIVE",
        joined_at=datetime.utcnow(),
    )
    db.session.add(owner_member)
    _promote_organizer_if_needed(app_record.applicant, ACADEMY_ROLE_OWNER)

    # Update application
    app_record.status = "APPROVED"
    app_record.academy_id = academy.id
    app_record.reviewed_by_id = reviewer_user.id
    app_record.reviewed_at = datetime.utcnow()

    audit = AuditLog(
        user_id=reviewer_user.id,
        action_type="ACADEMY_APPLICATION_APPROVED",
        target_id=academy.id,
        target_name=academy.name,
        reason="Platform Superadmin approved application",
        explanation=f"Academy '{academy.name}' activated with slug '{slug}' for owner {app_record.applicant.username}",
    )
    db.session.add(audit)

    # Notify applicant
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
    owner_role: str = ACADEMY_ROLE_HEAD_COACH,
) -> Academy:
    """
    Platform Superadmin creates and immediately activates a verified Academy.
    Assigns the specified Head Coach (by name, 10-digit phone, and/or email)
    or defaults to creator_user only when all Head Coach fields are omitted.
    """
    if not has_permission(creator_user, PERM_PLATFORM_ACADEMIES_VERIFY):
        raise PermissionError("Only Platform Superadmins can directly create verified academies.")

    name = (data.get("name") or "").strip()
    if not name or len(name) < 3:
        raise ValueError("Academy name must be at least 3 characters long.")

    clean_acad_phone = _normalize_10_digit_phone(
        data.get("contact_phone"), field_name="Official Contact Phone"
    )
    clean_hc_phone = _normalize_10_digit_phone(
        head_coach_phone, field_name="Head Coach Contact Number"
    )
    clean_hc_name = (head_coach_name or "").strip()
    target_email = (head_coach_email or "").strip().lower()
    if target_email and "@" not in target_email:
        raise ValueError("Please enter a valid Head Coach email address.")

    normalized_owner_role = (owner_role or ACADEMY_ROLE_HEAD_COACH).strip().lower()
    if normalized_owner_role not in (
        ACADEMY_ROLE_OWNER,
        ACADEMY_ROLE_HEAD_COACH,
        ACADEMY_ROLE_ADMIN,
    ):
        normalized_owner_role = ACADEMY_ROLE_HEAD_COACH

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
            or f"Head Coach {clean_hc_phone}"
        )
        gen_username = _generate_unique_username(resolved_name)
        owner_user = User(
            username=gen_username,
            email=target_email or f"{gen_username}.{secrets.token_hex(3)}@academy.local",
            full_name=resolved_name,
            phone_number=clean_hc_phone,
            role="admin",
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
        website_url=(data.get("website_url") or "").strip(),
        verified_at=datetime.utcnow(),
        verified_by_id=creator_user.id,
        created_at=datetime.utcnow(),
    )
    db.session.add(academy)
    db.session.flush()

    existing_memberships = AcademyMember.query.filter_by(
        user_id=owner_user.id, membership_status="ACTIVE"
    ).all()
    for em in existing_memberships:
        em.membership_status = "TRANSFERRED"
        em.left_at = datetime.utcnow()

    lead_member = AcademyMember(
        academy_id=academy.id,
        user_id=owner_user.id,
        role=normalized_owner_role,
        membership_status="ACTIVE",
        joined_at=datetime.utcnow(),
    )
    db.session.add(lead_member)
    _promote_organizer_if_needed(owner_user, normalized_owner_role)

    audit = AuditLog(
        user_id=creator_user.id,
        action_type="ACADEMY_CREATED_DIRECTLY",
        target_id=academy.id,
        target_name=academy.name,
        reason="Platform Superadmin created academy directly",
        explanation=(
            f"Academy '{academy.name}' created ACTIVE with slug '{slug}'; "
            f"Head Coach / Owner: {owner_user.username} ({normalized_owner_role})"
        ),
    )
    db.session.add(audit)
    db.session.commit()
    return academy


def add_academy_member(
    academy_id: int,
    user_id: int,
    role: str = ACADEMY_ROLE_MEMBER,
    acting_user: Optional[User] = None,
    assigned_coach_id: Optional[int] = None,
) -> AcademyMember:
    """
    Enrolls a user into an academy.
    Strictly enforces Single Active Academy Membership:
    If user already has an ACTIVE membership in ANY academy, the operation is blocked.
    """
    academy = db.session.get(Academy, academy_id)
    if not academy or academy.status != "ACTIVE":
        raise ValueError("Target academy does not exist or is not active.")

    if acting_user:
        scope = {"academy_id": academy.id, "academy": academy}
        if not has_permission(acting_user, PERM_ACADEMY_MEMBERS_MANAGE, scope=scope):
            raise PermissionError("You do not have permission to manage members for this academy.")

    norm_role = (role or ACADEMY_ROLE_MEMBER).strip().lower()
    if norm_role not in ACADEMY_ROLES:
        raise ValueError(f"Invalid academy role '{role}'.")

    user = db.session.get(User, user_id)
    if not user:
        raise ValueError("User not found.")

    coach_user = _validate_coach_assignment(academy_id, assigned_coach_id)

    # 1. Check existing active membership across ALL academies
    active_membership = get_user_active_academy_membership(user_id)
    if active_membership:
        if active_membership.academy_id == academy_id:
            # Already active in this academy
            return active_membership
        other_academy = db.session.get(Academy, active_membership.academy_id)
        other_name = (
            other_academy.name if other_academy else f"Academy #{active_membership.academy_id}"
        )
        raise ValueError(
            f"User '{user.username}' is already an active member of '{other_name}'. "
            "A formal transfer or departure is required before joining another academy."
        )

    # 2. Check if user previously had an inactive membership in this academy
    existing_in_target = AcademyMember.query.filter_by(
        academy_id=academy_id, user_id=user_id
    ).first()

    if existing_in_target:
        existing_in_target.membership_status = "ACTIVE"
        existing_in_target.role = norm_role
        existing_in_target.assigned_coach_id = coach_user.id if coach_user else None
        existing_in_target.left_at = None
        _promote_organizer_if_needed(user, norm_role)
        db.session.commit()
        return existing_in_target

    # 3. Create fresh active membership
    new_member = AcademyMember(
        academy_id=academy_id,
        user_id=user_id,
        role=norm_role,
        assigned_coach_id=coach_user.id if coach_user else None,
        membership_status="ACTIVE",
        joined_at=datetime.utcnow(),
    )
    db.session.add(new_member)
    _promote_organizer_if_needed(user, norm_role)

    if acting_user:
        audit = AuditLog(
            user_id=acting_user.id,
            action_type="ACADEMY_MEMBER_ADDED",
            target_id=academy_id,
            target_name=academy.name,
            reason="Added member to academy",
            explanation=f"Added {user.username} as {norm_role}",
        )
        db.session.add(audit)

    db.session.commit()
    return new_member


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
) -> Tuple[AcademyMember, Player, bool]:
    """
    Quick-onboards a new or existing player/coach into an academy using Date of Birth,
    auto-calculating Age Category, Gender, Role (Head Coach / Coach / Member / Admin),
    and Coach reporting line without requiring pre-registration.
    """
    academy = db.session.get(Academy, academy_id)
    if not academy or academy.status != "ACTIVE":
        raise ValueError("Target academy does not exist or is not active.")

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

    coach_user = _validate_coach_assignment(academy_id, assigned_coach_id)
    coach_name = (coach_user.full_name or coach_user.username) if coach_user else None

    clean_email = (email or "").strip().lower()
    clean_phone = _normalize_10_digit_phone(contact_number, field_name="Contact Number") or ""
    created_new_user = False

    user = None
    if clean_email:
        if "@" not in clean_email:
            raise ValueError("Please enter a valid email address or leave email blank.")
        user = User.query.filter(db.func.lower(User.email) == clean_email).first()

    if not user:
        created_new_user = True
        username = _generate_unique_username(clean_name)
        generated_email = clean_email or f"{username}.{secrets.token_hex(3)}@academy.local"
        user = User(
            username=username,
            email=generated_email,
            full_name=clean_name,
            phone_number=clean_phone or None,
            role="player" if norm_role in (ACADEMY_ROLE_MEMBER, ACADEMY_ROLE_COACH) else "admin",
            registration_intent="player",
            profile_completed=True,
            account_status="ACTIVE",
        )
        user.set_password(secrets.token_urlsafe(16))
        db.session.add(user)
        db.session.flush()
    else:
        if not user.full_name:
            user.full_name = clean_name
        if clean_phone and not user.phone_number:
            user.phone_number = clean_phone

    # Enforce single active academy membership before saving member/player changes
    active_membership = get_user_active_academy_membership(user.id)
    if active_membership and active_membership.academy_id != academy_id:
        other_academy = db.session.get(Academy, active_membership.academy_id)
        other_name = (
            other_academy.name if other_academy else f"Academy #{active_membership.academy_id}"
        )
        raise ValueError(f"User '{user.username}' is already an active member of '{other_name}'.")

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

    existing_in_target = AcademyMember.query.filter_by(
        academy_id=academy_id, user_id=user.id
    ).first()
    if existing_in_target:
        existing_in_target.membership_status = "ACTIVE"
        existing_in_target.role = norm_role
        existing_in_target.assigned_coach_id = coach_user.id if coach_user else None
        existing_in_target.left_at = None
        member = existing_in_target
    else:
        member = AcademyMember(
            academy_id=academy_id,
            user_id=user.id,
            role=norm_role,
            assigned_coach_id=coach_user.id if coach_user else None,
            membership_status="ACTIVE",
            joined_at=datetime.utcnow(),
        )
        db.session.add(member)

    _promote_organizer_if_needed(user, norm_role)

    audit = AuditLog(
        user_id=acting_user.id,
        action_type="ACADEMY_MEMBER_ONBOARDED",
        target_id=academy_id,
        target_name=academy.name,
        reason="Onboarded member with DOB and Gender",
        explanation=(
            f"Onboarded '{clean_name}' as {norm_role} (Gender: {norm_gender}, DOB: {dob.isoformat()})"
        ),
    )
    db.session.add(audit)
    db.session.commit()
    return member, player, created_new_user


def update_academy_member_hierarchy(
    academy_id: int,
    member_id: int,
    acting_user: User,
    new_role: Optional[str] = None,
    assigned_coach_id: Optional[int] = None,
    clear_coach: bool = False,
) -> AcademyMember:
    """Updates an academy member's role and/or assigned coach cleanly with audit logging."""
    academy = db.session.get(Academy, academy_id)
    if not academy or academy.status != "ACTIVE":
        raise ValueError("Target academy does not exist or is not active.")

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
        if member.user_id == academy.owner_id and norm_role not in (
            ACADEMY_ROLE_OWNER,
            ACADEMY_ROLE_HEAD_COACH,
            ACADEMY_ROLE_ADMIN,
        ):
            raise ValueError("Cannot demote the primary academy owner below leadership role.")
        member.role = norm_role
        _promote_organizer_if_needed(member.user, norm_role)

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

    audit = AuditLog(
        user_id=acting_user.id,
        action_type="ACADEMY_MEMBER_UPDATED",
        target_id=academy_id,
        target_name=academy.name,
        reason="Updated member role or coach assignment",
        explanation=f"Member #{member.id} updated (role={member.role}, coach_id={member.assigned_coach_id})",
    )
    db.session.add(audit)
    db.session.commit()
    return member


def remove_academy_member(academy_id: int, member_id: int, acting_user: User) -> None:
    """Removes an active member from the academy (sets status REMOVED)."""
    academy = db.session.get(Academy, academy_id)
    if not academy or academy.status != "ACTIVE":
        raise ValueError("Target academy does not exist or is not active.")

    scope = {"academy_id": academy.id, "academy": academy}
    if not has_permission(acting_user, PERM_ACADEMY_MEMBERS_MANAGE, scope=scope):
        raise PermissionError("You do not have permission to manage members for this academy.")

    member = AcademyMember.query.filter_by(
        id=member_id, academy_id=academy_id, membership_status="ACTIVE"
    ).first()
    if not member:
        raise ValueError("Active academy member record not found.")

    if member.user_id == academy.owner_id:
        raise ValueError("Cannot remove the primary academy owner.")

    member.membership_status = "REMOVED"
    member.left_at = datetime.utcnow()

    audit = AuditLog(
        user_id=acting_user.id,
        action_type="ACADEMY_MEMBER_REMOVED",
        target_id=academy_id,
        target_name=academy.name,
        reason="Removed member from academy",
        explanation=f"Removed user #{member.user_id} from '{academy.name}'",
    )
    db.session.add(audit)
    db.session.commit()


def transfer_user_academy_membership(
    user_id: int,
    target_academy_id: int,
    acting_user: Optional[User] = None,
    new_role: str = ACADEMY_ROLE_MEMBER,
    reason: str = "Player requested transfer",
) -> AcademyMember:
    """
    Transactionally transfers a user from their current active academy to a target active academy.
    Historical tournament registrations remain intact and retain their historical academy snapshot.
    """
    user = db.session.get(User, user_id)
    if not user:
        raise ValueError("User not found.")

    target_academy = db.session.get(Academy, target_academy_id)
    if not target_academy or target_academy.status != "ACTIVE":
        raise ValueError("Target academy does not exist or is not active.")

    current_membership = get_user_active_academy_membership(user_id)
    if current_membership and current_membership.academy_id == target_academy_id:
        return current_membership

    # 1. Deactivate current active membership
    source_name = "None"
    if current_membership:
        source_academy = db.session.get(Academy, current_membership.academy_id)
        source_name = (
            source_academy.name if source_academy else f"Academy #{current_membership.academy_id}"
        )
        current_membership.membership_status = "TRANSFERRED"
        current_membership.left_at = datetime.utcnow()

    # 2. Activate in target academy
    existing_in_target = AcademyMember.query.filter_by(
        academy_id=target_academy_id, user_id=user_id
    ).first()

    if existing_in_target:
        existing_in_target.membership_status = "ACTIVE"
        existing_in_target.role = new_role
        existing_in_target.left_at = None
        new_membership = existing_in_target
    else:
        new_membership = AcademyMember(
            academy_id=target_academy_id,
            user_id=user_id,
            role=new_role,
            membership_status="ACTIVE",
            joined_at=datetime.utcnow(),
        )
        db.session.add(new_membership)

    audit_user_id = acting_user.id if acting_user else user_id
    audit = AuditLog(
        user_id=audit_user_id,
        action_type="ACADEMY_MEMBERSHIP_TRANSFERRED",
        target_id=target_academy_id,
        target_name=target_academy.name,
        reason=reason,
        explanation=f"Transferred user '{user.username}' from '{source_name}' to '{target_academy.name}'",
    )
    db.session.add(audit)
    db.session.commit()

    return new_membership


def leave_academy_membership(user_id: int, academy_id: int) -> None:
    """Sets the user's active membership in the specified academy to INACTIVE."""
    membership = AcademyMember.query.filter_by(
        academy_id=academy_id, user_id=user_id, membership_status="ACTIVE"
    ).first()
    if not membership:
        raise ValueError("No active membership found in this academy.")

    membership.membership_status = "INACTIVE"
    membership.left_at = datetime.utcnow()

    audit = AuditLog(
        user_id=user_id,
        action_type="ACADEMY_MEMBERSHIP_LEFT",
        target_id=academy_id,
        target_name=membership.academy.name if membership.academy else "Academy",
        reason="User left academy",
        explanation=f"User ID {user_id} left academy ID {academy_id}",
    )
    db.session.add(audit)
    db.session.commit()
