"""HTTP security headers, CORS policy, session lifetime, and cache-control middleware."""

import os
from flask import flash, redirect, request, session, url_for


def register_middleware(app) -> None:
    """Attach request/response lifecycle hooks to the Flask application."""

    @app.before_request
    def ensure_session_permanent():
        session.permanent = True

    @app.before_request
    def enforce_privileged_2fa_setup():
        if (
            session.get("user_id")
            and session.get("setup_2fa_required")
            and not request.path.startswith("/static/")
            and not request.path.startswith("/api/")
            and request.endpoint not in ("auth.setup_2fa", "auth.logout")
        ):
            flash("Please complete Two-Factor Authentication setup to continue.", "warning")
            return redirect(url_for("auth.setup_2fa"))

    @app.after_request
    def add_security_and_cache_headers(response):
        # HTTP Security Headers (OWASP ASVS SEC-081, SEC-084, SEC-086, SEC-087)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "SAMEORIGIN"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        response.headers["Permissions-Policy"] = "geolocation=(), camera=(), microphone=()"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; "
            "script-src 'self' 'unsafe-inline' https://unpkg.com; "
            "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
            "font-src 'self' https://fonts.gstatic.com data:; "
            "img-src 'self' data: https: blob:; "
            "connect-src 'self' https: ws: wss:; "
            "frame-ancestors 'self';"
        )

        # Strip server signature headers (SEC-060, SEC-094)
        response.headers.pop("X-Powered-By", None)
        response.headers.pop("Server", None)

        # Enforce HSTS on production / Vercel HTTPS deployments (SEC-081)
        if request.is_secure or request.headers.get("X-Forwarded-Proto") == "https":
            response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"

        # CORS restrictions for API routes (SEC-084)
        if request.path.startswith("/api/"):
            _apply_api_cors_headers(response)

        # Cache static files for 1 hour; prevent caching dynamic HTML with CSRF tokens
        if request.path.startswith("/static/"):
            response.headers["Cache-Control"] = "public, max-age=3600"
        elif not request.path.startswith("/api/"):
            if "Cache-Control" not in response.headers:
                response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate, max-age=0"
                response.headers["Pragma"] = "no-cache"
                response.headers["Expires"] = "0"

        return response


def _apply_api_cors_headers(response) -> None:
    origin = request.headers.get("Origin")
    if not origin:
        return

    raw_origins = os.environ.get(
        "TRUSTED_ORIGINS",
        "http://localhost:3000,http://localhost:5001,http://127.0.0.1:3000,http://127.0.0.1:5001,http://localhost:8081,http://localhost:19006",
    )
    trusted_origins = [o.strip() for o in raw_origins.split(",") if o.strip()]

    is_prod = (
        (os.environ.get("APP_ENV") or os.environ.get("FLASK_ENV") or "").strip().lower()
        == "production"
        or bool(os.environ.get("VERCEL"))
    )
    is_trusted = origin in trusted_origins or (
        not is_prod
        and (
            origin.startswith("http://localhost:")
            or origin.startswith("http://127.0.0.1:")
            or origin.startswith("exp://")
        )
    )
    if is_trusted:
        response.headers["Access-Control-Allow-Origin"] = origin
        response.headers["Access-Control-Allow-Credentials"] = "true"
        response.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, PATCH, DELETE, OPTIONS"
        response.headers["Access-Control-Allow-Headers"] = (
            "Content-Type, Authorization, X-Requested-With"
        )
