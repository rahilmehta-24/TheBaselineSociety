import secrets
import uuid
from datetime import datetime, timedelta

from flask import current_app, jsonify, request
from flask_jwt_extended import (
    create_access_token,
    create_refresh_token,
    decode_token,
    get_jwt,
    get_jwt_identity,
    jwt_required,
    verify_jwt_in_request,
)

from . import api_bp
from app.domain.models import (
    DeviceRegistration,
    InAppNotification,
    RefreshToken,
    Tournament,
    TournamentStaff,
    User,
    UserNotificationPreferences,
    UserSession,
    db,
)
from app.domain.schemas import notification_preferences_schema, notifications_schema
from app.services.utils.time_utils import now_utc


def _get_json_dict():
    """Safely parse JSON body and ensure it is a dict."""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return None
    return data


def _require_str(data: dict, key: str):
    """Return stripped non-empty string if present and str, else None."""
    val = data.get(key)
    if not isinstance(val, str):
        return None
    cleaned = val.strip()
    return cleaned if cleaned else None


def _optional_str(data: dict, key: str):
    """Return (True, str_or_None) if valid optional string, or (False, None) if wrong type."""
    if key not in data or data[key] is None:
        return True, None
    if not isinstance(data[key], str):
        return False, None
    return True, data[key]


def _issue_token_pair(user: User, family_id: str | None = None):
    """Issue a new access + refresh token pair and persist session + refresh token JTI."""
    tv = user.token_version or 1
    fam = family_id or uuid.uuid4().hex
    jti = uuid.uuid4().hex
    sid = uuid.uuid4().hex

    access_token = create_access_token(
        identity=str(user.id), additional_claims={"tv": tv, "sid": sid, "fam": fam}
    )
    refresh_token = create_refresh_token(
        identity=str(user.id),
        additional_claims={"tv": tv, "jti": jti, "fam": fam},
    )

    access_expires = current_app.config.get("JWT_ACCESS_TOKEN_EXPIRES", 3600)
    if isinstance(access_expires, (int, float)):
        sess_expires_at = now_utc() + timedelta(seconds=float(access_expires))
    else:
        sess_expires_at = now_utc() + access_expires

    expires_delta = current_app.config.get("JWT_REFRESH_TOKEN_EXPIRES", 30 * 86400)
    if isinstance(expires_delta, (int, float)):
        expires_at = now_utc() + timedelta(seconds=float(expires_delta))
    else:
        expires_at = now_utc() + expires_delta

    db.session.add(
        UserSession(
            user_id=user.id,
            session_id=sid,
            is_revoked=False,
            expires_at=sess_expires_at,
        )
    )
    db.session.add(
        RefreshToken(
            user_id=user.id,
            jti=jti,
            family_id=fam,
            is_revoked=False,
            expires_at=expires_at,
        )
    )
    db.session.commit()
    return access_token, refresh_token


def _user_payload(user: User) -> dict:
    return {
        "id": user.id,
        "username": user.username,
        "email": user.email,
        "role": user.role,
        "full_name": user.full_name,
        "registration_intent": user.registration_intent,
        "completion_percentage": user.completion_percentage,
        "profile_completed": user.profile_completed,
        "is_email_verified": user.is_email_verified,
        "is_2fa_enabled": bool(user.is_2fa_enabled),
        "account_status": user.account_status,
    }


@api_bp.route("/auth/login", methods=["POST"])
def login():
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
        f"api_login_{client_ip}", max_requests=10, window_seconds=60
    )
    if not allowed:
        return jsonify(
            {
                "success": False,
                "message": f"Too many login attempts. Please wait {retry_after} seconds before trying again.",
            }
        ), 429

    data = _get_json_dict()
    if data is None:
        return jsonify({"success": False, "message": "Request body must be a JSON object"}), 400

    username = _require_str(data, "username")
    raw_password = data.get("password")
    if not username or not isinstance(raw_password, str) or not raw_password:
        return jsonify(
            {"success": False, "message": "Username and password must be non-empty strings"}
        ), 400

    ip_acct_key = f"login_ip_acct_{client_ip}_{username.lower()}"
    acct_allowed, acct_retry = check_rate_limit(ip_acct_key, max_requests=10, window_seconds=300)
    if not acct_allowed:
        return jsonify(
            {
                "success": False,
                "message": f"Too many login attempts for this account from your IP. Please wait {acct_retry} seconds before trying again.",
            }
        ), 429

    user = User.query.filter(
        db.or_(
            db.func.lower(User.username) == username.lower(),
            db.func.lower(User.email) == username.lower(),
        )
    ).first()

    if user and (
        user.role == "deleted"
        or user.account_status == "DEACTIVATED"
        or user.username == "anonymous_registrations"
        or user.email in ("anonymous@tourneypro.com", "anonymous@thebaselinesociety.com")
    ):
        return jsonify({"success": False, "message": "Invalid credentials"}), 401

    if user and user.check_password(raw_password):
        if user.account_status == "SUSPENDED":
            return jsonify(
                {
                    "success": False,
                    "error_code": "ACCOUNT_SUSPENDED",
                    "message": "This account has been suspended. Please contact support.",
                }
            ), 403

        if not user.is_email_verified:
            return jsonify(
                {
                    "success": False,
                    "error_code": "EMAIL_NOT_VERIFIED",
                    "message": "Please verify your email address before signing in.",
                }
            ), 403

        reset_rate_limit(ip_acct_key)
        reset_rate_limit(f"login_fail_acct_{user.id}")

        if user.is_2fa_enabled:
            two_factor_token = create_access_token(
                identity=str(user.id),
                expires_delta=timedelta(minutes=5),
                additional_claims={"pending_2fa": True, "tv": user.token_version or 1},
            )
            return jsonify(
                {
                    "success": True,
                    "requires_2fa": True,
                    "two_factor_token": two_factor_token,
                    "message": "Two-factor authentication code required.",
                }
            ), 200

        if (
            current_app.config.get("ENFORCE_PRIVILEGED_2FA")
            and user.role in PRIVILEGED_2FA_ROLES
            and not user.is_2fa_enabled
        ):
            setup_only_token = create_access_token(
                identity=str(user.id),
                expires_delta=timedelta(minutes=15),
                additional_claims={"setup_2fa_only": True, "tv": user.token_version or 1},
            )
            return jsonify(
                {
                    "success": True,
                    "requires_2fa_setup": True,
                    "two_factor_setup_token": setup_only_token,
                    "message": "Two-factor authentication setup is required for your account role.",
                }
            ), 200

        from app.services.user_service import ensure_user_profile

        ensure_user_profile(user.id)

        access_token, refresh_token = _issue_token_pair(user)
        return jsonify(
            {
                "success": True,
                "access_token": access_token,
                "refresh_token": refresh_token,
                "user": _user_payload(user),
            }
        ), 200

    if user:
        delay = record_account_failure(f"login_fail_acct_{user.id}")
        if delay > 0 and not current_app.config.get("TESTING"):
            time.sleep(delay)

    return jsonify({"success": False, "message": "Invalid credentials"}), 401


@api_bp.route("/auth/register", methods=["POST"])
def register():
    from app.services.utils.rate_limiter import check_rate_limit, get_client_ip, reset_rate_limit

    client_ip = get_client_ip()
    allowed, retry_after = check_rate_limit(
        f"api_register_{client_ip}", max_requests=5, window_seconds=60
    )
    if not allowed:
        return jsonify(
            {
                "success": False,
                "message": f"Too many registration attempts. Please wait {retry_after} seconds before trying again.",
            }
        ), 429

    data = _get_json_dict()
    if data is None:
        return jsonify({"success": False, "message": "Request body must be a JSON object"}), 400

    username = _require_str(data, "username")
    email = _require_str(data, "email")
    password = data.get("password")
    if not username or not email or not isinstance(password, str) or not password:
        return jsonify({"success": False, "message": "Missing or invalid required fields"}), 400

    for opt_key in (
        "password_confirm",
        "full_name",
        "name",
        "registration_intent",
        "gender",
        "contact_number",
    ):
        ok_type, _ = _optional_str(data, opt_key)
        if not ok_type:
            return jsonify({"success": False, "message": f"Field '{opt_key}' must be a string"}), 400

    from app.services.user_service import register_user

    result = register_user(
        username=username,
        email=email,
        password=password,
        password_confirm=data.get("password_confirm"),
        full_name=data.get("full_name") or data.get("name"),
        registration_intent=data.get("registration_intent") or "user",
        gender=data.get("gender"),
        contact_number=data.get("contact_number"),
    )

    if not result.success:
        return jsonify({"success": False, "message": result.message}), result.status_code

    reset_rate_limit(f"api_register_{client_ip}")
    user = result.user
    return jsonify(
        {
            "success": True,
            "requires_email_verification": True,
            "message": "Registration successful! Please check your email to verify your account before signing in.",
            "category": result.category,
            "is_clean": result.is_clean,
            "has_existing_data": result.has_existing_data,
            "verification_failed": result.verification_failed,
            "user": _user_payload(user),
        }
    ), 201


@api_bp.route("/auth/profile/complete", methods=["POST"])
@jwt_required()
def complete_profile():
    """Stage 2 Onboarding: Complete athletic player profile and calculate percentage."""
    current_user_id = int(get_jwt_identity())
    data = request.get_json() or {}

    dob_val = None
    if data.get("dob"):
        try:
            dob_val = datetime.strptime(str(data["dob"]), "%Y-%m-%d").date()
        except ValueError:
            return jsonify(
                {"success": False, "message": "Invalid date format for dob (YYYY-MM-DD required)"}
            ), 400

    from app.services.user_service import complete_player_profile

    res = complete_player_profile(
        user_id=current_user_id,
        full_name=data.get("full_name") or data.get("name"),
        gender=data.get("gender"),
        dob=dob_val,
        contact_number=data.get("contact_number") or data.get("phone_number"),
        primary_sport=data.get("primary_sport", "Tennis"),
        skill_level=data.get("skill_level"),
        preferred_competition_category=data.get("preferred_competition_category"),
        emergency_contact_name=data.get("emergency_contact_name"),
        emergency_contact_phone=data.get("emergency_contact_phone"),
        nationality=data.get("nationality"),
        height=data.get("height"),
        weight=data.get("weight"),
        blood_group=data.get("blood_group"),
        address=data.get("address"),
        academy=data.get("academy"),
        coach=data.get("coach"),
        avatar_url=data.get("avatar_url"),
        bio=data.get("bio"),
    )
    status_code = 200 if res.get("success") else 400
    return jsonify(res), status_code


@api_bp.route("/auth/verify-email", methods=["POST"])
def verify_email():
    data = request.get_json(silent=True)
    if data is not None and not isinstance(data, dict):
        return jsonify({"success": False, "message": "Request body must be a JSON object"}), 400
    data = data or {}
    raw_token = data.get("token") if "token" in data else request.args.get("token")
    if not isinstance(raw_token, str) or not raw_token.strip():
        return jsonify({"success": False, "message": "Verification token required"}), 400

    from app.services.user_service import verify_user_email

    res = verify_user_email(raw_token.strip())
    status_code = 200 if res.get("success") else res.get("status_code", 400)
    return jsonify({"success": bool(res.get("success")), "message": res.get("message", "")}), status_code


@api_bp.route("/auth/resend-verification", methods=["POST"])
def resend_verification():
    from app.services.utils.rate_limiter import check_rate_limit, get_client_ip

    client_ip = get_client_ip()
    allowed, retry_after = check_rate_limit(
        f"api_resend_verify_{client_ip}", max_requests=5, window_seconds=300
    )
    if not allowed:
        return jsonify(
            {
                "success": False,
                "message": f"Too many requests. Please wait {retry_after} seconds.",
            }
        ), 429

    data = _get_json_dict()
    if data is None:
        return jsonify({"success": False, "message": "Request body must be a JSON object"}), 400

    identifier = _require_str(data, "email") or _require_str(data, "username")
    if not identifier:
        return jsonify({"success": False, "message": "Email or username is required"}), 400

    from app.services.user_service import resend_verification_email

    res = resend_verification_email(identifier)
    return jsonify({"success": True, "message": res.get("message", "")}), 200


@api_bp.route("/auth/forgot-password", methods=["POST"])
def forgot_password():
    data = _get_json_dict()
    if data is None:
        return jsonify({"success": False, "message": "Request body must be a JSON object"}), 400

    email = _require_str(data, "email")
    if not email:
        return jsonify({"success": False, "message": "Email must be a non-empty string"}), 400

    from app.services.user_service import request_password_reset

    res = request_password_reset(email)
    return jsonify({"success": True, "message": res.get("message", "")}), 200


@api_bp.route("/auth/reset-password", methods=["POST"])
def reset_password():
    data = _get_json_dict()
    if data is None:
        return jsonify({"success": False, "message": "Request body must be a JSON object"}), 400

    token = _require_str(data, "token")
    password = data.get("password")
    ok_confirm, password_confirm = _optional_str(data, "password_confirm")
    if not token or not isinstance(password, str) or not password:
        return jsonify(
            {"success": False, "message": "Token and new password must be non-empty strings"}
        ), 400
    if not ok_confirm:
        return jsonify({"success": False, "message": "password_confirm must be a string"}), 400

    from app.services.user_service import reset_password_with_token

    res = reset_password_with_token(token, password, password_confirm)
    status_code = 200 if res.get("success") else res.get("status_code", 400)
    return jsonify({"success": bool(res.get("success")), "message": res.get("message", "")}), status_code


@api_bp.route("/auth/refresh", methods=["POST"])
@jwt_required(refresh=True)
def refresh_token():
    current_user_id = get_jwt_identity()
    user = (
        db.session.get(User, int(current_user_id))
        if current_user_id and str(current_user_id).isdigit()
        else None
    )
    if not user or user.role == "deleted" or user.account_status in ("DEACTIVATED", "SUSPENDED"):
        return jsonify({"success": False, "message": "User not found or inactive"}), 401

    from app.services.two_factor_service import PRIVILEGED_2FA_ROLES

    if (
        current_app.config.get("ENFORCE_PRIVILEGED_2FA")
        and user.role in PRIVILEGED_2FA_ROLES
        and not user.is_2fa_enabled
    ):
        return jsonify(
            {
                "success": False,
                "error_code": "TWO_FACTOR_SETUP_REQUIRED",
                "message": "Two-factor authentication setup is required for your account role.",
            }
        ), 403

    claims = get_jwt()
    jti = claims.get("jti")
    family_id = claims.get("fam")

    if jti:
        stored = RefreshToken.query.filter_by(jti=jti, user_id=user.id).first()
        if not stored:
            return jsonify({"success": False, "message": "Refresh token unrecognized"}), 401
        if stored.is_revoked:
            # Reuse detected! Revoke entire token family and bump token_version
            from app.services.user_service import revoke_user_sessions

            if family_id:
                RefreshToken.query.filter_by(family_id=family_id).update(
                    {"is_revoked": True}, synchronize_session=False
                )
            revoke_user_sessions(user)
            return jsonify({"success": False, "message": "Refresh token reuse detected"}), 401
        stored.is_revoked = True

    new_access_token, new_refresh_token = _issue_token_pair(user, family_id=family_id)
    return jsonify(
        {
            "success": True,
            "access_token": new_access_token,
            "refresh_token": new_refresh_token,
        }
    ), 200


@api_bp.route("/auth/logout", methods=["POST"])
@jwt_required()
def api_logout():
    """Revoke only the current API session and its refresh token family without signing out other devices."""
    from app.core.security import revoke_single_session

    current_user_id = get_jwt_identity()
    claims = get_jwt()
    revoke_single_session(claims.get("sid"))

    fam = claims.get("fam")
    if fam and current_user_id and str(current_user_id).isdigit():
        RefreshToken.query.filter_by(
            user_id=int(current_user_id), family_id=fam, is_revoked=False
        ).update({"is_revoked": True}, synchronize_session=False)
        db.session.commit()

    data = request.get_json(silent=True)
    if isinstance(data, dict) and isinstance(data.get("refresh_token"), str):
        try:
            decoded_rt = decode_token(data["refresh_token"])
            rt_jti = decoded_rt.get("jti")
            if rt_jti:
                RefreshToken.query.filter_by(jti=rt_jti).update(
                    {"is_revoked": True}, synchronize_session=False
                )
                db.session.commit()
        except Exception:
            pass

    return jsonify({"success": True, "message": "Logged out of current device"}), 200


@api_bp.route("/auth/logout-everywhere", methods=["POST"])
@jwt_required()
def api_logout_everywhere():
    """Revoke all active JWTs, sessions, and refresh tokens for the authenticated user."""
    current_user_id = get_jwt_identity()
    user = (
        db.session.get(User, int(current_user_id))
        if current_user_id and str(current_user_id).isdigit()
        else None
    )
    if user:
        from app.services.user_service import revoke_user_sessions

        revoke_user_sessions(user)
    return jsonify({"success": True, "message": "Logged out everywhere and all tokens revoked"}), 200


@api_bp.route("/auth/change-password", methods=["POST"])
@jwt_required()
def api_change_password():
    current_user_id = get_jwt_identity()
    user = (
        db.session.get(User, int(current_user_id))
        if current_user_id and str(current_user_id).isdigit()
        else None
    )
    if not user or user.role == "deleted" or user.account_status in ("DEACTIVATED", "SUSPENDED"):
        return jsonify({"success": False, "message": "User not found or inactive"}), 401

    from app.services.two_factor_service import PRIVILEGED_2FA_ROLES

    if (
        current_app.config.get("ENFORCE_PRIVILEGED_2FA")
        and user.role in PRIVILEGED_2FA_ROLES
        and not user.is_2fa_enabled
    ):
        return jsonify(
            {
                "success": False,
                "error_code": "TWO_FACTOR_SETUP_REQUIRED",
                "message": "Two-factor authentication setup is required for your account role.",
            }
        ), 403

    data = _get_json_dict()
    if data is None:
        return jsonify({"success": False, "message": "Request body must be a JSON object"}), 400

    current_pw = data.get("current_password")
    new_pw = data.get("new_password")
    ok_confirm, confirm_pw = _optional_str(data, "password_confirm")
    if not isinstance(current_pw, str) or not isinstance(new_pw, str):
        return jsonify(
            {"success": False, "message": "current_password and new_password must be strings"}
        ), 400
    if not ok_confirm:
        return jsonify({"success": False, "message": "password_confirm must be a string"}), 400

    from app.services.user_service import change_user_password

    res = change_user_password(user, current_pw, new_pw, confirm_pw)
    if not res.get("success"):
        return jsonify({"success": False, "message": res.get("message")}), res.get("status_code", 400)

    access_token, refresh_token = _issue_token_pair(user)
    return jsonify(
        {
            "success": True,
            "message": res["message"],
            "access_token": access_token,
            "refresh_token": refresh_token,
        }
    ), 200


@api_bp.route("/auth/2fa/verify", methods=["POST"])
def api_verify_2fa():
    from app.services.utils.rate_limiter import check_rate_limit, get_client_ip, reset_rate_limit

    client_ip = get_client_ip()
    ip_ok, ip_retry = check_rate_limit(
        f"2fa_verify_ip_{client_ip}", max_requests=15, window_seconds=300
    )
    if not ip_ok:
        return jsonify(
            {"success": False, "message": f"Too many 2FA attempts. Wait {ip_retry}s."}
        ), 429

    data = _get_json_dict()
    if data is None:
        return jsonify({"success": False, "message": "Request body must be a JSON object"}), 400

    raw_token = _require_str(data, "two_factor_token")
    code = _require_str(data, "code")
    if not raw_token or not code:
        return jsonify(
            {"success": False, "message": "two_factor_token and code are required"}
        ), 400

    try:
        decoded = decode_token(raw_token)
    except Exception:
        return jsonify({"success": False, "message": "Invalid or expired 2FA token"}), 401

    if not decoded.get("pending_2fa"):
        return jsonify({"success": False, "message": "Invalid 2FA token"}), 401

    uid = decoded.get("sub")
    user = db.session.get(User, int(uid)) if uid and str(uid).isdigit() else None
    if (
        not user
        or user.role == "deleted"
        or user.account_status in ("DEACTIVATED", "SUSPENDED")
        or (decoded.get("tv") != (user.token_version or 1))
    ):
        return jsonify({"success": False, "message": "Session is no longer valid"}), 401

    user_ok, user_retry = check_rate_limit(
        f"2fa_verify_user_{user.id}", max_requests=5, window_seconds=300
    )
    if not user_ok:
        return jsonify(
            {"success": False, "message": f"Too many failed 2FA attempts. Wait {user_retry}s."}
        ), 429

    from app.services.two_factor_service import verify_2fa_challenge

    if not verify_2fa_challenge(user, code):
        return jsonify({"success": False, "message": "Invalid 2FA verification code"}), 401

    reset_rate_limit(f"2fa_verify_user_{user.id}")

    from app.services.user_service import ensure_user_profile

    ensure_user_profile(user.id)
    access_token, refresh_token = _issue_token_pair(user)
    return jsonify(
        {
            "success": True,
            "access_token": access_token,
            "refresh_token": refresh_token,
            "user": _user_payload(user),
        }
    ), 200


@api_bp.route("/auth/2fa/setup", methods=["POST"])
@jwt_required()
def api_setup_2fa():
    current_user_id = get_jwt_identity()
    user = db.session.get(User, int(current_user_id)) if str(current_user_id).isdigit() else None
    if not user or user.role == "deleted" or user.account_status != "ACTIVE":
        return jsonify({"success": False, "message": "User not found"}), 401

    if user.is_2fa_enabled:
        return jsonify(
            {
                "success": False,
                "message": "2FA is already enabled. Disable it with your password and current 2FA code first.",
            }
        ), 400

    from app.services.two_factor_service import (
        generate_totp_secret,
        get_totp_qr_data_uri,
        get_totp_uri,
    )

    secret = generate_totp_secret()
    otpauth_uri = get_totp_uri(user, secret)
    qr_svg_data_uri = get_totp_qr_data_uri(otpauth_uri)
    setup_token = create_access_token(
        identity=str(user.id),
        expires_delta=timedelta(minutes=10),
        additional_claims={"totp_setup_secret": secret, "tv": user.token_version or 1},
    )
    return jsonify(
        {
            "success": True,
            "secret": secret,
            "otpauth_uri": otpauth_uri,
            "qr_svg_data_uri": qr_svg_data_uri,
            "setup_token": setup_token,
        }
    ), 200


@api_bp.route("/auth/2fa/enable", methods=["POST"])
@jwt_required()
def api_enable_2fa():
    current_user_id = get_jwt_identity()
    user = db.session.get(User, int(current_user_id)) if str(current_user_id).isdigit() else None
    if not user or user.role == "deleted" or user.account_status != "ACTIVE":
        return jsonify({"success": False, "message": "User not found"}), 401

    if user.is_2fa_enabled:
        return jsonify({"success": False, "message": "2FA is already enabled."}), 400

    data = _get_json_dict()
    code = _require_str(data, "code") if data else None
    if not code:
        return jsonify({"success": False, "message": "Verification code is required"}), 400

    is_setup_only = bool(get_jwt().get("setup_2fa_only"))
    if not is_setup_only:
        password = data.get("password") if data else None
        if not isinstance(password, str) or not user.check_password(password):
            return jsonify({"success": False, "message": "Valid current password is required"}), 400

    secret = None
    setup_token = _require_str(data, "setup_token") if data else None
    if setup_token:
        try:
            decoded_setup = decode_token(setup_token)
            if (
                decoded_setup.get("sub") == str(user.id)
                and decoded_setup.get("tv") == (user.token_version or 1)
            ):
                secret = decoded_setup.get("totp_setup_secret")
        except Exception:
            return jsonify({"success": False, "message": "Invalid or expired setup_token"}), 400

    if not secret:
        return jsonify({"success": False, "message": "Valid setup_token from /2fa/setup is required"}), 400

    from app.services.two_factor_service import (
        encrypt_totp_secret,
        generate_backup_codes,
        verify_totp_code,
    )

    if not verify_totp_code(secret, code):
        return jsonify({"success": False, "message": "Invalid authenticator code"}), 400

    plain_codes, hashed_json = generate_backup_codes()
    user.totp_secret = encrypt_totp_secret(secret)
    user.is_2fa_enabled = True
    user.last_totp_timestep = None
    user.two_factor_backup_codes = hashed_json
    db.session.commit()

    resp = {
        "success": True,
        "message": "Two-factor authentication enabled.",
        "backup_codes": plain_codes,
    }
    if get_jwt().get("setup_2fa_only"):
        from app.services.user_service import ensure_user_profile

        ensure_user_profile(user.id)
        access_token, refresh_token = _issue_token_pair(user)
        resp["access_token"] = access_token
        resp["refresh_token"] = refresh_token
        resp["user"] = _user_payload(user)

    return jsonify(resp), 200


@api_bp.route("/auth/2fa/disable", methods=["POST"])
@jwt_required()
def api_disable_2fa():
    current_user_id = get_jwt_identity()
    user = db.session.get(User, int(current_user_id)) if str(current_user_id).isdigit() else None
    if not user or user.role == "deleted" or user.account_status != "ACTIVE":
        return jsonify({"success": False, "message": "User not found"}), 401

    if not user.is_2fa_enabled:
        return jsonify({"success": False, "message": "Two-factor authentication is not enabled."}), 400

    data = _get_json_dict()
    password = data.get("password") if data else None
    code = _require_str(data, "code") if data else None
    if not isinstance(password, str) or not user.check_password(password):
        return jsonify({"success": False, "message": "Valid password is required"}), 400

    from app.services.two_factor_service import verify_2fa_challenge

    if not code or not verify_2fa_challenge(user, code):
        return jsonify({"success": False, "message": "Valid current 2FA code is required"}), 400

    user.is_2fa_enabled = False
    user.totp_secret = None
    user.two_factor_backup_codes = None
    db.session.commit()
    return jsonify({"success": True, "message": "Two-factor authentication disabled."}), 200


@api_bp.route("/auth/court-login", methods=["POST"])
def court_login():
    """Court umpire & scorer quick login using 4 to 6 digit tournament PIN."""
    from app.services.utils.rate_limiter import check_rate_limit, get_client_ip, reset_rate_limit

    client_ip = get_client_ip()
    allowed, retry_after = check_rate_limit(
        f"api_court_login_{client_ip}", max_requests=10, window_seconds=60
    )
    if not allowed:
        return jsonify(
            {
                "success": False,
                "message": f"Too many PIN attempts. Please wait {retry_after} seconds before trying again.",
            }
        ), 429

    data = _get_json_dict()
    if data is None:
        return jsonify({"success": False, "message": "Request body must be a JSON object"}), 400
    raw_pin = data.get("pin", "")
    pin = str(raw_pin).strip() if isinstance(raw_pin, (str, int)) and not isinstance(raw_pin, bool) else ""
    slug = data.get("slug") if isinstance(data.get("slug"), str) else None
    tournament_id = data.get("tournament_id")

    if not pin or not pin.isdigit():
        return jsonify({"success": False, "message": "Valid numeric PIN required"}), 400

    if not slug and not tournament_id:
        return jsonify(
            {
                "success": False,
                "message": "Tournament slug or tournament_id is required to sign in with a Court PIN.",
            }
        ), 400

    tournament = None
    if slug:
        tournament = Tournament.query.filter_by(url_slug=slug).first()
    elif tournament_id:
        try:
            tournament = db.session.get(Tournament, int(tournament_id))
        except (TypeError, ValueError):
            tournament = None

    if not tournament:
        return jsonify({"success": False, "message": "Tournament not found"}), 404

    staff_candidates = TournamentStaff.query.filter_by(
        access_pin=pin, tournament_id=tournament.id
    ).all()
    if not staff_candidates:
        return jsonify({"success": False, "message": "Invalid access PIN"}), 401

    staff = staff_candidates[0]
    if staff.pin_expires_at and staff.pin_expires_at < now_utc():
        return jsonify({"success": False, "message": "Court access PIN has expired"}), 401

    reset_rate_limit(f"api_court_login_{client_ip}")

    identity = f"court_staff_{staff.id}"
    additional_claims = {
        "court_pin_staff_id": staff.id,
        "tournament_id": tournament.id,
        "court": staff.assigned_court or "All Courts",
        "role": staff.role,
    }

    access_token = create_access_token(identity=identity, additional_claims=additional_claims)

    return jsonify(
        {
            "success": True,
            "access_token": access_token,
            "court": staff.assigned_court or "All Courts",
            "role": staff.role,
            "tournament": {
                "id": tournament.id,
                "name": tournament.name,
                "slug": tournament.url_slug,
            },
        }
    ), 200


@api_bp.route("/users/me", methods=["GET"])
@jwt_required()
def get_current_user_profile():
    current_user_id = get_jwt_identity()
    user = (
        db.session.get(User, int(current_user_id))
        if current_user_id and str(current_user_id).isdigit()
        else None
    )
    if not user or user.role == "deleted" or user.account_status in ("DEACTIVATED", "SUSPENDED"):
        return jsonify({"success": False, "message": "User not found"}), 401

    # Ensure profile exists for authenticated user (self-healing if missing)
    from app.services.user_service import ensure_user_profile

    player = ensure_user_profile(user.id)

    player_data = None
    if player:
        total_m = player.matches_played or 0
        won_m = player.matches_won or 0
        lost_m = player.matches_lost or 0
        win_rate = round((won_m / total_m * 100), 1) if total_m > 0 else 0.0

        player_data = {
            "id": player.id,
            "name": player.name,
            "email": player.email,
            "registration_no": player.registration_no,
            "gender": player.gender,
            "age_category": player.age_category,
            "dob": player.dob.isoformat() if player.dob else None,
            "age": player.age,
            "contact_number": player.contact_number,
            "nationality": player.nationality,
            "height": player.height,
            "weight": player.weight,
            "blood_group": player.blood_group,
            "current_status": player.current_status,
            "profile_status": player.profile_status,
            "primary_sport": player.primary_sport,
            "skill_level": player.skill_level,
            "preferred_competition_category": player.preferred_competition_category,
            "emergency_contact_name": player.emergency_contact_name,
            "emergency_contact_phone": player.emergency_contact_phone,
            "academy": player.academy,
            "coach": player.coach,
            "avatar_url": player.avatar_url,
            "total_points": player.total_points or 0.0,
            "matches_played": total_m,
            "matches_won": won_m,
            "matches_lost": lost_m,
            "win_rate": win_rate,
        }

    return jsonify(
        {
            "success": True,
            "user": {
                "id": user.id,
                "username": user.username,
                "email": user.email,
                "role": user.role,
                "full_name": user.full_name,
                "phone_number": user.phone_number,
                "registration_intent": user.registration_intent,
                "completion_percentage": user.completion_percentage,
                "profile_completed": user.profile_completed,
                "is_email_verified": user.is_email_verified,
                "account_status": user.account_status,
                "created_at": user.created_at.isoformat() if user.created_at else None,
            },
            "player": player_data,
        }
    ), 200


@api_bp.route("/security/app-verify", methods=["GET", "POST"])
def app_verify_security():
    """
    On-boot mobile security verification endpoint.
    Performs comprehensive verification of backend security controls,
    session validity, profile data integrity, and database health.
    Returns 100% pass score only when all applicable checks succeed.
    """
    checks = {}
    passed_count = 0
    total_checks = 0

    # Check 1: Database Connectivity & Query Health
    total_checks += 1
    try:
        db.session.execute(db.text("SELECT 1")).scalar()
        checks["database_connectivity"] = {
            "status": "PASS",
            "description": "Database connection and query engine operational",
        }
        passed_count += 1
    except Exception as e:
        checks["database_connectivity"] = {
            "status": "FAIL",
            "description": f"Database check failed: {str(e)}",
        }

    # Check 2: Environment & Cryptographic Security
    total_checks += 1
    from flask import current_app

    has_secret = bool(current_app.config.get("SECRET_KEY"))
    has_jwt_secret = bool(current_app.config.get("JWT_SECRET_KEY"))
    httponly = current_app.config.get("SESSION_COOKIE_HTTPONLY", True)
    if has_secret and has_jwt_secret and httponly:
        checks["environment_security"] = {
            "status": "PASS",
            "description": "Cryptographic secrets and cookie protections active",
        }
        passed_count += 1
    else:
        checks["environment_security"] = {
            "status": "FAIL",
            "description": "Environment security flags misconfigured",
        }

    # Check 3: Rate Limiter Status
    total_checks += 1
    from app.services.utils.rate_limiter import get_client_ip, check_rate_limit

    client_ip = get_client_ip()
    allowed, retry_after = check_rate_limit(
        f"app_boot_{client_ip}", max_requests=60, window_seconds=60
    )
    if allowed:
        checks["rate_limiter"] = {
            "status": "PASS",
            "description": f"Client IP {client_ip} clean and within security thresholds",
        }
        passed_count += 1
    else:
        checks["rate_limiter"] = {
            "status": "FAIL",
            "description": f"Rate limit exceeded. Retry after {retry_after}s",
        }

    # Check 4 & 5: Authentication Session & Data Isolation (if Bearer token supplied)
    auth_header = request.headers.get("Authorization", "")
    user_payload = None
    player_payload = None

    if auth_header.startswith("Bearer "):
        total_checks += 2
        try:
            verify_jwt_in_request()
            decoded = get_jwt()
            if "court_pin_staff_id" in decoded:
                checks["auth_session"] = {
                    "status": "FAIL",
                    "description": "Court PIN tokens are not permitted for user session verification",
                }
                checks["data_isolation"] = {
                    "status": "FAIL",
                    "description": "Cannot verify user data isolation with a court PIN token",
                }
            else:
                user_id = decoded.get("sub")
                user = (
                    db.session.get(User, int(user_id))
                    if user_id and str(user_id).isdigit()
                    else None
                )
                if (
                    not user
                    or user.role == "deleted"
                    or user.account_status in ("DEACTIVATED", "SUSPENDED")
                ):
                    checks["auth_session"] = {
                        "status": "FAIL",
                        "description": "Account does not exist, is suspended, or has been deleted",
                    }
                    checks["data_isolation"] = {
                        "status": "FAIL",
                        "description": "Cannot verify data isolation for invalid user",
                    }
                else:
                    checks["auth_session"] = {
                        "status": "PASS",
                        "description": f"Authenticated session valid for user '{user.username}' (role: {user.role})",
                    }
                    passed_count += 1

                    # Data isolation & profile self-healing
                    from app.services.user_service import ensure_user_profile

                    player = ensure_user_profile(user.id)
                    if player and player.user_id == user.id:
                        checks["data_isolation"] = {
                            "status": "PASS",
                            "description": f"Profile isolation verified. Player record #{player.id} bound to UID #{user.id}",
                        }
                        passed_count += 1

                        total_m = player.matches_played or 0
                        won_m = player.matches_won or 0
                        lost_m = player.matches_lost or 0
                        win_rate = round((won_m / total_m * 100), 1) if total_m > 0 else 0.0

                        player_payload = {
                            "id": player.id,
                            "name": player.name,
                            "email": player.email,
                            "registration_no": player.registration_no,
                            "gender": player.gender,
                            "age_category": player.age_category,
                            "dob": player.dob.isoformat() if player.dob else None,
                            "age": player.age,
                            "contact_number": player.contact_number,
                            "nationality": player.nationality,
                            "height": player.height,
                            "weight": player.weight,
                            "blood_group": player.blood_group,
                            "current_status": player.current_status,
                            "academy": player.academy,
                            "coach": player.coach,
                            "avatar_url": player.avatar_url,
                            "total_points": player.total_points or 0.0,
                            "matches_played": total_m,
                            "matches_won": won_m,
                            "matches_lost": lost_m,
                            "win_rate": win_rate,
                        }
                    else:
                        checks["data_isolation"] = {
                            "status": "FAIL",
                            "description": "Player profile failed isolation binding",
                        }

                    user_payload = {
                        "id": user.id,
                        "username": user.username,
                        "email": user.email,
                        "role": user.role,
                        "created_at": user.created_at.isoformat() if user.created_at else None,
                    }

        except Exception as e:
            checks["auth_session"] = {
                "status": "FAIL",
                "description": f"Token verification error: {str(e)}",
            }
            checks["data_isolation"] = {
                "status": "FAIL",
                "description": "Data isolation check aborted due to token error",
            }

    score = int((passed_count / total_checks) * 100) if total_checks > 0 else 0
    all_passed = score == 100

    status_code = 200 if all_passed else 400
    if not all_passed and checks.get("auth_session", {}).get("status") == "FAIL":
        status_code = 401

    return jsonify(
        {
            "success": all_passed,
            "status": "passed" if all_passed else "failed",
            "score": score,
            "passed_checks": passed_count,
            "total_checks": total_checks,
            "checks": checks,
            "user": user_payload,
            "player": player_payload,
        }
    ), status_code


@api_bp.route("/organizer/activate", methods=["POST"])
@jwt_required()
def activate_organizer():
    """Self-service tournament organizer activation for mobile app."""
    current_user_id = get_jwt_identity()
    user = (
        db.session.get(User, int(current_user_id))
        if current_user_id and str(current_user_id).isdigit()
        else None
    )
    if not user or user.role == "deleted" or user.account_status in ("DEACTIVATED", "SUSPENDED"):
        return jsonify({"success": False, "message": "User not found"}), 401

    data = request.get_json() or {}
    org_name = (data.get("organization_name") or "").strip()
    contact_phone = (data.get("contact_phone") or "").strip()
    agreed_terms = data.get("agreed_terms")

    if not org_name or len(org_name) < 3:
        return jsonify(
            {
                "success": False,
                "message": "Organization, club, or host name must be at least 3 characters.",
            }
        ), 400

    if not agreed_terms:
        return jsonify(
            {
                "success": False,
                "message": "You must agree to the Tournament Organizer Fair Play & Security terms.",
            }
        ), 400

    if user.role not in ("organizer", "admin", "superadmin"):
        user.role = "organizer"
    user.admin_requested = False

    from app.domain.models import Player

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
    return jsonify(
        {
            "success": True,
            "message": f"Organizer status activated! Welcome to the Baseline Society Tournament Host Network, {org_name}.",
            "user": {
                "id": user.id,
                "username": user.username,
                "email": user.email,
                "role": user.role,
            },
        }
    ), 200


@api_bp.route("/users/delete_account", methods=["POST"])
@jwt_required()
def delete_account():
    """Mandatory account deletion for Google Play and Apple App Store compliance."""
    current_user_id = get_jwt_identity()
    user = (
        db.session.get(User, int(current_user_id))
        if current_user_id and str(current_user_id).isdigit()
        else None
    )
    if not user or user.role == "deleted" or user.account_status in ("DEACTIVATED", "SUSPENDED"):
        return jsonify({"success": False, "message": "User not found"}), 401

    data = _get_json_dict()
    if data is None:
        return jsonify({"success": False, "message": "Password confirmation is required"}), 400
    password = data.get("password") or data.get("current_password")
    if not isinstance(password, str) or not password or not user.check_password(password):
        return jsonify(
            {
                "success": False,
                "message": "Valid current password is required to delete your account.",
            }
        ), 403

    # Scrub push device registrations and notifications
    DeviceRegistration.query.filter_by(user_id=user.id).delete()
    InAppNotification.query.filter_by(user_id=user.id).delete()
    UserNotificationPreferences.query.filter_by(user_id=user.id).delete()

    from app.domain.models import (
        Academy,
        AcademyAnnouncement,
        AcademyApplication,
        AcademyMember,
        MatchScoreRevision,
        Participant,
        Player,
        Registration,
    )

    # Scrub PII on all Player profiles and linked Participant rows
    user_players = Player.query.filter_by(user_id=user.id).all()
    player_ids = [p.id for p in user_players]
    for player in user_players:
        player.name = f"DELETED PLAYER {player.id}"
        player.email = None
        player.contact_number = None
        player.dob = None
        player.emergency_contact_name = None
        player.emergency_contact_phone = None
        player.address = None
        player.blood_group = None
        player.bio = None
        player.avatar_url = None
        player.current_status = "Deleted"

    if player_ids:
        linked_parts = Participant.query.filter(
            db.or_(Participant.player_id.in_(player_ids), Participant.player2_id.in_(player_ids))
        ).all()
        for part in linked_parts:
            if part.player_id in player_ids:
                part.name = f"DELETED PLAYER {part.player_id}"
                part.email = None
                part.mobile = None
                part.dob = None
            if part.player2_id in player_ids:
                if part.player_id not in player_ids:
                    part.name = (
                        part.player.name if part.player else f"DELETED PLAYER {part.player2_id}"
                    )
                part.partner_name = None
                part.partner_mobile = None

        for r in Registration.query.filter(Registration.player2_id.in_(player_ids)).all():
            r.partner_name = None
            r.partner_mobile = None

    # Clear password reset and email verification tokens
    user.email_verification_token = None
    user.email_verified_at = None
    user.is_email_verified = False
    user.password_reset_token = None
    user.password_reset_expires_at = None
    from app.services.user_service import revoke_user_sessions

    revoke_user_sessions(user, commit=False)

    # Preserve historic/FK-linked records by anonymizing & soft-deleting when any exist
    has_linked_records = any(
        (
            Tournament.query.filter_by(user_id=user.id).count() > 0,
            Registration.query.filter_by(user_id=user.id).count() > 0,
            Academy.query.filter_by(owner_id=user.id).count() > 0,
            AcademyMember.query.filter_by(user_id=user.id).count() > 0,
            AcademyApplication.query.filter_by(applicant_id=user.id).count() > 0,
            AcademyAnnouncement.query.filter_by(author_id=user.id).count() > 0,
            MatchScoreRevision.query.filter_by(edited_by_id=user.id).count() > 0,
        )
    )
    if has_linked_records:
        # Anonymize PII to prevent breaking historic tournament/registration/academy integrity
        user.username = f"deleted_user_{user.id}"
        user.email = f"deleted_{user.id}@baseline.local"
        user.set_password(secrets.token_urlsafe(32))
        user.role = "deleted"
        user.account_status = "DEACTIVATED"
        user.full_name = None
        user.phone_number = None
    else:
        db.session.delete(user)

    db.session.commit()
    return jsonify(
        {"success": True, "message": "Account successfully deleted and PII scrubbed"}
    ), 200


# ----------------------------------------------------------------------
# DEVICE TOKEN REGISTRATION & NOTIFICATION ENDPOINTS
# ----------------------------------------------------------------------


@api_bp.route("/devices/register", methods=["POST"])
@jwt_required()
def register_device():
    current_user_id = get_jwt_identity()
    data = request.get_json() or {}
    device_token = data.get("device_token")
    platform = data.get("platform", "android").lower()

    if not device_token:
        return jsonify({"success": False, "message": "device_token is required"}), 400

    existing = DeviceRegistration.query.filter_by(device_token=device_token).first()
    if existing:
        existing.user_id = int(current_user_id)
        existing.platform = platform
        existing.device_name = data.get("device_name", existing.device_name)
        existing.os_version = data.get("os_version", existing.os_version)
        existing.app_version = data.get("app_version", existing.app_version)
        existing.is_active = True
        existing.updated_at = now_utc()
    else:
        reg = DeviceRegistration(
            user_id=int(current_user_id),
            device_token=device_token,
            platform=platform,
            device_name=data.get("device_name"),
            os_version=data.get("os_version"),
            app_version=data.get("app_version"),
            is_active=True,
        )
        db.session.add(reg)

    db.session.commit()
    return jsonify({"success": True, "message": "Device registered successfully"}), 200


@api_bp.route("/notifications", methods=["GET"])
@jwt_required()
def get_user_notifications():
    current_user_id = get_jwt_identity()
    notifications = (
        InAppNotification.query.filter_by(user_id=int(current_user_id))
        .order_by(InAppNotification.created_at.desc())
        .limit(50)
        .all()
    )

    unread_count = InAppNotification.query.filter_by(
        user_id=int(current_user_id), is_read=False
    ).count()

    return jsonify(
        {
            "success": True,
            "unread_count": unread_count,
            "notifications": notifications_schema.dump(notifications),
        }
    ), 200


@api_bp.route("/notifications/<int:notification_id>/read", methods=["POST"])
@jwt_required()
def mark_notification_read(notification_id):
    current_user_id = get_jwt_identity()
    notif = InAppNotification.query.filter_by(
        id=notification_id, user_id=int(current_user_id)
    ).first_or_404()

    notif.is_read = True
    notif.read_at = now_utc()
    db.session.commit()

    return jsonify({"success": True, "message": "Notification marked as read"}), 200


@api_bp.route("/users/notification-preferences", methods=["GET"])
@jwt_required()
def get_notification_preferences():
    current_user_id = get_jwt_identity()
    prefs = UserNotificationPreferences.query.filter_by(user_id=int(current_user_id)).first()
    if not prefs:
        prefs = UserNotificationPreferences(user_id=int(current_user_id))
        db.session.add(prefs)
        db.session.commit()

    return jsonify(
        {"success": True, "preferences": notification_preferences_schema.dump(prefs)}
    ), 200


@api_bp.route("/users/notification-preferences", methods=["PUT"])
@jwt_required()
def update_notification_preferences():
    current_user_id = get_jwt_identity()
    prefs = UserNotificationPreferences.query.filter_by(user_id=int(current_user_id)).first()
    if not prefs:
        prefs = UserNotificationPreferences(user_id=int(current_user_id))
        db.session.add(prefs)

    data = request.get_json() or {}
    for field in [
        "notify_match_called",
        "notify_draw_published",
        "notify_registration_updates",
        "notify_match_results",
        "notify_academy_announcements",
    ]:
        if field in data:
            setattr(prefs, field, bool(data[field]))

    prefs.updated_at = now_utc()
    db.session.commit()

    return jsonify(
        {"success": True, "preferences": notification_preferences_schema.dump(prefs)}
    ), 200


@api_bp.route("/admin/users", methods=["POST"])
@jwt_required()
def admin_create_user_api():
    """Administrator user creation endpoint with workspace initialization and verification."""
    current_user_id = get_jwt_identity()
    admin_user = (
        db.session.get(User, int(current_user_id))
        if current_user_id and str(current_user_id).isdigit()
        else None
    )
    if not admin_user or admin_user.role != "superadmin":
        return jsonify(
            {"success": False, "message": "Forbidden: Superadmin privileges required"}
        ), 403

    data = request.get_json() or {}
    username = data.get("username")
    email = data.get("email")
    password = data.get("password")
    role = data.get("role", "user")
    full_name = data.get("full_name")
    simulate_fail = bool(data.get("simulate_verification_failure", False))

    from app.services.user_service import admin_create_user

    result = admin_create_user(
        username=username,
        email=email,
        password=password,
        role=role,
        full_name=full_name,
        simulate_verification_failure=simulate_fail,
    )

    return jsonify(result.to_dict()), result.status_code
