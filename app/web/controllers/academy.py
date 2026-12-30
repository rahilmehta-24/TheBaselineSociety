import csv
import io
from datetime import date
from flask import Blueprint, Response, abort, flash, redirect, render_template, request, url_for

from app import db
from app.domain.constants import (
    ACADEMY_ROLE_COACH,
    ACADEMY_ROLE_MANAGER,
    ACADEMY_ROLE_MEMBER,
    ACADEMY_ROLE_OWNER,
    PERM_ACADEMY_MEMBERS_MANAGE,
    PERM_ACADEMY_NOTICES_MANAGE,
    PERM_ACADEMY_OWNERSHIP_TRANSFER,
    PERM_ACADEMY_PROFILE_EDIT,
    VALID_GENDERS,
    VALID_SPORTS,
)
from app.domain.models import (
    Academy,
    AcademyAnnouncement,
    AcademyApplication,
    AcademyBatch,
    AcademyMember,
    Player,
    Tournament,
    calculate_age_from_dob,
)
from app.services.academy_service import (
    add_academy_member,
    commit_academy_csv,
    confirm_guardian_consent,
    create_academy_batch,
    edit_academy_profile,
    escape_csv_cell,
    get_user_active_academy_membership,
    invite_academy_member,
    leave_academy_membership,
    onboard_academy_member,
    preview_academy_csv,
    remove_academy_member,
    respond_to_academy_invitation,
    review_pending_membership,
    toggle_academy_batch,
    transfer_academy_ownership,
    transfer_user_academy_membership,
    update_academy_member_hierarchy,
    submit_academy_application,
)
from app.services.rbac_service import (
    can_assign_or_edit_role,
    can_view_member_pii,
    get_academy_role_rank,
    has_permission,
)
from app.web.controllers.auth import get_current_user, login_required

academy_bp = Blueprint("academy", __name__, url_prefix="/academies")


@academy_bp.route("/")
def index():
    """Directory of ACTIVE and UNVERIFIED academies with search and city filter."""
    q = (request.args.get("q") or "").strip()
    city_filter = (request.args.get("city") or "").strip()

    query = Academy.query.filter(Academy.status.in_(("ACTIVE", "UNVERIFIED")))
    if q:
        query = query.filter(Academy.name.ilike(f"%{q}%"))
    if city_filter:
        query = query.filter(db.func.lower(Academy.city) == city_filter.lower())

    academies = query.order_by(
        db.case((Academy.status == "ACTIVE", 0), else_=1),
        Academy.created_at.desc(),
    ).all()

    distinct_cities = sorted(
        {
            c.strip()
            for (c,) in db.session.query(Academy.city)
            .filter(Academy.status.in_(("ACTIVE", "UNVERIFIED")), Academy.city.isnot(None))
            .all()
            if c and c.strip()
        },
        key=str.lower,
    )

    current_user = get_current_user()
    user_app = None
    active_membership = None
    pending_invitations = []
    if current_user:
        user_app = (
            AcademyApplication.query.filter_by(applicant_id=current_user.id)
            .order_by(AcademyApplication.created_at.desc())
            .first()
        )
        active_membership = get_user_active_academy_membership(current_user.id)
        pending_invitations = AcademyMember.query.filter_by(
            user_id=current_user.id, membership_status="INVITED"
        ).all()

    academy_stats = {}
    for acad in academies:
        active_mems = [
            m for m in acad.members if getattr(m, "membership_status", "ACTIVE") == "ACTIVE"
        ]
        lead_mem = next(
            (m for m in active_mems if m.role in (ACADEMY_ROLE_OWNER, ACADEMY_ROLE_MANAGER)),
            None,
        )
        academy_stats[acad.id] = {
            "member_count": len(active_mems),
            "tournament_count": len(acad.tournaments),
            "lead_name": (
                (lead_mem.user.full_name or lead_mem.user.username)
                if lead_mem and lead_mem.user
                else (acad.owner.full_name or acad.owner.username if acad.owner else "Unclaimed")
            ),
        }

    return render_template(
        "academy/index.html",
        academies=academies,
        academy_stats=academy_stats,
        distinct_cities=distinct_cities,
        q=q,
        city_filter=city_filter,
        user_application=user_app,
        active_membership=active_membership,
        pending_invitations=pending_invitations,
        is_superadmin=(current_user.role == "superadmin") if current_user else False,
        sports_options=VALID_SPORTS,
    )


@academy_bp.route("/apply", methods=["GET", "POST"])
@login_required
def apply():
    """Submit a formal academy verification application (or claim an UNVERIFIED academy)."""
    current_user = get_current_user()

    existing_owned = Academy.query.filter_by(owner_id=current_user.id, status="ACTIVE").first()
    if existing_owned:
        flash(f"You already own an active verified academy: {existing_owned.name}", "info")
        return redirect(url_for("academy.dashboard", slug=existing_owned.url_slug))

    pending_app = AcademyApplication.query.filter_by(
        applicant_id=current_user.id, status="PENDING"
    ).first()
    if pending_app:
        flash("You have an academy verification application pending platform review.", "info")
        return redirect(url_for("academy.application_status"))

    claim_id = request.args.get("claim_id", type=int) or request.form.get("claim_id", type=int)
    claim_academy = None
    if claim_id:
        claim_academy = db.session.get(Academy, claim_id)
        if not claim_academy or claim_academy.status != "UNVERIFIED":
            claim_academy = None

    if request.method == "POST":
        data = {
            "name": request.form.get("name"),
            "description": request.form.get("description"),
            "address": request.form.get("address"),
            "city": request.form.get("city"),
            "state": request.form.get("state"),
            "country": request.form.get("country"),
            "contact_email": request.form.get("contact_email"),
            "contact_phone": request.form.get("contact_phone"),
            "sports_offered": request.form.get("sports_offered"),
            "website_url": request.form.get("website_url"),
        }
        try:
            submit_academy_application(
                current_user.id,
                data,
                claim_academy_id=claim_academy.id if claim_academy else None,
            )
            flash(
                "Your academy application has been submitted for platform superadmin review!",
                "success",
            )
            return redirect(url_for("academy.application_status"))
        except ValueError as e:
            flash(str(e), "error")
            return render_template(
                "academy/apply.html", form_data=data, claim_academy=claim_academy
            )

    prefill = {"contact_email": current_user.email}
    if claim_academy:
        prefill.update(
            {
                "name": claim_academy.name,
                "city": claim_academy.city or "",
                "sports_offered": claim_academy.sports_offered or "",
            }
        )
    return render_template(
        "academy/apply.html", form_data=prefill, claim_academy=claim_academy
    )


@academy_bp.route("/application-status")
@login_required
def application_status():
    """View status of current user's academy application."""
    current_user = get_current_user()
    latest_app = (
        AcademyApplication.query.filter_by(applicant_id=current_user.id)
        .order_by(AcademyApplication.created_at.desc())
        .first()
    )
    return render_template("academy/application_status.html", application=latest_app)


@academy_bp.route("/guardian-consent/confirm", methods=["GET", "POST"])
def confirm_consent():
    """Verifiable parental consent confirmation endpoint (link token or OTP)."""
    from app.services.utils.rate_limiter import check_rate_limit, get_client_ip

    allowed, retry_after = check_rate_limit(
        f"web_guardian_consent_{get_client_ip()}", max_requests=10, window_seconds=300
    )
    if not allowed:
        flash(
            f"Too many verification attempts. Please wait {retry_after} seconds before trying again.",
            "error",
        )
        return redirect(url_for("academy.index"))

    token = (request.values.get("token") or "").strip()
    if request.method == "POST" or token:
        if token:
            if len(token) < 16 and not get_current_user():
                flash("Please log in to confirm parental consent with a 6-digit code.", "error")
                return redirect(url_for("auth.login", next=request.url))
            try:
                consent = confirm_guardian_consent(token)
                flash(
                    f"Parental consent confirmed for guardian {consent.guardian_name}.",
                    "success",
                )
            except ValueError as e:
                flash(str(e), "error")
        elif request.method == "POST":
            flash("Please enter a valid consent token or OTP.", "error")
    return redirect(url_for("academy.index"))


@academy_bp.route("/<slug>")
def dashboard(slug):
    """Academy Hub (Overview, Events, Notices, Batches)."""
    academy = Academy.query.filter_by(url_slug=slug).first_or_404()
    current_user = get_current_user()

    if academy.status != "ACTIVE":
        if not current_user or (
            current_user.role != "superadmin" and academy.owner_id != current_user.id
        ):
            abort(404)

    is_member = False
    member_role = None
    pending_invitation = None
    if current_user:
        membership = AcademyMember.query.filter_by(
            academy_id=academy.id, user_id=current_user.id, membership_status="ACTIVE"
        ).first()
        if membership:
            is_member = True
            member_role = membership.role
        else:
            pending_invitation = AcademyMember.query.filter_by(
                academy_id=academy.id, user_id=current_user.id, membership_status="INVITED"
            ).first()

    scope = {"academy_id": academy.id, "academy": academy}
    can_manage = bool(
        current_user
        and academy.status == "ACTIVE"
        and has_permission(current_user, PERM_ACADEMY_MEMBERS_MANAGE, scope=scope)
    )
    can_post_notices = bool(
        current_user
        and academy.status == "ACTIVE"
        and has_permission(current_user, PERM_ACADEMY_NOTICES_MANAGE, scope=scope)
    )
    can_edit_profile = bool(
        current_user
        and academy.status == "ACTIVE"
        and has_permission(current_user, PERM_ACADEMY_PROFILE_EDIT, scope=scope)
    )
    can_transfer_ownership = bool(
        current_user
        and academy.status == "ACTIVE"
        and has_permission(current_user, PERM_ACADEMY_OWNERSHIP_TRANSFER, scope=scope)
    )
    is_owner = bool(
        current_user and (academy.owner_id == current_user.id or member_role == ACADEMY_ROLE_OWNER)
    )

    active_members = AcademyMember.query.filter_by(
        academy_id=academy.id, membership_status="ACTIVE"
    ).all()
    owners_and_managers = [
        m for m in active_members if m.role in (ACADEMY_ROLE_OWNER, ACADEMY_ROLE_MANAGER)
    ]
    coaches = [m for m in active_members if m.role == ACADEMY_ROLE_COACH]
    players_only = [m for m in active_members if m.role == ACADEMY_ROLE_MEMBER]

    announcements = (
        AcademyAnnouncement.query.filter_by(academy_id=academy.id)
        .order_by(AcademyAnnouncement.created_at.desc())
        .limit(10)
        .all()
    )

    tournaments = (
        Tournament.query.filter_by(academy_id=academy.id)
        .order_by(Tournament.created_at.desc())
        .all()
    )
    public_tournaments = [t for t in tournaments if not getattr(t, "is_internal", False)]

    batches = (
        AcademyBatch.query.filter_by(academy_id=academy.id, is_active=True)
        .order_by(AcademyBatch.start_time.asc())
        .all()
    )

    active_membership_elsewhere = None
    if current_user and not is_member:
        active_membership_elsewhere = get_user_active_academy_membership(current_user.id)

    active_tab = (request.args.get("tab") or "overview").strip().lower()
    if active_tab not in ("overview", "events", "notices", "batches"):
        active_tab = "overview"

    return render_template(
        "academy/dashboard.html",
        academy=academy,
        is_member=is_member,
        is_owner=is_owner,
        member_role=member_role,
        pending_invitation=pending_invitation,
        can_manage=can_manage,
        can_post_notices=can_post_notices,
        can_edit_profile=can_edit_profile,
        can_transfer_ownership=can_transfer_ownership,
        owners_and_managers=owners_and_managers,
        coaches=coaches,
        players_count=len(players_only),
        total_active_members=len(active_members),
        announcements=announcements,
        tournaments=tournaments,
        public_tournaments=public_tournaments,
        batches=batches,
        active_membership_elsewhere=active_membership_elsewhere,
        active_tab=active_tab,
    )


@academy_bp.route("/<slug>/edit", methods=["POST"])
@login_required
def edit_profile(slug):
    """Edit academy profile (manager, owner, or superadmin on ACTIVE academy)."""
    academy = Academy.query.filter_by(url_slug=slug).first_or_404()
    current_user = get_current_user()
    data = {
        "name": request.form.get("name"),
        "description": request.form.get("description"),
        "address": request.form.get("address"),
        "city": request.form.get("city"),
        "state": request.form.get("state"),
        "country": request.form.get("country"),
        "contact_email": request.form.get("contact_email"),
        "contact_phone": request.form.get("contact_phone"),
        "sports_offered": request.form.get("sports_offered"),
        "website_url": request.form.get("website_url"),
    }
    try:
        edit_academy_profile(academy.id, current_user, data)
        flash("Academy profile updated.", "success")
    except PermissionError:
        abort(403)
    except ValueError as e:
        flash(str(e), "error")
    return redirect(url_for("academy.dashboard", slug=academy.url_slug))


@academy_bp.route("/<slug>/invitations/respond", methods=["POST"])
@login_required
def respond_invitation(slug):
    """Accept or decline an INVITED academy membership."""
    academy = Academy.query.filter_by(url_slug=slug, status="ACTIVE").first_or_404()
    current_user = get_current_user()
    decision = (request.form.get("decision") or "").strip().lower()
    accept = decision == "accept"
    try:
        respond_to_academy_invitation(academy.id, current_user.id, accept=accept)
        flash(
            f"Invitation {'accepted' if accept else 'declined'} for {academy.name}.",
            "success" if accept else "info",
        )
    except ValueError as e:
        flash(str(e), "error")
    return redirect(url_for("academy.dashboard", slug=slug))


@academy_bp.route("/<slug>/join", methods=["GET", "POST"])
@login_required
def join(slug):
    """Enroll into an academy under strict Single Active Academy Membership."""
    current_user = get_current_user()
    academy = Academy.query.filter_by(url_slug=slug, status="ACTIVE").first_or_404()

    existing_membership = AcademyMember.query.filter_by(
        academy_id=academy.id, user_id=current_user.id, membership_status="ACTIVE"
    ).first()

    if existing_membership:
        flash("You are already an active member of this academy.", "info")
        return redirect(url_for("academy.dashboard", slug=slug))

    other_membership = get_user_active_academy_membership(current_user.id)

    if request.method == "POST":
        try:
            add_academy_member(academy.id, current_user.id, role=ACADEMY_ROLE_MEMBER)
            flash(f"You have successfully joined {academy.name}!", "success")
            return redirect(url_for("academy.dashboard", slug=slug))
        except ValueError as e:
            flash(str(e), "error")
            return render_template(
                "academy/join.html", academy=academy, current_membership=other_membership
            )

    return render_template(
        "academy/join.html", academy=academy, current_membership=other_membership
    )


@academy_bp.route("/<slug>/transfer", methods=["POST"])
@login_required
def transfer(slug):
    """Transfer active academy membership from previous academy to this academy."""
    current_user = get_current_user()
    academy = Academy.query.filter_by(url_slug=slug, status="ACTIVE").first_or_404()

    try:
        transfer_user_academy_membership(
            user_id=current_user.id,
            target_academy_id=academy.id,
            acting_user=current_user,
            reason="User self-service transfer",
        )
        flash(f"Successfully transferred your active membership to {academy.name}!", "success")
    except ValueError as e:
        flash(str(e), "error")

    return redirect(url_for("academy.dashboard", slug=slug))


@academy_bp.route("/<slug>/leave", methods=["POST"])
@login_required
def leave(slug):
    """Leave current active academy (blocked for owners until ownership handover)."""
    current_user = get_current_user()
    academy = Academy.query.filter_by(url_slug=slug).first_or_404()

    try:
        leave_academy_membership(current_user.id, academy.id)
        flash(f"You have left {academy.name}.", "info")
    except ValueError as e:
        flash(str(e), "error")
        return redirect(url_for("academy.dashboard", slug=slug))

    return redirect(url_for("academy.index"))


@academy_bp.route("/<slug>/members", methods=["GET", "POST"])
@login_required
def members(slug):
    """Manage academy hierarchy, batches, pending requests, and roster."""
    academy = Academy.query.filter_by(url_slug=slug).first_or_404()
    current_user = get_current_user()

    if academy.status != "ACTIVE":
        abort(403)

    scope = {"academy_id": academy.id, "academy": academy}
    if not has_permission(current_user, PERM_ACADEMY_MEMBERS_MANAGE, scope=scope):
        abort(403)

    csv_preview = None

    if request.method == "POST":
        action = request.form.get("action")

        if action == "quick_onboard":
            try:
                member, player, created = onboard_academy_member(
                    academy_id=academy.id,
                    acting_user=current_user,
                    full_name=request.form.get("full_name", ""),
                    dob_val=request.form.get("dob", ""),
                    gender=request.form.get("gender", ""),
                    contact_number=request.form.get("contact_number", ""),
                    email=request.form.get("email", ""),
                    role=request.form.get("role", ACADEMY_ROLE_MEMBER),
                    assigned_coach_id=request.form.get("assigned_coach_id", type=int),
                    batch_id=request.form.get("batch_id", type=int),
                    guardian_name=request.form.get("guardian_name"),
                    guardian_relationship=request.form.get("guardian_relationship"),
                    guardian_phone=request.form.get("guardian_phone"),
                    guardian_email=request.form.get("guardian_email"),
                    consent_method=request.form.get("consent_method", "link"),
                )
                if member.membership_status == "PENDING":
                    flash(
                        f"Added {player.name} as PENDING. Guardian consent verification link/OTP dispatched.",
                        "info",
                    )
                elif member.membership_status == "INVITED":
                    flash(
                        f"Sent academy invitation to existing user {player.name}.",
                        "info",
                    )
                else:
                    suffix = " (profile created without login)" if created else ""
                    flash(
                        f"Added {player.name} as {member.role.replace('_', ' ').title()}{suffix}.",
                        "success",
                    )
            except (ValueError, PermissionError) as e:
                flash(str(e), "error")

        elif action == "invite_email":
            try:
                invite = invite_academy_member(
                    academy_id=academy.id,
                    acting_user=current_user,
                    email=request.form.get("email", ""),
                    role=request.form.get("role", ACADEMY_ROLE_MEMBER),
                    assigned_coach_id=request.form.get("assigned_coach_id", type=int),
                    batch_id=request.form.get("batch_id", type=int),
                )
                flash(
                    f"Invitation sent to {invite.user.full_name or invite.user.username}.",
                    "success",
                )
            except (ValueError, PermissionError) as e:
                flash(str(e), "error")

        elif action == "update_member":
            member_id = request.form.get("member_id", type=int)
            new_role = request.form.get("role")
            coach_raw = request.form.get("assigned_coach_id", "")
            clear_coach = coach_raw == "none"
            assigned_coach_id = int(coach_raw) if coach_raw.isdigit() else None
            batch_raw = request.form.get("batch_id", "")
            clear_batch = batch_raw == "none"
            batch_id = int(batch_raw) if batch_raw.isdigit() else None
            try:
                update_academy_member_hierarchy(
                    academy_id=academy.id,
                    member_id=member_id,
                    acting_user=current_user,
                    new_role=new_role or None,
                    assigned_coach_id=assigned_coach_id,
                    clear_coach=clear_coach,
                    batch_id=batch_id,
                    clear_batch=clear_batch,
                )
                flash("Member role, batch, and reporting hierarchy updated.", "success")
            except (ValueError, PermissionError) as e:
                flash(str(e), "error")

        elif action == "remove_member":
            member_id = request.form.get("member_id", type=int)
            try:
                remove_academy_member(academy.id, member_id, current_user)
                flash("Member removed from academy roster.", "info")
            except (ValueError, PermissionError) as e:
                flash(str(e), "error")

        elif action == "review_pending":
            member_id = request.form.get("member_id", type=int)
            decision = request.form.get("decision", "")
            try:
                review_pending_membership(academy.id, member_id, current_user, decision)
                flash(f"Pending request {decision.lower()}.", "success")
            except (ValueError, PermissionError) as e:
                flash(str(e), "error")

        elif action == "create_batch":
            try:
                batch = create_academy_batch(
                    academy_id=academy.id,
                    acting_user=current_user,
                    name=request.form.get("batch_name", ""),
                    start_time_str=request.form.get("start_time", ""),
                    duration_minutes=request.form.get("duration_minutes", type=int) or 60,
                    days_of_week=request.form.get("days_of_week", ""),
                    coach_id=request.form.get("coach_id", type=int),
                )
                flash(f"Training batch '{batch.name}' created.", "success")
            except (ValueError, PermissionError) as e:
                flash(str(e), "error")

        elif action == "toggle_batch":
            batch_id = request.form.get("batch_id", type=int)
            is_active = request.form.get("is_active") == "1"
            try:
                toggle_academy_batch(academy.id, batch_id, current_user, is_active)
                flash("Batch status updated.", "info")
            except (ValueError, PermissionError) as e:
                flash(str(e), "error")

        elif action == "transfer_ownership":
            target_member_id = request.form.get("target_member_id", type=int)
            try:
                transfer_academy_ownership(academy.id, current_user, target_member_id)
                flash("Academy ownership transferred.", "success")
            except (ValueError, PermissionError) as e:
                flash(str(e), "error")

        elif action == "csv_preview":
            file = request.files.get("csv_file")
            if not file or not file.filename:
                flash("Please choose a CSV file to preview.", "error")
            else:
                try:
                    raw_bytes = file.read()
                    csv_preview = preview_academy_csv(academy.id, current_user, raw_bytes)
                    from flask import session

                    session[f"acad_csv_preview_{academy.id}"] = csv_preview["rows"]
                except (ValueError, PermissionError) as e:
                    flash(str(e), "error")

        elif action == "csv_confirm":
            from flask import session

            cached_rows = session.pop(f"acad_csv_preview_{academy.id}", None)
            if not cached_rows:
                flash("CSV preview session expired. Please upload again.", "error")
            else:
                try:
                    added, skipped = commit_academy_csv(academy.id, current_user, cached_rows)
                    msg = f"Imported/invited {added} squad members."
                    if skipped:
                        msg += f" {skipped} rows skipped."
                    flash(msg, "info")
                except (ValueError, PermissionError) as e:
                    flash(str(e), "error")

        if action != "csv_preview":
            return redirect(url_for("academy.members", slug=slug))

    q = (request.args.get("q") or "").strip().lower()
    role_filter = (request.args.get("role") or "").strip().lower()
    tab_batch = (request.args.get("batch") or "all").strip().lower()

    memberships = AcademyMember.query.filter_by(
        academy_id=academy.id, membership_status="ACTIVE"
    ).all()
    pending_requests = AcademyMember.query.filter_by(
        academy_id=academy.id, membership_status="PENDING"
    ).all()
    invited_members = AcademyMember.query.filter_by(
        academy_id=academy.id, membership_status="INVITED"
    ).all()

    batches = (
        AcademyBatch.query.filter_by(academy_id=academy.id, is_active=True)
        .order_by(AcademyBatch.start_time.asc())
        .all()
    )
    batch_counts = {b.id: 0 for b in batches}
    unassigned_count = 0
    for m in memberships:
        if m.batch_id and m.batch_id in batch_counts:
            batch_counts[m.batch_id] += 1
        else:
            unassigned_count += 1

    user_ids = [m.user_id for m in memberships + pending_requests]
    players_by_user = {}
    if user_ids:
        for p in Player.query.filter(Player.user_id.in_(user_ids)).all():
            players_by_user[p.user_id] = p

    coach_candidates = [
        m
        for m in memberships
        if m.role in (ACADEMY_ROLE_OWNER, ACADEMY_ROLE_MANAGER, ACADEMY_ROLE_COACH)
    ]

    roster_rows = []
    role_priority = {
        ACADEMY_ROLE_OWNER: 0,
        ACADEMY_ROLE_MANAGER: 1,
        ACADEMY_ROLE_COACH: 2,
        ACADEMY_ROLE_MEMBER: 3,
    }
    for m in sorted(
        memberships,
        key=lambda x: (
            role_priority.get(x.role, 9),
            (x.user.full_name or x.user.username or "").lower(),
        ),
    ):
        display_name = (m.user.full_name or m.user.username or "") if m.user else ""
        if q and q not in display_name.lower() and q not in (m.user.email or "").lower():
            continue
        if role_filter and m.role != role_filter:
            continue
        if tab_batch == "unassigned" and m.batch_id is not None:
            continue
        elif tab_batch not in ("all", "unassigned"):
            try:
                if m.batch_id != int(tab_batch):
                    continue
            except ValueError:
                pass

        p = players_by_user.get(m.user_id)
        show_pii = can_view_member_pii(current_user, academy, m)
        dob = p.dob if (p and show_pii) else None
        computed_age = calculate_age_from_dob(dob) if dob else None
        raw_email = (p.email if p and p.email else (m.user.email if m.user else "")) or ""
        display_email = "" if raw_email.endswith("@academy.local") else raw_email
        roster_rows.append(
            {
                "member": m,
                "user": m.user,
                "player": p,
                "dob": dob,
                "age": computed_age,
                "phone": (p.contact_number if p else m.user.phone_number) if show_pii else None,
                "email": display_email if show_pii else None,
                "show_pii": show_pii,
                "gender": p.gender if p else None,
                "age_category": p.age_category if p else None,
                "assigned_coach": m.assigned_coach,
                "batch": m.batch,
                "can_edit": can_assign_or_edit_role(
                    current_user, academy, ACADEMY_ROLE_MEMBER, target_member=m
                ),
            }
        )

    actor_rank = get_academy_role_rank(current_user, academy)
    assignable_roles = [
        r for r in (ACADEMY_ROLE_MEMBER, ACADEMY_ROLE_COACH, ACADEMY_ROLE_MANAGER)
        if can_assign_or_edit_role(current_user, academy, r)
    ]

    return render_template(
        "academy/members.html",
        academy=academy,
        memberships=memberships,
        roster_rows=roster_rows,
        pending_requests=pending_requests,
        invited_members=invited_members,
        coach_candidates=coach_candidates,
        batches=batches,
        batch_counts=batch_counts,
        unassigned_count=unassigned_count,
        tab_batch=tab_batch,
        q=q,
        role_filter=role_filter,
        assignable_roles=assignable_roles,
        actor_rank=actor_rank,
        can_transfer_ownership=has_permission(
            current_user, PERM_ACADEMY_OWNERSHIP_TRANSFER, scope=scope
        ),
        csv_preview=csv_preview,
        today_iso=date.today().isoformat(),
        valid_genders=VALID_GENDERS,
    )


@academy_bp.route("/<slug>/members/export")
@login_required
def export_members_csv(slug):
    """Exports academy roster CSV with formula-injection escaping and role-based PII filtering."""
    academy = Academy.query.filter_by(url_slug=slug).first_or_404()
    current_user = get_current_user()
    if academy.status != "ACTIVE":
        abort(403)
    scope = {"academy_id": academy.id, "academy": academy}
    if not has_permission(current_user, PERM_ACADEMY_MEMBERS_MANAGE, scope=scope):
        abort(403)

    memberships = AcademyMember.query.filter_by(
        academy_id=academy.id, membership_status="ACTIVE"
    ).all()
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["Name", "DOB", "Age", "Contact Number", "Email", "Gender", "Role", "Batch", "Status"])
    for m in memberships:
        p = Player.query.filter_by(user_id=m.user_id).first()
        show_pii = can_view_member_pii(current_user, academy, m)
        phone = (p.contact_number if p else m.user.phone_number) if show_pii else ""
        dob = p.dob.isoformat() if (p and p.dob and show_pii) else ""
        age = str(calculate_age_from_dob(p.dob)) if (p and p.dob and show_pii) else ""
        raw_email = (p.email if p and p.email else (m.user.email if m.user else "")) or ""
        email = "" if (not show_pii or raw_email.endswith("@academy.local")) else raw_email
        gender = p.gender if p and p.gender else ""
        writer.writerow(
            [
                escape_csv_cell(m.user.full_name or m.user.username if m.user else ""),
                escape_csv_cell(dob),
                escape_csv_cell(age),
                escape_csv_cell(phone or ""),
                escape_csv_cell(email),
                escape_csv_cell(gender),
                escape_csv_cell("Player" if m.role == ACADEMY_ROLE_MEMBER else m.role.title()),
                escape_csv_cell(m.batch.name if m.batch else "Unassigned"),
                escape_csv_cell(m.membership_status),
            ]
        )

    return Response(
        buf.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename={academy.url_slug}-roster.csv"},
    )


@academy_bp.route("/<slug>/announcements", methods=["POST"])
@login_required
def post_announcement(slug):
    current_user = get_current_user()
    academy = Academy.query.filter_by(url_slug=slug).first_or_404()
    if academy.status != "ACTIVE":
        abort(403)

    scope = {"academy_id": academy.id, "academy": academy}
    if not has_permission(current_user, PERM_ACADEMY_NOTICES_MANAGE, scope=scope):
        abort(403)

    title = (request.form.get("title") or "").strip()
    content = (request.form.get("content") or "").strip()

    if title and content:
        announcement = AcademyAnnouncement(
            academy_id=academy.id, author_id=current_user.id, title=title, content=content
        )
        db.session.add(announcement)
        db.session.commit()
        flash("Announcement posted.", "success")

    return redirect(url_for("academy.dashboard", slug=slug, tab="notices"))
