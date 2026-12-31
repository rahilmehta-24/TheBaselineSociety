"""User authentication, registration, profile, and court PIN routes."""

from app.services.utils.time_utils import now_utc
from flask import current_app, flash, g, redirect, render_template, request, session, url_for

from app.core.security import (
    create_user_session,
    get_current_user,
    login_required,
    revoke_single_session,
    role_required,
)
from app.domain.models import Player, Tournament, TournamentStaff, User, db
from app.services.utils.validation import (
    normalize_gender,
    normalize_skill_level,
    validate_dob,
    validate_email,
    validate_mobile,
    validate_name,
    validate_password,
    validate_username,
)


from app.web.controllers.auth import auth_bp


@auth_bp.route("/login", methods=["GET", "POST"])
def login():
    if get_current_user():
        return redirect(url_for("player.dashboard"))

    if request.method == "POST":
        import time
        from app.services.two_factor_service import PRIVILEGED_2FA_ROLES
        from app.services.utils.rate_limiter import (
            check_rate_limit,
            get_client_ip,
            record_account_failure,
            reset_rate_limit,
        )

        client_ip = get_client_ip()
        allowed, retry_after = check_rate_limit(
            f"web_login_{client_ip}", max_requests=10, window_seconds=60
        )
        if not allowed:
            flash(
                f"Too many login attempts. Please wait {retry_after} seconds before trying again.",
                "error",
            )
            return render_template("auth/login.html")

        username = request.form.get("username", "").strip()
        password = request.form.get("password") or ""

        ip_acct_key = f"login_ip_acct_{client_ip}_{username.lower()}" if username else None
        if ip_acct_key:
            acct_allowed, acct_retry = check_rate_limit(ip_acct_key, max_requests=10, window_seconds=300)
            if not acct_allowed:
                flash(
                    f"Too many login attempts for this account from your IP. Please wait {acct_retry} seconds before trying again.",
                    "error",
                )
                return render_template("auth/login.html")

        user = (
            User.query.filter(
                db.or_(
                    db.func.lower(User.username) == username.lower(),
                    db.func.lower(User.email) == username.lower(),
                )
            ).first()
            if username
            else None
        )

        if user and (
            user.role == "deleted"
            or user.account_status == "DEACTIVATED"
            or user.username == "anonymous_registrations"
            or user.email in ("anonymous@tourneypro.com", "anonymous@thebaselinesociety.com")
        ):
            flash("Invalid username or password.", "error")
            return redirect(url_for("auth.login"))

        if user and user.check_password(password):
            if user.account_status == "SUSPENDED":
                flash("This account has been suspended. Please contact support.", "error")
                return render_template("auth/login.html"), 403

            if not user.is_email_verified:
                flash(
                    "Please verify your email address before signing in. Check your inbox or request a new verification link.",
                    "warning",
                )
                return render_template("auth/login.html", show_resend_verification=True), 403

            if ip_acct_key:
                reset_rate_limit(ip_acct_key)
            reset_rate_limit(f"login_fail_acct_{user.id}")

            next_url = request.args.get("next") or request.form.get("next")
            if user.is_2fa_enabled:
                session.clear()
                session["pending_2fa_user_id"] = user.id
                session["pending_2fa_tv"] = user.token_version or 1
                if next_url and next_url.startswith("/") and not next_url.startswith("//"):
                    session["pending_2fa_next"] = next_url
                session.permanent = True
                return redirect(url_for("auth.verify_2fa"))

            # Session fixation protection: clear existing session first
            session.clear()
            session["user_id"] = user.id
            session["token_version"] = user.token_version or 1
            session["sid"] = create_user_session(user)
            session.permanent = True
            g.current_user = user

            # Step 1-3: Verify profile exists for authenticated user; initialize if missing
            from app.services.user_service import ensure_user_profile

            ensure_user_profile(user.id)

            if (
                current_app.config.get("ENFORCE_PRIVILEGED_2FA")
                and user.role in PRIVILEGED_2FA_ROLES
                and not user.is_2fa_enabled
            ):
                session["setup_2fa_required"] = True
                flash("Two-Factor Authentication setup is required for your role.", "warning")
                return redirect(url_for("auth.setup_2fa"))

            flash(f"Welcome back, {user.username}!", "success")
            if next_url and next_url.startswith("/") and not next_url.startswith("//"):
                return redirect(next_url)
            # Redirect authenticated user to their own profile dashboard
            return redirect(url_for("player.dashboard"))
        else:
            if user:
                delay = record_account_failure(f"login_fail_acct_{user.id}")
                if delay > 0 and not current_app.config.get("TESTING"):
                    time.sleep(delay)
            flash("Invalid username or password.", "error")

    return render_template("auth/login.html")


@auth_bp.route("/register", methods=["GET", "POST"])
def register():
    if get_current_user():
        return redirect(url_for("player.dashboard"))

    next_url = request.args.get("next") or request.form.get("next") or ""

    if request.method == "POST":
        from app.services.utils.rate_limiter import (
            check_rate_limit,
            get_client_ip,
            reset_rate_limit,
        )

        client_ip = get_client_ip()
        allowed, retry_after = check_rate_limit(
            f"web_register_{client_ip}", max_requests=10, window_seconds=60
        )
        if not allowed:
            flash(
                f"Too many registration attempts. Please wait {retry_after} seconds before trying again.",
                "error",
            )
            return render_template("auth/register.html", next_url=next_url)

        username = request.form.get("username", "").strip()
        email = request.form.get("email", "").strip()
        password = request.form.get("password")
        password_confirm = request.form.get("password_confirm")
        name = request.form.get("name", username).strip() or username
        contact_number = request.form.get("contact_number", "").strip()
        registration_intent = request.form.get("registration_intent", "user").strip().lower()
        if registration_intent not in ("user", "player"):
            registration_intent = "user"

        ok, u_clean = validate_username(username)
        if not ok:
            flash(u_clean, "error")
            return render_template("auth/register.html", next_url=next_url)
        username = u_clean

        ok, e_clean = validate_email(email, required=True)
        if not ok:
            flash(e_clean, "error")
            return render_template("auth/register.html", next_url=next_url)
        email = e_clean

        ok, p_clean = validate_password(password, min_length=8)
        if not ok:
            flash(p_clean, "error")
            return render_template("auth/register.html", next_url=next_url)

        if password_confirm is not None and password != password_confirm:
            flash("Passwords do not match. Please verify your password.", "error")
            return render_template("auth/register.html", next_url=next_url)

        ok, n_clean = validate_name(name, min_len=2, field_name="Full Name")
        if not ok:
            flash(n_clean, "error")
            return render_template("auth/register.html", next_url=next_url)
        name = n_clean

        if contact_number:
            ok, mob_clean = validate_mobile(contact_number, required=False)
            if not ok:
                flash(mob_clean, "error")
                return render_template("auth/register.html", next_url=next_url)
            contact_number = mob_clean

        dob_str = request.form.get("dob", "").strip()
        dob = None
        if dob_str:
            ok, dob_res = validate_dob(dob_str, field_name="Date of Birth")
            if not ok:
                flash(dob_res, "error")
                return render_template("auth/register.html", next_url=next_url)
            dob = dob_res

        from app.services.user_service import register_user

        result = register_user(
            username=username,
            email=email,
            password=password,
            password_confirm=password_confirm,
            full_name=name,
            registration_intent=registration_intent,
            gender=request.form.get("gender"),
            dob=dob,
            contact_number=contact_number,
            nationality=request.form.get("nationality"),
            height=request.form.get("height"),
            weight=request.form.get("weight"),
            blood_group=request.form.get("blood_group"),
            address=request.form.get("address"),
            coach=request.form.get("coach"),
            academy=request.form.get("academy"),
        )

        if not result.success:
            flash(result.message, "error")
            return render_template("auth/register.html", next_url=next_url)

        reset_rate_limit(f"web_register_{client_ip}")
        flash(result.message, result.category)
        if next_url and next_url.startswith("/") and not next_url.startswith("//"):
            return redirect(url_for("auth.login", next=next_url))
        return redirect(url_for("auth.login"))

    return render_template("auth/register.html", next_url=next_url)


@auth_bp.route("/profile/complete", methods=["GET", "POST"])
@login_required
def complete_profile():
    """Stage 2 Profile Completion Gateway."""
    user = get_current_user()
    next_url = request.args.get("next") or request.form.get("next") or ""

    player = Player.query.filter_by(user_id=user.id).first()

    from app.domain.constants import COMPETITION_CATEGORIES, AGE_CATEGORIES

    if request.method == "POST":
        full_name = request.form.get("full_name", user.full_name or user.username).strip()
        gender = normalize_gender(request.form.get("gender")) or ""
        dob_str = request.form.get("dob", "").strip()
        contact_number = request.form.get("contact_number", "").strip()
        primary_sport = request.form.get("primary_sport", "Tennis").strip()
        skill_level = normalize_skill_level(request.form.get("skill_level")) or ""
        preferred_competition_category = request.form.get(
            "preferred_competition_category", ""
        ).strip()
        emergency_contact_name = request.form.get("emergency_contact_name", "").strip()
        emergency_contact_phone = request.form.get("emergency_contact_phone", "").strip()
        nationality = request.form.get("nationality", "").strip()
        height = request.form.get("height", "").strip()
        weight = request.form.get("weight", "").strip()
        blood_group = request.form.get("blood_group", "").strip()
        address = request.form.get("address", "").strip()
        academy = request.form.get("academy", "").strip()
        coach = request.form.get("coach", "").strip()

        ok, n_clean = validate_name(full_name, min_len=2, field_name="Full Name")
        if not ok:
            flash(n_clean, "error")
            return render_template(
                "auth/complete_profile.html",
                user=user,
                player=player,
                next_url=next_url,
                competition_categories=COMPETITION_CATEGORIES,
                age_categories=AGE_CATEGORIES,
            )

        if not gender or gender not in ("Male", "Female", "Other"):
            flash("Please select a valid gender.", "error")
            return render_template(
                "auth/complete_profile.html",
                user=user,
                player=player,
                next_url=next_url,
                competition_categories=COMPETITION_CATEGORIES,
                age_categories=AGE_CATEGORIES,
            )

        ok, dob_clean = validate_dob(dob_str, field_name="Date of Birth")
        if not ok:
            flash(dob_clean, "error")
            return render_template(
                "auth/complete_profile.html",
                user=user,
                player=player,
                next_url=next_url,
                competition_categories=COMPETITION_CATEGORIES,
                age_categories=AGE_CATEGORIES,
            )

        ok, mob_clean = validate_mobile(contact_number, required=True, field_name="Mobile Number")
        if not ok:
            flash(mob_clean, "error")
            return render_template(
                "auth/complete_profile.html",
                user=user,
                player=player,
                next_url=next_url,
                competition_categories=COMPETITION_CATEGORIES,
                age_categories=AGE_CATEGORIES,
            )

        from app.services.user_service import complete_player_profile

        try:
            res = complete_player_profile(
                user_id=user.id,
                full_name=n_clean,
                gender=gender,
                dob=dob_clean,
                contact_number=mob_clean,
                primary_sport=primary_sport,
                skill_level=skill_level or None,
                preferred_competition_category=preferred_competition_category or None,
                emergency_contact_name=emergency_contact_name or None,
                emergency_contact_phone=emergency_contact_phone or None,
                nationality=nationality or None,
                height=height or None,
                weight=weight or None,
                blood_group=blood_group or None,
                address=address or None,
                academy=academy or None,
                coach=coach or None,
            )
        except Exception as e:
            import logging

            logging.error(f"Error completing player profile: {e}", exc_info=True)
            db.session.rollback()
            flash(
                "An error occurred while saving your profile. Please check the details and try again.",
                "error",
            )
            return render_template(
                "auth/complete_profile.html",
                user=user,
                player=player,
                next_url=next_url,
                competition_categories=COMPETITION_CATEGORIES,
                age_categories=AGE_CATEGORIES,
            )

        if not res.get("success"):
            flash(res.get("message", "Profile completion failed."), "error")
            return render_template(
                "auth/complete_profile.html",
                user=user,
                player=player,
                next_url=next_url,
                competition_categories=COMPETITION_CATEGORIES,
                age_categories=AGE_CATEGORIES,
            )

        flash(res.get("message"), "success")
        if next_url and next_url.startswith("/") and not next_url.startswith("//"):
            return redirect(next_url)
        return redirect(url_for("player.dashboard"))

    return render_template(
        "auth/complete_profile.html",
        user=user,
        player=player,
        next_url=next_url,
        competition_categories=COMPETITION_CATEGORIES,
        age_categories=AGE_CATEGORIES,
    )


@auth_bp.route("/verify-email/<token>")
def verify_email(token):
    from app.services.user_service import verify_user_email

    res = verify_user_email(token)
    if res.get("success"):
        flash(res.get("message"), "success")
    else:
        flash(res.get("message"), "error")
    return redirect(url_for("auth.login"))


@auth_bp.route("/forgot-password", methods=["GET", "POST"])
def forgot_password():
    if request.method == "POST":
        from app.services.utils.rate_limiter import check_rate_limit, get_client_ip

        client_ip = get_client_ip()
        allowed, retry_after = check_rate_limit(
            f"web_forgot_pw_{client_ip}", max_requests=5, window_seconds=60
        )
        if not allowed:
            flash(
                f"Too many password reset requests. Please wait {retry_after} seconds.",
                "error",
            )
            return render_template("auth/forgot_password.html")

        email = request.form.get("email", "").strip()
        ok, e_clean = validate_email(email, required=True)
        if not ok:
            flash(e_clean, "error")
            return render_template("auth/forgot_password.html")

        from app.services.user_service import request_password_reset

        res = request_password_reset(e_clean)
        flash(res.get("message"), "info")
        return redirect(url_for("auth.login"))
    return render_template("auth/forgot_password.html")


@auth_bp.route("/reset-password/<token>", methods=["GET", "POST"])
def reset_password(token):
    if request.method == "POST":
        from app.services.utils.rate_limiter import check_rate_limit, get_client_ip

        client_ip = get_client_ip()
        allowed, retry_after = check_rate_limit(
            f"web_reset_pw_{client_ip}", max_requests=10, window_seconds=60
        )
        if not allowed:
            flash(
                f"Too many password reset attempts. Please wait {retry_after} seconds.",
                "error",
            )
            return render_template("auth/reset_password.html", token=token)

        password = request.form.get("password")
        password_confirm = request.form.get("password_confirm")
        from app.services.user_service import reset_password_with_token

        res = reset_password_with_token(token, password, password_confirm)
        if res.get("success"):
            flash(res.get("message"), "success")
            return redirect(url_for("auth.login"))
        else:
            flash(res.get("message"), "error")
            return render_template("auth/reset_password.html", token=token)
    return render_template("auth/reset_password.html", token=token)


@auth_bp.route("/logout", methods=["POST"])
def logout():
    revoke_single_session(session.get("sid"))
    session.clear()
    g.current_user = None
    flash("You have been logged out.", "info")
    return redirect(url_for("auth.login"))


@auth_bp.route("/logout-everywhere", methods=["POST"])
@login_required
def logout_everywhere():
    user = get_current_user()
    if user:
        from app.services.user_service import revoke_user_sessions

        revoke_user_sessions(user)
    session.clear()
    g.current_user = None
    flash("All active sessions have been signed out.", "info")
    return redirect(url_for("auth.login"))


@auth_bp.route("/resend-verification", methods=["GET", "POST"])
def resend_verification():
    if request.method == "POST":
        from app.services.utils.rate_limiter import check_rate_limit, get_client_ip

        client_ip = get_client_ip()
        allowed, retry_after = check_rate_limit(
            f"web_resend_verify_{client_ip}", max_requests=5, window_seconds=300
        )
        if not allowed:
            flash(f"Too many requests. Please wait {retry_after} seconds.", "error")
            return render_template("auth/resend_verification.html")

        identifier = request.form.get("identifier", "").strip()
        from app.services.user_service import resend_verification_email

        res = resend_verification_email(identifier)
        flash(res.get("message", "Verification email sent if account is unverified."), "info")
        return redirect(url_for("auth.login"))

    return render_template("auth/resend_verification.html")


@auth_bp.route("/change-password", methods=["GET", "POST"])
@login_required
def change_password():
    user = get_current_user()
    if request.method == "POST":
        current_pw = request.form.get("current_password") or ""
        new_pw = request.form.get("new_password") or ""
        confirm_pw = request.form.get("password_confirm")

        from app.services.user_service import change_user_password

        res = change_user_password(user, current_pw, new_pw, confirm_pw)
        if not res.get("success"):
            flash(res.get("message", "Could not update password."), "error")
            return render_template("auth/change_password.html"), 400

        # Keep current browser session active while invalidating all other sessions
        session["token_version"] = user.token_version
        flash("Password updated! All other sessions have been signed out.", "success")
        return redirect(url_for("auth.profile"))

    return render_template("auth/change_password.html")


@auth_bp.route("/2fa/verify", methods=["GET", "POST"])
def verify_2fa():
    pending_uid = session.get("pending_2fa_user_id")
    pending_tv = session.get("pending_2fa_tv")
    if not pending_uid:
        return redirect(url_for("auth.login"))

    user = db.session.get(User, pending_uid)
    if (
        not user
        or user.role == "deleted"
        or user.account_status != "ACTIVE"
        or not user.is_2fa_enabled
        or pending_tv != (user.token_version or 1)
    ):
        session.clear()
        flash("Your login session expired. Please sign in again.", "warning")
        return redirect(url_for("auth.login"))

    if request.method == "POST":
        from app.services.utils.rate_limiter import check_rate_limit, get_client_ip, reset_rate_limit

        client_ip = get_client_ip()
        ip_ok, ip_retry = check_rate_limit(
            f"2fa_verify_ip_{client_ip}", max_requests=15, window_seconds=300
        )
        if not ip_ok:
            flash(f"Too many 2FA attempts. Please wait {ip_retry} seconds.", "error")
            return render_template("auth/verify_2fa.html"), 429

        user_ok, user_retry = check_rate_limit(
            f"2fa_verify_user_{user.id}", max_requests=5, window_seconds=300
        )
        if not user_ok:
            session.clear()
            flash(
                f"Too many failed 2FA attempts. Please wait {user_retry} seconds and sign in again.",
                "error",
            )
            return redirect(url_for("auth.login"))

        code = request.form.get("code", "").strip()
        from app.services.two_factor_service import verify_2fa_challenge

        if not verify_2fa_challenge(user, code):
            flash("Invalid authentication or backup code.", "error")
            return render_template("auth/verify_2fa.html"), 401

        reset_rate_limit(f"2fa_verify_user_{user.id}")
        next_url = session.get("pending_2fa_next")
        session.clear()
        session["user_id"] = user.id
        session["token_version"] = user.token_version or 1
        session["sid"] = create_user_session(user)
        session.permanent = True
        g.current_user = user

        from app.services.user_service import ensure_user_profile

        ensure_user_profile(user.id)
        flash("Authenticated", "success")
        if next_url and next_url.startswith("/") and not next_url.startswith("//"):
            return redirect(next_url)
        return redirect(url_for("main.index"))

    return render_template("auth/verify_2fa.html")


@auth_bp.route("/2fa/setup", methods=["GET", "POST"])
@login_required
def setup_2fa():
    user = get_current_user()
    if user.is_2fa_enabled:
        flash(
            "Two-factor authentication is already enabled. Disable it with your password and current code first.",
            "warning",
        )
        return redirect(url_for("auth.profile"))

    from app.services.two_factor_service import (
        encrypt_totp_secret,
        generate_backup_codes,
        generate_totp_secret,
        get_totp_qr_data_uri,
        get_totp_uri,
        verify_totp_code,
    )

    if request.method == "POST":
        code = request.form.get("code", "").strip()
        secret = session.get("pending_2fa_secret")
        if not secret:
            flash("2FA setup session expired. Please try again.", "error")
            return redirect(url_for("auth.setup_2fa"))

        if not session.get("setup_2fa_required"):
            password = request.form.get("password") or ""
            if not user.check_password(password):
                flash("Incorrect password. Current password is required to enable 2FA.", "error")
                otpauth_uri = get_totp_uri(user, secret)
                return render_template(
                    "auth/setup_2fa.html",
                    secret=secret,
                    otpauth_uri=otpauth_uri,
                    qr_data_uri=get_totp_qr_data_uri(otpauth_uri),
                    backup_codes=None,
                ), 400

        if not verify_totp_code(secret, code):
            flash("Invalid 6-digit code. Please check your authenticator app and try again.", "error")
            otpauth_uri = get_totp_uri(user, secret)
            return render_template(
                "auth/setup_2fa.html",
                secret=secret,
                otpauth_uri=otpauth_uri,
                qr_data_uri=get_totp_qr_data_uri(otpauth_uri),
                backup_codes=None,
            ), 400

        plain_codes, hashed_json = generate_backup_codes()
        user.totp_secret = encrypt_totp_secret(secret)
        user.is_2fa_enabled = True
        user.last_totp_timestep = None
        user.two_factor_backup_codes = hashed_json
        db.session.commit()
        session.pop("pending_2fa_secret", None)
        session.pop("setup_2fa_required", None)
        flash("Two-factor authentication is now enabled! Save your backup codes.", "success")
        return render_template(
            "auth/setup_2fa.html",
            secret=secret,
            otpauth_uri="",
            qr_data_uri="",
            backup_codes=plain_codes,
        )

    secret = generate_totp_secret()
    session["pending_2fa_secret"] = secret
    otpauth_uri = get_totp_uri(user, secret)
    return render_template(
        "auth/setup_2fa.html",
        secret=secret,
        otpauth_uri=otpauth_uri,
        qr_data_uri=get_totp_qr_data_uri(otpauth_uri),
        backup_codes=None,
    )


@auth_bp.route("/2fa/disable", methods=["POST"])
@login_required
def disable_2fa():
    user = get_current_user()
    if not user.is_2fa_enabled:
        flash("Two-factor authentication is not enabled.", "info")
        return redirect(url_for("auth.profile"))

    password = request.form.get("password") or ""
    code = request.form.get("code", "").strip()
    if not user.check_password(password):
        flash("Incorrect password. Two-factor authentication was not disabled.", "error")
        return redirect(url_for("auth.profile"))

    from app.services.two_factor_service import verify_2fa_challenge

    if not code or not verify_2fa_challenge(user, code):
        flash("Invalid 2FA code. Two-factor authentication was not disabled.", "error")
        return redirect(url_for("auth.profile"))

    user.is_2fa_enabled = False
    user.totp_secret = None
    user.two_factor_backup_codes = None
    db.session.commit()
    flash("Two-factor authentication has been disabled.", "info")
    return redirect(url_for("auth.profile"))


def _safe_referrer_or(fallback_url: str) -> str:
    ref = request.referrer
    if ref and (
        ref.startswith(request.host_url)
        or (ref.startswith("/") and not ref.startswith("//"))
    ):
        return ref
    return fallback_url


@auth_bp.route("/organizer/activate", methods=["POST"])
@login_required
def activate_organizer():
    """Self-service tournament organizer activation with fair play agreement and auditing."""
    user = get_current_user()
    org_name = request.form.get("organization_name", "").strip()
    contact_phone = request.form.get("contact_phone", "").strip()
    agreed_terms = request.form.get("agreed_terms")

    if not org_name or len(org_name) < 3:
        flash("Organization, club, or host name must be at least 3 characters.", "error")
        return redirect(_safe_referrer_or(url_for("player.dashboard")))

    if not agreed_terms:
        flash("You must agree to the Tournament Organizer Fair Play & Security terms.", "error")
        return redirect(_safe_referrer_or(url_for("player.dashboard")))

    # Update role to organizer (never self-promote to admin)
    if user.role not in ("organizer", "admin", "superadmin"):
        user.role = "organizer"
    user.admin_requested = False

    player = Player.query.filter_by(user_id=user.id).first()
    if player:
        if not player.academy:
            player.academy = org_name
        if contact_phone and not player.contact_number:
            player.contact_number = contact_phone

    from app.services.utils.audit import log_audit

    log_audit(
        action_type="organizer_self_activation",
        target_id=user.id,
        target_name=user.username,
        reason="Self-Service Organizer Activation",
        explanation=f"User activated tournament organizer status for club/org '{org_name}'.",
        user_id=user.id,
    )

    db.session.commit()
    flash(
        f"Organizer status activated! Welcome to the Baseline Society Tournament Host Network, {org_name}.",
        "success",
    )
    return redirect(url_for("tournament.create_tournament"))


@auth_bp.route("/request-admin", methods=["POST"])
@login_required
def request_admin():
    user = get_current_user()
    if user.role == "user":
        user.admin_requested = not user.admin_requested
        db.session.commit()
        if user.admin_requested:
            flash("Admin access requested. A superadmin will review your request.", "success")
        else:
            flash("Admin access request cancelled.", "info")
    return redirect(_safe_referrer_or(url_for("main.index")))


@auth_bp.route("/profile")
@login_required
def profile():
    user = get_current_user()
    if not user.profile_completed and user.role not in ["admin", "superadmin"]:
        flash("Please complete your profile to view your full profile.", "info")
        return redirect(url_for("auth.complete_profile", next=url_for("auth.profile")))
    users = []
    if user.role == "superadmin":
        users = User.query.order_by(User.username).all()
    from app.services.profile_unification_service import find_claimable_guest_players

    claimable_guests = find_claimable_guest_players(user)
    return render_template(
        "auth/profile.html",
        user=user,
        users=users,
        claimable_guests=claimable_guests,
    )


@auth_bp.route("/profile/claim-player", methods=["POST"])
@login_required
def claim_guest_player():
    user = get_current_user()
    source_player_id = request.form.get("source_player_id", type=int)
    if not source_player_id:
        flash("No guest profile selected.", "error")
        return redirect(url_for("auth.profile"))

    from app.services.profile_unification_service import claim_guest_player_for_user

    ok, msg = claim_guest_player_for_user(user, source_player_id)
    flash(msg, "success" if ok else "error")
    return redirect(url_for("auth.profile"))


@auth_bp.route("/profile/link-account", methods=["POST"])
@login_required
def link_account():
    from app.services.utils.rate_limiter import check_rate_limit, get_client_ip

    user = get_current_user()
    client_ip = get_client_ip()
    user_ok, user_retry = check_rate_limit(
        f"link_acct_user_{user.id}", max_requests=5, window_seconds=300
    )
    if not user_ok:
        flash(f"Too many account link attempts. Please wait {user_retry} seconds.", "error")
        return redirect(url_for("auth.profile")), 429

    ip_ok, ip_retry = check_rate_limit(
        f"link_acct_ip_{client_ip}", max_requests=10, window_seconds=300
    )
    if not ip_ok:
        flash(f"Too many account link attempts. Please wait {ip_retry} seconds.", "error")
        return redirect(url_for("auth.profile")), 429

    identifier = request.form.get("identifier", "")
    password = request.form.get("password", "")
    totp_code = request.form.get("totp_code", "")

    from app.services.profile_unification_service import request_account_link

    ok, msg = request_account_link(user, identifier, password, totp_code=totp_code or None)
    flash(msg, "success" if ok else "error")
    return redirect(url_for("auth.profile"))


@auth_bp.route("/profile/confirm-link/<token>", methods=["GET", "POST"])
@login_required
def confirm_link_account(token):
    if request.method == "POST":
        from app.services.profile_unification_service import confirm_account_link

        ok, msg = confirm_account_link(token)
        flash(msg, "success" if ok else "error")
        return redirect(url_for("auth.profile"))

    from app.domain.models import AccountLinkRequest

    req = AccountLinkRequest.query.filter_by(token=(token or "").strip()).first()
    if not req or req.consumed_at is not None or req.expires_at < now_utc():
        flash("This account link confirmation link has expired or already been used.", "error")
        return redirect(url_for("auth.profile"))

    secondary = db.session.get(User, req.secondary_user_id)
    return render_template(
        "auth/confirm_link.html",
        secondary_username=secondary.username if secondary else "secondary account",
    )


@auth_bp.route("/profile/clear_database", methods=["POST"])
@login_required
@role_required("superadmin")
def clear_user_database():
    target_user_id = request.form.get("user_id", type=int)
    if not target_user_id:
        flash("No user selected.", "error")
        return redirect(url_for("auth.profile"))

    target_user = User.query.get_or_404(target_user_id)

    from app.domain.models import Tournament, Player

    try:
        # Delete user's players
        Player.query.filter_by(user_id=target_user.id).delete()

        # Get user's tournaments
        tournaments = Tournament.query.filter_by(user_id=target_user.id).all()
        for t in tournaments:
            db.session.delete(t)  # Cascade delete will handle related models

        db.session.commit()
        flash(f"Successfully cleared all data for user {target_user.username}.", "success")
    except Exception as e:
        db.session.rollback()
        flash(f"Error clearing data: {str(e)}", "error")

    return redirect(url_for("auth.profile"))


@auth_bp.route("/score-login", methods=["GET", "POST"])
def global_score_login():
    """Global Score Logger sign-in using a tournament's unique 6-digit Court PIN."""
    available_tournaments = Tournament.query.order_by(Tournament.created_at.desc()).all()

    if request.method == "POST":
        from app.services.utils.rate_limiter import (
            check_rate_limit,
            get_client_ip,
            reset_rate_limit,
        )

        client_ip = get_client_ip()
        rate_key = f"court_pin_global_{client_ip}"
        allowed, retry_after = check_rate_limit(rate_key, max_requests=10, window_seconds=60)
        if not allowed:
            flash(
                f"Too many PIN attempts. Please wait {retry_after} seconds before trying again.",
                "error",
            )
            return render_template(
                "auth/score_login.html",
                tournament=None,
                available_tournaments=available_tournaments,
            )

        tournament_id = request.form.get("tournament_id", type=int)
        tournament = db.session.get(Tournament, tournament_id) if tournament_id else None
        if not tournament:
            flash(
                "Please select a tournament before entering your 6-digit Court PIN.",
                "error",
            )
            return render_template(
                "auth/score_login.html",
                tournament=None,
                available_tournaments=available_tournaments,
            )

        pin = request.form.get("pin", "").strip()
        if not pin or len(pin) != 6 or not pin.isdigit():
            flash("Please enter a valid 6-digit PIN.", "error")
            return render_template(
                "auth/score_login.html",
                tournament=None,
                available_tournaments=available_tournaments,
                selected_tournament_id=tournament.id,
            )

        matches = TournamentStaff.query.filter_by(
            access_pin=pin, tournament_id=tournament.id
        ).all()

        if not matches:
            flash("Invalid 6-digit Court PIN. Please verify with your tournament admin.", "error")
            return render_template(
                "auth/score_login.html",
                tournament=None,
                available_tournaments=available_tournaments,
                selected_tournament_id=tournament.id,
            )

        now = now_utc()
        valid_matches = [s for s in matches if not s.pin_expires_at or s.pin_expires_at > now]
        if not valid_matches:
            flash(
                "This court access PIN has expired. Please request a new PIN from the tournament organizer.",
                "error",
            )
            return render_template(
                "auth/score_login.html",
                tournament=None,
                available_tournaments=available_tournaments,
                selected_tournament_id=tournament.id,
            )

        staff = valid_matches[0]
        reset_rate_limit(rate_key)
        session[f"court_pin_staff_{tournament.id}"] = {
            "staff_id": staff.id,
            "court": staff.assigned_court,
            "role": staff.role,
        }
        flash(f"Score Logger Mode activated for {tournament.name}.", "success")
        return redirect(url_for("tournament.order_of_play", slug=tournament.url_slug))

    return render_template(
        "auth/score_login.html",
        tournament=None,
        available_tournaments=available_tournaments,
    )


@auth_bp.route("/t/<slug>/score-login", methods=["GET", "POST"])
@auth_bp.route("/tournaments/<slug>/score-login", methods=["GET", "POST"])
def court_score_login(slug):
    """Allow court umpires/officials to sign in using a 6-digit court access PIN."""
    tournament = Tournament.query.filter_by(url_slug=slug).first_or_404()

    if request.method == "POST":
        from app.services.utils.rate_limiter import (
            check_rate_limit,
            get_client_ip,
            reset_rate_limit,
        )

        client_ip = get_client_ip()
        rate_key = f"court_pin_{tournament.id}_{client_ip}"
        allowed, retry_after = check_rate_limit(rate_key, max_requests=10, window_seconds=60)
        if not allowed:
            flash(
                f"Too many PIN attempts. Please wait {retry_after} seconds before trying again.",
                "error",
            )
            return render_template("auth/score_login.html", tournament=tournament)

        pin = request.form.get("pin", "").strip()
        if not pin or len(pin) != 6 or not pin.isdigit():
            flash("Please enter a valid 6-digit PIN.", "error")
            return render_template("auth/score_login.html", tournament=tournament)

        staff = TournamentStaff.query.filter_by(tournament_id=tournament.id, access_pin=pin).first()

        if not staff:
            flash("Invalid access PIN for this tournament.", "error")
            return render_template("auth/score_login.html", tournament=tournament)

        if staff.pin_expires_at and staff.pin_expires_at < now_utc():
            flash(
                "This court access PIN has expired. Please request a new PIN from the tournament organizer.",
                "error",
            )
            return render_template("auth/score_login.html", tournament=tournament)

        reset_rate_limit(rate_key)

        session[f"court_pin_staff_{tournament.id}"] = {
            "staff_id": staff.id,
            "court": staff.assigned_court,
            "role": staff.role,
        }
        court_label = f" for {staff.assigned_court}" if staff.assigned_court else ""
        flash(f"Court Scoring Mode activated{court_label}.", "success")
        return redirect(url_for("tournament.order_of_play", slug=tournament.url_slug))

    return render_template("auth/score_login.html", tournament=tournament)


@auth_bp.route("/t/<slug>/score-logout")
@auth_bp.route("/tournaments/<slug>/score-logout")
def court_score_logout(slug):
    """End court scoring session."""
    tournament = Tournament.query.filter_by(url_slug=slug).first_or_404()
    session.pop(f"court_pin_staff_{tournament.id}", None)
    flash("Exited Court Scoring Mode.", "info")
    return redirect(url_for("tournament.view_tournament", slug=tournament.url_slug))
