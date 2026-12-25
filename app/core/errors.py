"""Centralized Flask error handlers."""

import logging
import traceback
from flask import flash, redirect, render_template, request, url_for
from flask_wtf.csrf import CSRFError
from werkzeug.exceptions import HTTPException


def register_error_handlers(app, db_instance) -> None:
    """Register CSRF and unhandled exception handlers."""

    @app.errorhandler(CSRFError)
    def handle_csrf_error(e):
        db_instance.session.rollback()
        logging.warning(f"CSRF validation failed: {getattr(e, 'description', str(e))}")
        if request.path.startswith("/api/"):
            return {
                "success": False,
                "message": "Security token has expired or is invalid. Please refresh the page.",
            }, 400
        flash("Your session security token has expired. Please try submitting again.", "warning")
        referrer = request.referrer
        if referrer and (
            referrer.startswith(request.host_url)
            or (referrer.startswith("/") and not referrer.startswith("//"))
        ):
            return redirect(referrer)
        return redirect(url_for("main.index"))

    @app.errorhandler(Exception)
    def handle_exception(e):
        db_instance.session.rollback()
        logging.error(f"Unhandled Exception: {str(e)}")
        logging.error(traceback.format_exc())

        if isinstance(e, HTTPException):
            return e
        if request.path.startswith("/api/"):
            return {"success": False, "message": "An internal server error occurred."}, 500
        try:
            return render_template("errors/500.html"), 500
        except Exception:
            return (
                "<h2>Something went wrong</h2><p>An unexpected server error occurred.</p>"
                "<a href='/'>Return to Home</a>",
                500,
            )
