"""Category web controller package."""

from flask import Blueprint

category_bp = Blueprint("category", __name__)

from app.web.controllers.category import draft, groups, scoring, views  # noqa: E402, F401
from app.web.controllers.category.helpers import (  # noqa: E402, F401
    check_category_auto_completion,
    start_single_category,
    sync_knockout_advancement,
)
