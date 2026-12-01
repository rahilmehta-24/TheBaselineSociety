from flask import Blueprint, render_template, redirect, url_for, flash, request, abort
import csv
from datetime import date
from app import db
from app.domain.models import (
    Academy,
    AcademyMember,
    AcademyAnnouncement,
    AcademyApplication,
    Tournament,
    User,
    Player,
    calculate_age_from_dob,
)
from app.web.controllers.auth import login_required, get_current_user
from app.services.academy_service import (
    submit_academy_application,
    add_academy_member,
    onboard_academy_member,
    update_academy_member_hierarchy,
    remove_academy_member,
    transfer_user_academy_membership,
    leave_academy_membership,
    get_user_active_academy_membership,
)
from app.services.rbac_service import has_permission
from app.domain.constants import (
    PERM_ACADEMY_MEMBERS_MANAGE,
    ACADEMY_ROLE_OWNER,
    ACADEMY_ROLE_ADMIN,
    ACADEMY_ROLE_HEAD_COACH,
    ACADEMY_ROLE_COACH,
    VALID_GENDERS,
    VALID_SPORTS,
)

academy_bp = Blueprint("academy", __name__, url_prefix="/academies")


@academy_bp.route("/")
def index():
    """List all verified active academies."""
    academies = Academy.query.filter_by(status="ACTIVE").order_by(Academy.created_at.desc()).all()
    current_user = get_current_user()
    user_app = None
    active_membership = None
    if current_user:
        user_app = (
            AcademyApplication.query.filter_by(applicant_id=current_user.id)
            .order_by(AcademyApplication.created_at.desc())
            .first()
        )
        active_membership = get_user_active_academy_membership(current_user.id)

    # Pre-compute active member & tournament counts for display
    academy_stats = {}
    for acad in academies:
        active_mems = [
            m for m in acad.members if getattr(m, "membership_status", "ACTIVE") == "ACTIVE"
        ]
        head_coach_mem = next(
            (m for m in active_mems if m.role in (ACADEMY_ROLE_HEAD_COACH, ACADEMY_ROLE_OWNER)),
            None,
        )
        academy_stats[acad.id] = {
            "member_count": len(active_mems),
            "tournament_count": len(acad.tournaments),
            "head_coach_name": (
                (head_coach_mem.user.full_name or head_coach_mem.user.username)
                if head_coach_mem and head_coach_mem.user
                else (acad.owner.full_name or acad.owner.username if acad.owner else "Academy Lead")
            ),
        }

    return render_template(
        "academy/index.html",
        academies=academies,
        academy_stats=academy_stats,
        user_application=user_app,
        active_membership=active_membership,
        is_superadmin=(current_user.role == "superadmin") if current_user else False,
        sports_options=VALID_SPORTS,
    )


@academy_bp.route("/apply", methods=["GET", "POST"])
@login_required
def apply():
    """Submit a formal academy verification application."""
    current_user = get_current_user()

    # Check if user already owns an active academy
    existing_owned = Academy.query.filter_by(owner_id=current_user.id, status="ACTIVE").first()
    if existing_owned:
        flash(f"You already own an active verified academy: {existing_owned.name}", "info")
        return redirect(url_for("academy.dashboard", slug=existing_owned.url_slug))

    # Check existing pending application
    pending_app = AcademyApplication.query.filter_by(
        applicant_id=current_user.id, status="PENDING"
    ).first()
    if pending_app:
        flash("You have an academy verification application pending platform review.", "info")
        return redirect(url_for("academy.application_status"))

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
            app_record = submit_academy_application(current_user.id, data)
            flash(
                "Your academy application has been submitted for platform superadmin review!",
                "success",
            )
            return redirect(url_for("academy.application_status"))
        except ValueError as e:
            flash(str(e), "error")
            return render_template("academy/apply.html", form_data=data)

    return render_template("academy/apply.html", form_data={"contact_email": current_user.email})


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


@academy_bp.route("/<slug>")
def dashboard(slug):
    """Academy Dashboard (Public view for verified active academy)."""
    academy = Academy.query.filter_by(url_slug=slug).first_or_404()

    current_user = get_current_user()
    # If not active, only superadmin or owner can view
    if academy.status != "ACTIVE":
        if not current_user or (
            current_user.role != "superadmin" and academy.owner_id != current_user.id
        ):
            abort(404)

    is_member = False
    member_role = None
    if current_user:
        membership = AcademyMember.query.filter_by(
            academy_id=academy.id, user_id=current_user.id, membership_status="ACTIVE"
        ).first()
        if membership:
            is_member = True
            member_role = membership.role

    scope = {"academy_id": academy.id, "academy": academy}
    can_manage = bool(
        current_user and has_permission(current_user, PERM_ACADEMY_MEMBERS_MANAGE, scope=scope)
    )

    active_members = AcademyMember.query.filter_by(
        academy_id=academy.id, membership_status="ACTIVE"
    ).all()
    head_coaches = [
        m for m in active_members if m.role in (ACADEMY_ROLE_HEAD_COACH, ACADEMY_ROLE_OWNER)
    ]
    coaches = [m for m in active_members if m.role == ACADEMY_ROLE_COACH]
    players_only = [
        m
        for m in active_members
        if m.role
        not in (
            ACADEMY_ROLE_OWNER,
            ACADEMY_ROLE_HEAD_COACH,
            ACADEMY_ROLE_ADMIN,
            ACADEMY_ROLE_COACH,
        )
    ]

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

    active_membership_elsewhere = None
    if current_user and not is_member:
        active_membership_elsewhere = get_user_active_academy_membership(current_user.id)

    return render_template(
        "academy/dashboard.html",
        academy=academy,
        is_member=is_member,
        member_role=member_role,
        can_manage=can_manage,
        head_coaches=head_coaches,
        coaches=coaches,
        players_count=len(players_only),
        total_active_members=len(active_members),
        announcements=announcements,
        tournaments=tournaments,
        public_tournaments=public_tournaments,
        active_membership_elsewhere=active_membership_elsewhere,
    )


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
            add_academy_member(academy.id, current_user.id, role="member")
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
    """Leave current active academy."""
    current_user = get_current_user()
    academy = Academy.query.filter_by(url_slug=slug).first_or_404()

    try:
        leave_academy_membership(current_user.id, academy.id)
        flash(f"You have left {academy.name}.", "info")
    except ValueError as e:
        flash(str(e), "error")

    return redirect(url_for("academy.index"))


@academy_bp.route("/<slug>/members", methods=["GET", "POST"])
@login_required
def members(slug):
    """Manage academy hierarchy & roster (Head Coach/Owner/Admin or Superadmin)."""
    academy = Academy.query.filter_by(url_slug=slug).first_or_404()
    current_user = get_current_user()

    scope = {"academy_id": academy.id, "academy": academy}
    if not has_permission(current_user, PERM_ACADEMY_MEMBERS_MANAGE, scope=scope):
        abort(403)

    if request.method == "POST":
        action = request.form.get("action")

        if action == "quick_onboard":
            full_name = request.form.get("full_name", "")
            dob_str = request.form.get("dob", "")
            gender = request.form.get("gender", "")
            contact_number = request.form.get("contact_number", "")
            email = request.form.get("email", "")
            role = request.form.get("role", "member")
            assigned_coach_id = request.form.get("assigned_coach_id", type=int)
            try:
                member, player, created = onboard_academy_member(
                    academy_id=academy.id,
                    acting_user=current_user,
                    full_name=full_name,
                    dob_val=dob_str,
                    gender=gender,
                    contact_number=contact_number,
                    email=email,
                    role=role,
                    assigned_coach_id=assigned_coach_id,
                )
                suffix = " (new profile created)" if created else " (existing profile linked)"
                flash(
                    f"Added {player.name} as {member.role.replace('_', ' ').title()}{suffix}.",
                    "success",
                )
            except (ValueError, PermissionError) as e:
                flash(str(e), "error")

        elif action == "add_manual":
            email = (request.form.get("email") or "").strip().lower()
            role = request.form.get("role", "member")
            assigned_coach_id = request.form.get("assigned_coach_id", type=int)
            user = User.query.filter(db.func.lower(User.email) == email).first() if email else None
            if not user:
                flash(
                    "User with that email not found. Use Quick-Onboard to create a profile.",
                    "error",
                )
            else:
                try:
                    add_academy_member(
                        academy.id,
                        user.id,
                        role=role,
                        acting_user=current_user,
                        assigned_coach_id=assigned_coach_id,
                    )
                    flash(f"Added {user.full_name or user.username} to {academy.name}.", "success")
                except (ValueError, PermissionError) as e:
                    flash(str(e), "error")

        elif action == "update_member":
            member_id = request.form.get("member_id", type=int)
            new_role = request.form.get("role")
            coach_raw = request.form.get("assigned_coach_id", "")
            clear_coach = coach_raw == "none"
            assigned_coach_id = None
            if coach_raw and coach_raw != "none":
                try:
                    assigned_coach_id = int(coach_raw)
                except ValueError:
                    assigned_coach_id = None
            try:
                update_academy_member_hierarchy(
                    academy_id=academy.id,
                    member_id=member_id,
                    acting_user=current_user,
                    new_role=new_role or None,
                    assigned_coach_id=assigned_coach_id,
                    clear_coach=clear_coach,
                )
                flash("Member role and reporting hierarchy updated.", "success")
            except (ValueError, PermissionError) as e:
                flash(str(e), "error")

        elif action == "remove_member":
            member_id = request.form.get("member_id", type=int)
            try:
                remove_academy_member(academy.id, member_id, current_user)
                flash("Member removed from academy roster.", "info")
            except (ValueError, PermissionError) as e:
                flash(str(e), "error")

        elif action == "upload_csv":
            if "csv_file" not in request.files:
                flash("No file uploaded.", "error")
            else:
                file = request.files["csv_file"]
                if file.filename != "":
                    content = file.read().decode("utf-8", errors="ignore").splitlines()
                    reader = csv.reader(content)
                    added = 0
                    skipped = 0
                    for idx, row in enumerate(reader):
                        if idx == 0 or not row:
                            continue
                        # Format A (Email-only legacy CSV): column 0 contains email
                        if len(row) == 1 or ("@" in row[0] and len(row) < 4):
                            email = row[0].strip().lower()
                            user = User.query.filter(db.func.lower(User.email) == email).first()
                            if not user:
                                skipped += 1
                                continue
                            try:
                                add_academy_member(
                                    academy.id, user.id, role="member", acting_user=current_user
                                )
                                added += 1
                            except ValueError:
                                skipped += 1
                        else:
                            # Format B (Extended CSV): Name, Email, Mobile, DOB (YYYY-MM-DD), Gender, Role, Coach Email
                            full_name = row[0].strip() if len(row) > 0 else ""
                            email = row[1].strip().lower() if len(row) > 1 else ""
                            mobile = row[2].strip() if len(row) > 2 else ""
                            dob_str = row[3].strip() if len(row) > 3 else ""
                            gender = row[4].strip() if len(row) > 4 else "Male"
                            role = (
                                row[5].strip().lower()
                                if len(row) > 5 and row[5].strip()
                                else "member"
                            )
                            coach_email = row[6].strip().lower() if len(row) > 6 else ""
                            coach_user = (
                                User.query.filter(db.func.lower(User.email) == coach_email).first()
                                if coach_email
                                else None
                            )
                            try:
                                onboard_academy_member(
                                    academy_id=academy.id,
                                    acting_user=current_user,
                                    full_name=full_name,
                                    dob_val=dob_str,
                                    gender=gender,
                                    contact_number=mobile,
                                    email=email,
                                    role=role,
                                    assigned_coach_id=coach_user.id if coach_user else None,
                                )
                                added += 1
                            except ValueError:
                                skipped += 1

                    msg = f"Imported {added} squad members."
                    if skipped:
                        msg += f" {skipped} rows skipped due to invalid data or existing academy conflict."
                    flash(msg, "info")

        return redirect(url_for("academy.members", slug=slug))

    memberships = AcademyMember.query.filter_by(
        academy_id=academy.id, membership_status="ACTIVE"
    ).all()

    user_ids = [m.user_id for m in memberships]
    players_by_user = {}
    if user_ids:
        for p in Player.query.filter(Player.user_id.in_(user_ids)).all():
            players_by_user[p.user_id] = p

    coach_candidates = [
        m
        for m in memberships
        if m.role
        in (ACADEMY_ROLE_OWNER, ACADEMY_ROLE_HEAD_COACH, ACADEMY_ROLE_COACH, ACADEMY_ROLE_ADMIN)
    ]

    roster_rows = []
    role_priority = {
        ACADEMY_ROLE_OWNER: 0,
        ACADEMY_ROLE_HEAD_COACH: 1,
        ACADEMY_ROLE_ADMIN: 2,
        ACADEMY_ROLE_COACH: 3,
    }
    for m in sorted(
        memberships,
        key=lambda x: (
            role_priority.get(x.role, 9),
            (x.user.full_name or x.user.username or "").lower(),
        ),
    ):
        p = players_by_user.get(m.user_id)
        dob = p.dob if p else None
        computed_age = calculate_age_from_dob(dob) if dob else None
        roster_rows.append(
            {
                "member": m,
                "user": m.user,
                "player": p,
                "dob": dob,
                "age": computed_age,
                "gender": p.gender if p else None,
                "age_category": p.age_category if p else None,
                "assigned_coach": m.assigned_coach,
            }
        )

    head_coach_count = sum(
        1 for m in memberships if m.role in (ACADEMY_ROLE_OWNER, ACADEMY_ROLE_HEAD_COACH)
    )
    coach_count = sum(1 for m in memberships if m.role == ACADEMY_ROLE_COACH)
    player_count = sum(
        1
        for m in memberships
        if m.role
        not in (ACADEMY_ROLE_OWNER, ACADEMY_ROLE_HEAD_COACH, ACADEMY_ROLE_ADMIN, ACADEMY_ROLE_COACH)
    )

    return render_template(
        "academy/members.html",
        academy=academy,
        memberships=memberships,
        roster_rows=roster_rows,
        coach_candidates=coach_candidates,
        head_coach_count=head_coach_count,
        coach_count=coach_count,
        player_count=player_count,
        today_iso=date.today().isoformat(),
        valid_genders=VALID_GENDERS,
    )


@academy_bp.route("/<slug>/announcements", methods=["POST"])
@login_required
def post_announcement(slug):
    current_user = get_current_user()
    academy = Academy.query.filter_by(url_slug=slug).first_or_404()

    scope = {"academy_id": academy.id, "academy": academy}
    if not has_permission(current_user, PERM_ACADEMY_MEMBERS_MANAGE, scope=scope):
        abort(403)

    title = request.form.get("title")
    content = request.form.get("content")

    if title and content:
        announcement = AcademyAnnouncement(
            academy_id=academy.id, author_id=current_user.id, title=title, content=content
        )
        db.session.add(announcement)
        db.session.commit()
        flash("Announcement posted.", "success")

    return redirect(url_for("academy.dashboard", slug=slug))
