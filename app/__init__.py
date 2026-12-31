"""Flask Application Factory for The Baseline Society."""

import logging
import os

from flask import Flask, request

from config import Config, validate_production_config
from app.core.db_sync import sync_missing_columns
from app.core.errors import register_error_handlers
from app.core.extensions import compress, csrf, jwt, migrate
from app.core.middleware import register_middleware
from app.domain.models import db
from app.domain.schemas import ma
from app.web.filters import register_template_filters


def create_app(config_class=Config):
    app = Flask(__name__, template_folder="web/templates", static_folder="web/static")
    app.config.from_object(config_class)
    validate_production_config(app)
    if app.config.get("TESTING"):
        from app.services.utils import rate_limiter

        with rate_limiter._lock:
            rate_limiter._attempts.clear()

    # Initialize extensions
    db.init_app(app)
    migrate.init_app(app, db, render_as_batch=True)
    compress.init_app(app)
    csrf.init_app(app)
    jwt.init_app(app)
    ma.init_app(app)

    @jwt.token_in_blocklist_loader
    def is_token_revoked(_header, payload):
        if payload.get("pending_2fa") or "totp_setup_secret" in payload:
            return True
        if payload.get("setup_2fa_only"):
            if request.endpoint not in ("api.api_setup_2fa", "api.api_enable_2fa"):
                return True
        if "court_pin_staff_id" in payload:
            return request.endpoint not in (
                "api.report_match",
                "api.get_order_of_play_api",
                "api.get_matches",
                "api.live_scores",
            )

        from app.domain.models import User, UserSession
        from app.services.utils.time_utils import now_utc

        identity = str(payload["sub"])
        if not identity.isdigit():
            return True
        user = db.session.get(User, int(identity))
        if (
            user is None
            or user.role == "deleted"
            or user.account_status in ("DEACTIVATED", "SUSPENDED")
        ):
            return True
        user_tv = user.token_version or 1
        tok_tv = payload.get("tv")
        if (tok_tv is not None and tok_tv != user_tv) or (user_tv > 1 and tok_tv != user_tv):
            return True
        sid = payload.get("sid")
        if sid:
            sess_row = UserSession.query.filter_by(session_id=sid, user_id=user.id).first()
            if not sess_row or sess_row.is_revoked or sess_row.expires_at < now_utc():
                return True
        return False

    # Ensure instance and upload folders exist
    _ensure_runtime_directories(app)

    # Database schema bootstrap (skipped on Vercel cold starts)
    with app.app_context():
        if not os.environ.get("VERCEL"):
            try:
                db.create_all()
                sync_missing_columns(db)
                from app.core.security import bootstrap_superadmin

                bootstrap_superadmin()
            except Exception as e:
                logging.error(f"Error during db.create_all / column check: {e}")

    # Register blueprints, filters, middleware, context processors, and error handlers
    _register_blueprints(app)
    register_template_filters(app)
    register_middleware(app)
    register_error_handlers(app, db)

    @app.context_processor
    def inject_user():
        from app.core.security import (
            get_court_pin_session,
            get_current_user,
            has_tournament_access,
            is_tournament_manager,
        )

        from app.services.rbac_service import can_user_export_pdfs
        from app.services.utils.time_utils import now_ist

        return dict(
            current_user=get_current_user(),
            has_tournament_access=has_tournament_access,
            is_tournament_manager=is_tournament_manager,
            get_court_pin_session=get_court_pin_session,
            can_user_export_pdfs=can_user_export_pdfs,
            current_year=now_ist().year,
        )

    return app


def _ensure_runtime_directories(app) -> None:
    for path in (
        os.path.join(app.root_path, "..", "instance"),
        app.config.get("UPLOAD_FOLDER") or os.path.join(app.root_path, "web", "static", "uploads"),
    ):
        try:
            os.makedirs(path, exist_ok=True)
        except OSError:
            pass


def _register_blueprints(app) -> None:
    from app.api import api_bp
    from app.web.controllers.academy import academy_bp
    from app.web.controllers.auth import auth_bp
    from app.web.controllers.category import category_bp
    from app.web.controllers.export import export_bp
    from app.web.controllers.leaderboard import leaderboard_bp
    from app.web.controllers.main import main_bp
    from app.web.controllers.player import player_bp
    from app.web.controllers.tournament import tournament_bp

    for bp in (
        main_bp,
        tournament_bp,
        category_bp,
        export_bp,
        academy_bp,
        auth_bp,
        leaderboard_bp,
        player_bp,
    ):
        app.register_blueprint(bp)

    csrf.exempt(api_bp)
    app.register_blueprint(api_bp, url_prefix="/api/v1")
