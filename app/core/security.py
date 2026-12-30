"""Centralized authentication, RBAC, and BOLA/IDOR authorization guards."""

from app.services.utils.time_utils import now_utc
import logging
import os
from datetime import timedelta
from functools import wraps
import uuid
from flask import abort, flash, g, redirect, request, session, url_for

from app.domain.models import AcademyMember, TournamentStaff, User, UserSession, db
from app.services.rbac_service import is_team_captain


def create_user_session(user: User, expires_seconds: int = 86400 * 7) -> str:
    """Create a per-session DB record for individual session revocation on logout."""
    sid = uuid.uuid4().hex
    db.session.add(
        UserSession(
            user_id=user.id,
            session_id=sid,
            is_revoked=False,
            expires_at=now_utc() + timedelta(seconds=expires_seconds),
        )
    )
    db.session.commit()
    return sid


def revoke_single_session(session_id: str | None) -> None:
    """Revoke a single web or API session without affecting other devices."""
    if not session_id:
        return
    row = UserSession.query.filter_by(session_id=session_id, is_revoked=False).first()
    if row:
        row.is_revoked = True
        db.session.commit()


def get_current_user():
    """Return the currently logged-in User from session, cached per request on flask.g."""
    if "user_id" in session:
        user_id = session["user_id"]
        if (
            not hasattr(g, "current_user")
            or g.current_user is None
            or getattr(g.current_user, "id", None) != user_id
        ):
            g.current_user = db.session.get(User, user_id)
        user = g.current_user
        if not user or user.role == "deleted" or user.account_status != "ACTIVE":
            session.clear()
            g.current_user = None
            return None
        sess_tv = session.get("token_version")
        user_tv = user.token_version or 1
        if (sess_tv is not None and sess_tv != user_tv) or (user_tv > 1 and sess_tv != user_tv):
            session.clear()
            g.current_user = None
            return None
        sid = session.get("sid")
        if sid:
            sess_row = UserSession.query.filter_by(session_id=sid, user_id=user.id).first()
            if not sess_row or sess_row.is_revoked or sess_row.expires_at < now_utc():
                session.clear()
                g.current_user = None
                return None
        return user
    return None


def login_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if not get_current_user():
            flash("Please log in first to access this page.", "warning")
            return redirect(url_for("auth.login"))
        if session.get("setup_2fa_required") and request.endpoint not in (
            "auth.setup_2fa",
            "auth.logout",
        ):
            flash("Please complete Two-Factor Authentication setup to continue.", "warning")
            return redirect(url_for("auth.setup_2fa"))
        return f(*args, **kwargs)

    return decorated_function


def role_required(*roles):
    def decorator(f):
        @wraps(f)
        def decorated_function(*args, **kwargs):
            user = get_current_user()
            if not user or user.role not in roles:
                abort(403)
            return f(*args, **kwargs)

        return decorated_function

    return decorator


def is_tournament_manager(tournament, user=None) -> bool:
    """Return True if user is superadmin, tournament owner, or TournamentStaff(manager)."""
    if not tournament:
        return False
    u = user or get_current_user()
    if not u:
        return False
    if u.role == "superadmin" or tournament.user_id == u.id:
        return True
    staff = TournamentStaff.query.filter_by(
        tournament_id=tournament.id, user_id=u.id
    ).first()
    return bool(staff and staff.role in ("manager", "tournament_admin", "director"))


def check_tournament_ownership(tournament):
    user = get_current_user()
    if not user:
        abort(401)
    if not is_tournament_manager(tournament, user):
        abort(403)


def check_tournament_access(tournament, min_role="scorer"):
    """
    Verify if the current user or active Court PIN session has permission to access/score
    matches in the tournament.
    Role hierarchy:
      - 'manager': Superadmin, Tournament Owner, or TournamentStaff(manager)
      - 'official': Superadmin, Tournament Owner, TournamentStaff(manager/official), or valid court PIN
      - 'scorer': Superadmin, Tournament Owner, TournamentStaff(manager/official/scorer), or valid court PIN
    """
    user = get_current_user()

    if user and user.role == "superadmin":
        return True
    if user and tournament.user_id == user.id:
        return True

    role_weights = {"manager": 3, "official": 2, "scorer": 1}
    role_aliases = {"tournament_admin": "manager", "desk": "official", "umpire": "scorer"}
    canonical_min = role_aliases.get(min_role, min_role)
    if canonical_min not in role_weights:
        raise ValueError(f"Invalid min_role specified: {min_role}")
    min_weight = role_weights[canonical_min]

    if user:
        staff = TournamentStaff.query.filter_by(
            tournament_id=tournament.id, user_id=user.id
        ).first()
        if staff:
            canonical_staff = role_aliases.get(staff.role, staff.role)
            if role_weights.get(canonical_staff, 0) >= min_weight:
                return True

    pin_session_key = f"court_pin_staff_{tournament.id}"
    if pin_session_key in session:
        pin_data = session[pin_session_key]
        staff = db.session.get(TournamentStaff, pin_data.get("staff_id"))
        if staff and staff.tournament_id == tournament.id:
            if not staff.pin_expires_at or staff.pin_expires_at > now_utc():
                canonical_staff = role_aliases.get(staff.role, staff.role)
                if role_weights.get(canonical_staff, 0) >= min_weight:
                    return True
            else:
                session.pop(pin_session_key, None)

    if not user and pin_session_key not in session:
        abort(401)
    abort(403)


def check_court_pin_match_scope(match, staff) -> bool:
    """Return True if a Court PIN staff assignment is permitted to score this match."""
    if not staff:
        return False
    assigned = (getattr(staff, "assigned_court", None) or "").strip()
    if not assigned or assigned.lower() == "all":
        return True
    match_court = (getattr(match, "court_name", None) or "").strip()
    return bool(match_court and match_court.lower() == assigned.lower())


def get_court_pin_session(tournament):
    """Return active Court PIN session dict for the tournament if valid and not expired, else None."""
    if not tournament:
        return None
    pin_session_key = f"court_pin_staff_{tournament.id}"
    if pin_session_key not in session:
        return None
    pin_data = session[pin_session_key]
    staff = db.session.get(TournamentStaff, pin_data.get("staff_id"))
    if staff and staff.tournament_id == tournament.id:
        if not staff.pin_expires_at or staff.pin_expires_at > now_utc():
            return pin_data
    session.pop(pin_session_key, None)
    return None


def has_tournament_access(tournament, min_role="scorer") -> bool:
    """Non-aborting boolean check mirroring check_tournament_access for templates & UI."""
    if not tournament:
        return False
    user = get_current_user()
    if user and (user.role == "superadmin" or tournament.user_id == user.id):
        return True

    role_weights = {"manager": 3, "official": 2, "scorer": 1}
    role_aliases = {"tournament_admin": "manager", "desk": "official", "umpire": "scorer"}
    canonical_min = role_aliases.get(min_role, min_role)
    if canonical_min not in role_weights:
        return False
    min_weight = role_weights[canonical_min]

    if user:
        staff = TournamentStaff.query.filter_by(
            tournament_id=tournament.id, user_id=user.id
        ).first()
        if staff:
            canonical_staff = role_aliases.get(staff.role, staff.role)
            if role_weights.get(canonical_staff, 0) >= min_weight:
                return True

    pin_data = get_court_pin_session(tournament)
    if pin_data:
        canonical_staff = role_aliases.get(pin_data.get("role"), pin_data.get("role"))
        if role_weights.get(canonical_staff, 0) >= min_weight:
            return True

    return False


def check_academy_access(academy, require_admin=False):
    """Enforce multi-tenant authorization isolation for Academy resources."""
    user = get_current_user()
    if not user:
        abort(401)
    if user.role == "superadmin" or academy.owner_id == user.id:
        return True

    membership = AcademyMember.query.filter_by(
        academy_id=academy.id, user_id=user.id, membership_status="ACTIVE"
    ).first()
    if not membership:
        abort(403)
    if require_admin and membership.role not in ("owner", "manager"):
        abort(403)
    return True


def check_fixture_lineup_access(fixture, user):
    """
    Verify if user is authorized to submit or alter a fixture lineup.
    - Superadmin, Tournament Owner, or Manager/Official: always permitted.
    - Team Captain: permitted for their own team only, subject to 15-min lock window.
    """
    if not user:
        abort(401)
    if user.role == "superadmin" or fixture.tournament.user_id == user.id:
        return True

    staff = TournamentStaff.query.filter_by(
        tournament_id=fixture.tournament_id, user_id=user.id
    ).first()
    if staff and staff.role in ("manager", "official"):
        return True

    is_cap1 = is_team_captain(fixture.participant1, user)
    is_cap2 = is_team_captain(fixture.participant2, user)

    if not (is_cap1 or is_cap2):
        abort(403)

    if fixture.scheduled_time:
        cutoff_time = fixture.scheduled_time - timedelta(minutes=15)
        if now_utc() > cutoff_time:
            raise PermissionError(
                "Lineup nominations are locked within 15 minutes of match scheduled start time."
            )

    return True


def check_player_ownership(player):
    user = get_current_user()
    if not user:
        abort(401)
    if user.role != "superadmin" and player.user_id != user.id:
        abort(403)


def bootstrap_superadmin():
    """Create default superadmin user from environment variables if no users exist, or sync email."""
    superadmin_email = os.environ.get("SUPERADMIN_EMAIL") or "rahilmehta.ict19@gmail.com"
    app_env = (os.environ.get("APP_ENV") or os.environ.get("FLASK_ENV") or "").strip().lower()
    if User.query.count() == 0:
        username = os.environ.get("SUPERADMIN_USERNAME") or "superadmin"
        password = os.environ.get("SUPERADMIN_PASSWORD")
        if not password:
            from flask import current_app

            is_deployed = app_env in ("production", "staging", "uat")
            is_testing = (not is_deployed) and (
                bool(current_app and current_app.config.get("TESTING"))
                or app_env in ("testing", "test")
            )
            if not is_testing:
                raise RuntimeError(
                    "Refusing to bootstrap superadmin without SUPERADMIN_PASSWORD."
                )
            password = "adminpassword"

        superadmin = User(
            username=username,
            email=superadmin_email,
            role="superadmin",
            is_email_verified=True,
            email_verified_at=now_utc(),
        )
        superadmin.set_password(password)
        db.session.add(superadmin)
        db.session.commit()
        logging.info(f"[Bootstrap] Created superadmin user '{username}' with role 'superadmin'")
    else:
        admin = User.query.filter_by(role="superadmin").first()
        if admin and (
            not admin.email
            or "tourneypro.com" in admin.email
            or admin.email == "superadmin@baselinesociety.com"
        ):
            admin.email = superadmin_email
            db.session.commit()
