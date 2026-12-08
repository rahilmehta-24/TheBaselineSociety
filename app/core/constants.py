"""Canonical core constants re-exporting domain constants and format definitions."""

from app.domain.constants import *  # noqa: F401, F403
from app.services.format_engine import get_all_formats

# Format definitions for Lawn Tennis
TOURNAMENT_FORMATS = get_all_formats()
