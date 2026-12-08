"""Group Stage + Knockout tournament format implementation."""

from app.services.format_engine.base import TournamentFormat
from app.services.format_engine.group_stage.groups import GroupStageStructureMixin
from app.services.format_engine.group_stage.knockout_bridge import GroupStageKnockoutMixin
from app.services.format_engine.group_stage.standings import GroupStageStandingsMixin
from app.services.format_engine.group_stage.team_ties import GroupStageTeamTieMixin


class GroupStageFormat(
    GroupStageStructureMixin,
    GroupStageTeamTieMixin,
    GroupStageStandingsMixin,
    GroupStageKnockoutMixin,
    TournamentFormat,
):
    name = "Group Stage + Knockout"
    description = (
        "Round-robin group matches followed by a single elimination knockout bracket "
        "for top qualifiers."
    )
    icon = "🎪"
    min_participants = 4
    is_locked = False

    ROUND_NAMES = {
        2: "Finals",
        4: "Semi-Finals",
        8: "Quarter-Finals",
        16: "Round of 16",
        32: "Round of 32",
    }
