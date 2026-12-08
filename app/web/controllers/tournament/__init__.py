"""Tournament web controller package."""

from flask import Blueprint

tournament_bp = Blueprint("tournament", __name__)

from app.web.controllers.tournament import imports, registration, scheduling, views  # noqa: E402, F401
