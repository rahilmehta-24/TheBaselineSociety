"""Tournament scheduling, progression, feasibility, and Order of Play engine."""

from app.services.scheduling.common import (
    ACTIVE_LOCKED_STATUSES,
    DONE_STATUSES,
    CourtSchedule,
    _get_rubber_player_keys,  # noqa: F401
    _get_tournament_now,  # noqa: F401
    _is_bye_match,  # noqa: F401
    _is_placeholder_name,  # noqa: F401
    _match_scope,  # noqa: F401
    get_court_names_list,
    get_court_windows,
    get_earliest_day_index,
    get_participant_player_keys,
    get_target_session,
    get_tournament_daily_schedule,
    parse_time_str,
)
from app.services.scheduling.engine import (
    apply_weather_delay,
    auto_schedule_category,
    auto_schedule_tournament,
    publish_next_day_order_of_play,
    reassign_match_court,
    shift_unplayable_to_next_day,
)
from app.services.scheduling.feasibility import (
    simulate_duration_sweep,
    validate_schedule_feasibility,
)
from app.services.scheduling.order_of_play import (
    _ko_match_prefix,  # noqa: F401
    _ko_round_title,  # noqa: F401
    extract_participant_players,
    get_category_order_of_play,
    get_order_of_play,
)
from app.services.scheduling.progression import (
    _get_category_day_window,  # noqa: F401
    _get_category_days,  # noqa: F401
    _get_category_profile,  # noqa: F401
    are_match_players_decided,
    check_match_progression_allowed,
    detect_progression_violations,
    enforce_order_of_play_day_progression,
)

__all__ = [
    "ACTIVE_LOCKED_STATUSES",
    "DONE_STATUSES",
    "CourtSchedule",
    "parse_time_str",
    "get_court_names_list",
    "get_court_windows",
    "get_tournament_daily_schedule",
    "get_participant_player_keys",
    "get_earliest_day_index",
    "get_target_session",
    "detect_progression_violations",
    "enforce_order_of_play_day_progression",
    "are_match_players_decided",
    "check_match_progression_allowed",
    "auto_schedule_tournament",
    "auto_schedule_category",
    "apply_weather_delay",
    "reassign_match_court",
    "publish_next_day_order_of_play",
    "shift_unplayable_to_next_day",
    "validate_schedule_feasibility",
    "simulate_duration_sweep",
    "extract_participant_players",
    "get_order_of_play",
    "get_category_order_of_play",
]
