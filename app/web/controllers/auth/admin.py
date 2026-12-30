"""Superadmin user management, academy application review, and audit log routes."""

from flask import flash, redirect, render_template, request, url_for

from app.core.security import get_current_user, login_required, role_required
from app.domain.models import AuditLog, User, db


from app.web.controllers.auth import auth_bp


@auth_bp.route("/admin/users")
@login_required
@role_required("superadmin", "support")
def user_management():
    from app.domain.models import Tournament, TournamentStaff

    users = User.query.order_by(User.role.desc(), User.username).all()
    all_tournaments = Tournament.query.order_by(
        Tournament.start_date.desc(), Tournament.name
    ).all()
    owned_by_user = {}
    for t in all_tournaments:
        if t.user_id:
            owned_by_user.setdefault(t.user_id, []).append(t.id)

    staff_rows = TournamentStaff.query.filter(
        TournamentStaff.role.in_(["manager", "tournament_admin", "director"])
    ).all()
    managed_by_user = {u_id: list(tids) for u_id, tids in owned_by_user.items()}
    for s in staff_rows:
        if s.user_id:
            tids = managed_by_user.setdefault(s.user_id, [])
            if s.tournament_id not in tids:
                tids.append(s.tournament_id)

    return render_template(
        "auth/users.html",
        users=users,
        all_tournaments=all_tournaments,
        owned_by_user=owned_by_user,
        managed_by_user=managed_by_user,
    )


@auth_bp.route("/admin/users/create", methods=["GET", "POST"])
@login_required
@role_required("superadmin")
def create_user_admin():
    if request.method == "POST":
        username = request.form.get("username")
        email = request.form.get("email")
        password = request.form.get("password")
        role = request.form.get("role", "user")
        full_name = request.form.get("full_name")

        from app.services.user_service import admin_create_user

        result = admin_create_user(
            username=username, email=email, password=password, role=role, full_name=full_name
        )

        flash(result.message, result.category)
        return redirect(url_for("auth.user_management"))

    return redirect(url_for("auth.user_management"))


@auth_bp.route("/admin/users/<int:user_id>/grant", methods=["POST"])
@login_required
@role_required("superadmin")
def grant_admin(user_id):
    user = User.query.get_or_404(user_id)
    if user.role == "user":
        user.role = "admin"
        user.admin_requested = False
        db.session.commit()
        flash(f"Granted admin privileges to {user.username}.", "success")
    return redirect(url_for("auth.user_management"))


@auth_bp.route("/admin/users/<int:user_id>/revoke", methods=["POST"])
@login_required
@role_required("superadmin")
def revoke_admin(user_id):
    user = User.query.get_or_404(user_id)
    if user.role == "admin":
        user.role = "user"
        db.session.commit()
        flash(f"Revoked admin privileges from {user.username}.", "info")
    return redirect(url_for("auth.user_management"))


@auth_bp.route("/admin/users/<int:user_id>/tournament-access", methods=["POST"])
@login_required
@role_required("superadmin")
def update_user_tournament_access(user_id):
    from app.domain.models import Tournament, TournamentStaff

    target_user = User.query.get_or_404(user_id)
    selected_ids = set(request.form.getlist("tournament_ids", type=int))
    owned_ids = {t.id for t in Tournament.query.filter_by(user_id=user_id).all()}
    valid_tids = {t.id for t in Tournament.query.all()}
    selected_ids = selected_ids & valid_tids

    existing_staff = TournamentStaff.query.filter_by(user_id=user_id).all()
    existing_by_tid = {s.tournament_id: s for s in existing_staff}

    for tid in selected_ids:
        if tid in owned_ids:
            continue
        if tid in existing_by_tid:
            existing_by_tid[tid].role = "manager"
        else:
            db.session.add(
                TournamentStaff(tournament_id=tid, user_id=user_id, role="manager")
            )

    for tid, staff_row in existing_by_tid.items():
        if (
            tid not in selected_ids
            and tid not in owned_ids
            and staff_row.role in ("manager", "tournament_admin", "director")
        ):
            db.session.delete(staff_row)

    db.session.commit()
    flash(f"Updated tournament manage access for {target_user.username}.", "success")
    return redirect(url_for("auth.user_management"))


@auth_bp.route("/admin/users/<int:user_id>/delete", methods=["POST"])
@login_required
@role_required("superadmin")
def delete_user(user_id):
    current_user = get_current_user()
    if current_user.id == user_id:
        flash("You cannot delete your own superadmin account.", "error")
        return redirect(url_for("auth.user_management"))

    target_user = User.query.get_or_404(user_id)
    username = target_user.username
    try:
        from app.domain.models import (
            DeviceRegistration,
            InAppNotification,
            UserNotificationPreferences,
            TournamentStaff,
            Player,
            Tournament,
        )

        # Scrub device tokens, notifications, and preferences
        DeviceRegistration.query.filter_by(user_id=target_user.id).delete()
        InAppNotification.query.filter_by(user_id=target_user.id).delete()
        UserNotificationPreferences.query.filter_by(user_id=target_user.id).delete()
        TournamentStaff.query.filter_by(user_id=target_user.id).delete()

        # Unlink associated player profiles to retain tournament records
        Player.query.filter_by(user_id=target_user.id).update({"user_id": None})

        # Reassign owned tournaments to active superadmin to preserve tournament data
        owned_tournaments = Tournament.query.filter_by(user_id=target_user.id).all()
        for t in owned_tournaments:
            t.user_id = current_user.id

        db.session.delete(target_user)
        db.session.commit()
        flash(f'User account "{username}" has been permanently deleted.', "success")
    except Exception as e:
        db.session.rollback()
        flash(f'Error deleting user "{username}": {str(e)}', "error")

    return redirect(url_for("auth.user_management"))


@auth_bp.route("/admin/users/<int:user_id>/role", methods=["POST"])
@login_required
@role_required("superadmin")
def change_user_role(user_id):
    current_user = get_current_user()
    target_user = User.query.get_or_404(user_id)
    new_role = request.form.get("role", "").strip().lower()

    if new_role not in ["user", "support", "admin", "superadmin"]:
        flash("Invalid role selected.", "error")
        return redirect(url_for("auth.user_management"))

    if target_user.id == current_user.id and new_role != "superadmin":
        flash("You cannot demote your own superadmin account.", "error")
        return redirect(url_for("auth.user_management"))

    old_role = target_user.role
    target_user.role = new_role
    if new_role in ["admin", "superadmin"]:
        target_user.admin_requested = False

    db.session.commit()
    flash(
        f'Role for "{target_user.username}" updated from {old_role.upper()} to {new_role.upper()}.',
        "success",
    )
    return redirect(url_for("auth.user_management"))


@auth_bp.route("/admin/users/<int:user_id>/suspend", methods=["POST"])
@login_required
@role_required("superadmin")
def suspend_user(user_id):
    current_user = get_current_user()
    if current_user.id == user_id:
        flash("You cannot suspend your own superadmin account.", "error")
        return redirect(url_for("auth.user_management"))

    target_user = User.query.get_or_404(user_id)
    target_user.account_status = "SUSPENDED"
    from app.services.user_service import revoke_user_sessions

    revoke_user_sessions(target_user, commit=False)
    db.session.add(
        AuditLog(
            user_id=current_user.id,
            action_type="USER_SUSPENDED",
            target_id=target_user.id,
            target_name=target_user.username,
            reason="Superadmin suspended user account",
            explanation=f"Suspended user '{target_user.username}' (#{target_user.id}) and revoked active sessions",
        )
    )
    db.session.commit()
    flash(f'User "{target_user.username}" has been suspended and signed out.', "warning")
    return redirect(url_for("auth.user_management"))


@auth_bp.route("/admin/users/<int:user_id>/unsuspend", methods=["POST"])
@login_required
@role_required("superadmin")
def unsuspend_user(user_id):
    current_user = get_current_user()
    target_user = User.query.get_or_404(user_id)
    target_user.account_status = "ACTIVE"
    db.session.add(
        AuditLog(
            user_id=current_user.id,
            action_type="USER_UNSUSPENDED",
            target_id=target_user.id,
            target_name=target_user.username,
            reason="Superadmin reactivated user account",
            explanation=f"Unsuspended user '{target_user.username}' (#{target_user.id})",
        )
    )
    db.session.commit()
    flash(f'User "{target_user.username}" has been reactivated.', "success")
    return redirect(url_for("auth.user_management"))


@auth_bp.route("/admin/users/<int:user_id>/reject_admin", methods=["POST"])
@login_required
@role_required("superadmin")
def reject_admin_request(user_id):
    user = User.query.get_or_404(user_id)
    user.admin_requested = False
    db.session.commit()
    flash(f"Admin request for {user.username} has been rejected.", "info")
    return redirect(url_for("auth.user_management"))


@auth_bp.route("/admin/platform/academies/applications")
@login_required
@role_required("superadmin", "support")
def platform_academy_applications():
    """Platform Console: Applications, Unverified academies, and Duplicate merges."""
    from collections import defaultdict
    from app.domain.models import Academy, AcademyApplication

    active_tab = (request.args.get("tab") or "applications").strip().lower()
    if active_tab not in ("applications", "unverified", "duplicates"):
        active_tab = "applications"

    status_filter = request.args.get("status")
    query = AcademyApplication.query
    if status_filter:
        query = query.filter_by(status=status_filter.upper())
    applications = query.order_by(AcademyApplication.created_at.desc()).all()

    unverified_academies = (
        Academy.query.filter_by(status="UNVERIFIED")
        .order_by(Academy.created_at.desc())
        .all()
    )

    all_non_merged = (
        Academy.query.filter(Academy.status.in_(("ACTIVE", "UNVERIFIED")))
        .order_by(Academy.name.asc())
        .all()
    )
    grouped_by_norm = defaultdict(list)
    for acad in all_non_merged:
        grouped_by_norm[acad.normalized_name or acad.name.lower()].append(acad)
    duplicate_groups = [grp for grp in grouped_by_norm.values() if len(grp) > 1]

    current_user = get_current_user()
    return render_template(
        "admin/platform/academy_applications.html",
        applications=applications,
        unverified_academies=unverified_academies,
        duplicate_groups=duplicate_groups,
        all_academies=all_non_merged,
        active_tab=active_tab,
        status_filter=status_filter,
        is_superadmin=(current_user.role == "superadmin"),
    )


@auth_bp.route("/admin/platform/academies/<int:academy_id>/verify", methods=["POST"])
@login_required
@role_required("superadmin")
def platform_verify_unverified_academy(academy_id):
    """Platform Superadmin directly verifies an UNVERIFIED academy."""
    from app.domain.models import Academy, AuditLog
    from app.services.utils.time_utils import now_utc

    current_user = get_current_user()
    acad = db.session.get(Academy, academy_id)
    if not acad or acad.status != "UNVERIFIED":
        flash("Unverified academy not found.", "error")
        return redirect(url_for("auth.platform_academy_applications", tab="unverified"))

    acad.status = "ACTIVE"
    acad.verified_at = now_utc()
    acad.verified_by_id = current_user.id
    db.session.add(
        AuditLog(
            user_id=current_user.id,
            action_type="ACADEMY_UNVERIFIED_VERIFIED",
            target_id=acad.id,
            target_name=acad.name,
            reason="Platform Superadmin verified unverified academy",
            explanation=f"Verified academy '{acad.name}' (#{acad.id})",
        )
    )
    db.session.commit()
    flash(f"Academy '{acad.name}' is now ACTIVE.", "success")
    return redirect(url_for("auth.platform_academy_applications", tab="unverified"))


@auth_bp.route("/admin/platform/academies/merge", methods=["POST"])
@login_required
@role_required("superadmin")
def platform_merge_academies():
    """Platform Superadmin merges a duplicate/unverified academy into a target academy."""
    from app.services.academy_service import merge_academies

    current_user = get_current_user()
    source_id = request.form.get("source_academy_id", type=int)
    target_id = request.form.get("target_academy_id", type=int)
    try:
        target = merge_academies(source_id, target_id, current_user)
        flash(f"Merged duplicate academy into '{target.name}'.", "success")
    except (ValueError, PermissionError) as e:
        flash(str(e), "error")
    return redirect(url_for("auth.platform_academy_applications", tab="duplicates"))


@auth_bp.route("/admin/platform/academies/applications/<int:app_id>/review", methods=["POST"])
@login_required
@role_required("superadmin")
def platform_review_academy_application(app_id):
    """Platform Superadmin verifies or rejects an academy application."""
    from app.services.academy_service import review_academy_application

    current_user = get_current_user()
    decision = request.form.get("decision", "").strip().upper()
    rejection_reason = request.form.get("rejection_reason", "").strip()

    try:
        app_record, academy = review_academy_application(
            application_id=app_id,
            reviewer_user=current_user,
            decision=decision,
            rejection_reason=rejection_reason,
        )
        if decision == "APPROVED":
            flash(f"Academy '{academy.name}' successfully verified and activated!", "success")
        else:
            flash(f"Application for '{app_record.name}' was rejected with reason recorded.", "info")
    except (ValueError, PermissionError) as e:
        flash(str(e), "error")

    return redirect(url_for("auth.platform_academy_applications"))


@auth_bp.route("/admin/platform/academies/create", methods=["POST"])
@login_required
@role_required("superadmin")
def platform_create_academy():
    """Platform Superadmin directly creates and immediately activates a verified Academy."""
    from app.services.academy_service import create_academy_directly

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
    head_coach_email = (request.form.get("head_coach_email") or "").strip()
    head_coach_name = (request.form.get("head_coach_name") or "").strip()
    head_coach_phone = (request.form.get("head_coach_phone") or "").strip()
    owner_role = (request.form.get("owner_role") or "owner").strip()

    try:
        academy = create_academy_directly(
            creator_user=current_user,
            data=data,
            head_coach_email=head_coach_email or None,
            head_coach_name=head_coach_name or None,
            head_coach_phone=head_coach_phone or None,
            owner_role=owner_role,
        )
        flash(
            f"Academy '{academy.name}' created and activated immediately!",
            "success",
        )
        next_target = (request.form.get("next") or "").strip()
        if next_target == "hub":
            return redirect(url_for("academy.dashboard", slug=academy.url_slug))
        if next_target == "directory":
            return redirect(url_for("academy.index"))
    except (ValueError, PermissionError) as e:
        flash(str(e), "error")
        if (request.form.get("next") or "").strip() == "directory":
            return redirect(url_for("academy.index"))

    return redirect(url_for("auth.platform_academy_applications"))


@auth_bp.route("/admin/audit-logs")
@login_required
@role_required("superadmin")
def view_audit_logs():
    page = request.args.get("page", 1, type=int)
    # Paginate descending so newest are first
    pagination = AuditLog.query.order_by(AuditLog.created_at.desc()).paginate(
        page=page, per_page=50, error_out=False
    )
    return render_template("auth/audit_logs.html", pagination=pagination)
