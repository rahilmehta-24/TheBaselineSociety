from app.services.format_engine.single_elimination.logic import SingleEliminationFormat
from app.services.format_engine.doubles_elimination.logic import DoublesEliminationFormat
from app.services.format_engine.double_elimination.logic import DoubleEliminationFormat
from app.services.format_engine.round_robin.logic import RoundRobinFormat
from app.services.format_engine.doubles_round_robin.logic import DoublesRoundRobinFormat
from app.services.format_engine.group_stage.logic import GroupStageFormat
from app.services.format_engine.team_doubles_championship.logic import TeamDoublesChampionshipFormat

FormatRegistry = {
    "single_elimination": SingleEliminationFormat,
    "doubles_elimination": DoublesEliminationFormat,
    "double_elimination": DoubleEliminationFormat,
    "round_robin": RoundRobinFormat,
    "doubles_round_robin": DoublesRoundRobinFormat,
    "group_stage": GroupStageFormat,
    "team_doubles_championship": TeamDoublesChampionshipFormat,
}


def get_format(format_key):
    return FormatRegistry.get(format_key)


def get_all_formats():
    return {
        key: {
            "name": cls.name,
            "description": cls.description,
            "icon": cls.icon,
            "min_participants": cls.min_participants,
            "is_locked": getattr(cls, "is_locked", False),
            "status": getattr(cls, "status", "available"),
            "badge": getattr(cls, "badge", None),
        }
        for key, cls in FormatRegistry.items()
    }


TOURNAMENT_FORMATS = get_all_formats()
