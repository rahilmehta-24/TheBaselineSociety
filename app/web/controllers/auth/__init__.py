"""Authentication, profile, and platform admin web controller package."""

from flask import Blueprint

from app.core.security import (  # noqa: F401
    bootstrap_superadmin,
    check_academy_access,
    check_fixture_lineup_access,
    check_player_ownership,
    check_tournament_access,
    check_tournament_ownership,
    get_current_user,
    login_required,
    role_required,
)

auth_bp = Blueprint("auth", __name__)
from app.web.controllers.auth import admin, routes  # noqa: E402, F401
