from flask import Blueprint, render_template, current_app
from sqlalchemy.orm import joinedload
from app.domain.constants import AGE_CATEGORIES
from app.domain.models import Tournament, Match
from app.services.format_engine import TOURNAMENT_FORMATS
from app.services.leaderboard import get_qualified_leaderboard_query
from app.web.controllers.auth import get_current_user

main_bp = Blueprint("main", __name__)


def _get_visible_tournaments_query():
    current_user = get_current_user()
    query = Tournament.query

    if current_user:
        if current_user.role == "superadmin":
            pass
        else:
            user_academy_ids = [
                m.academy_id
                for m in current_user.academy_memberships
                if getattr(m, "membership_status", "ACTIVE") == "ACTIVE"
            ]
            if user_academy_ids:
                query = query.filter(
                    Tournament.is_internal.is_(False)
                    | Tournament.is_internal.is_(None)
                    | Tournament.academy_id.in_(user_academy_ids)
                    | (Tournament.user_id == current_user.id)
                )
            else:
                query = query.filter(
                    Tournament.is_internal.is_(False)
                    | Tournament.is_internal.is_(None)
                    | (Tournament.user_id == current_user.id)
                )
    else:
        query = query.filter(Tournament.is_internal.is_(False) | Tournament.is_internal.is_(None))

    return query


def get_visible_tournaments(limit=None):
    query = _get_visible_tournaments_query().order_by(Tournament.created_at.desc())
    if limit:
        return query.limit(limit).all()
    return query.all()


@main_bp.route("/")
def index():
    """Homepage with tournament registry, live/recent matches, leaderboard snapshot, and formats."""
    visible_query = _get_visible_tournaments_query()
    tournaments = visible_query.order_by(Tournament.created_at.desc()).limit(10).all()
    active_court_tournament_ids = [
        t_id
        for (t_id,) in visible_query.filter(Tournament.status != "completed")
        .with_entities(Tournament.id)
        .all()
    ]

    live_matches = []
    upcoming_matches = []
    recent_matches = []

    if active_court_tournament_ids:
        base_match_query = Match.query.options(
            joinedload(Match.tournament),
            joinedload(Match.category),
            joinedload(Match.participant1),
            joinedload(Match.participant2),
        ).filter(
            Match.tournament_id.in_(active_court_tournament_ids),
            Match.is_bye.is_(False),
            Match.parent_match_id.is_(None),
            Match.participant1_id.isnot(None),
            Match.participant2_id.isnot(None),
            Match.no_draw_reason.is_(None),
        )
        live_matches = (
            base_match_query.filter(Match.status == "in_progress")
            .order_by(Match.actual_start_time.desc().nullslast(), Match.id.desc())
            .limit(6)
            .all()
        )
        if not live_matches:
            upcoming_matches = (
                base_match_query.filter(Match.status == "pending")
                .order_by(Match.scheduled_time.asc().nullslast(), Match.round.asc(), Match.id.asc())
                .limit(6)
                .all()
            )
        recent_matches = (
            base_match_query.filter(Match.status == "completed")
            .order_by(Match.completed_at.desc().nullslast(), Match.id.desc())
            .limit(6)
            .all()
        )

    has_started_tournament = (
        visible_query.filter(Tournament.status.in_(["in_progress", "completed"])).first()
        is not None
    )

    leaderboard_tabs = []
    if has_started_tournament:
        all_top = get_qualified_leaderboard_query().limit(5).all()
        if all_top:
            leaderboard_tabs.append({"key": "all", "label": "All", "players": all_top})
            for age_cat in AGE_CATEGORIES:
                cat_players = (
                    get_qualified_leaderboard_query(category_filter=age_cat).limit(5).all()
                )
                if cat_players:
                    cat_key = age_cat.lower().replace(" ", "-").replace("+", "plus")
                    leaderboard_tabs.append(
                        {"key": cat_key, "label": age_cat, "players": cat_players}
                    )

    return render_template(
        "index.html",
        tournaments=tournaments,
        live_matches=live_matches,
        upcoming_matches=upcoming_matches,
        recent_matches=recent_matches,
        has_started_tournament=has_started_tournament,
        leaderboard_tabs=leaderboard_tabs,
        formats=TOURNAMENT_FORMATS,
    )


@main_bp.route("/tournaments")
def tournament_list():
    """List all tournaments"""
    tournaments = get_visible_tournaments()
    managed_tournament_ids = set()
    user = get_current_user()
    if user:
        from app.domain.models import TournamentStaff

        staff_rows = TournamentStaff.query.filter(
            TournamentStaff.user_id == user.id,
            TournamentStaff.role.in_(["manager", "tournament_admin"]),
        ).all()
        managed_tournament_ids = {s.tournament_id for s in staff_rows}
    return render_template(
        "tournament/list.html",
        tournaments=tournaments,
        managed_tournament_ids=managed_tournament_ids,
        formats=TOURNAMENT_FORMATS,
    )


@main_bp.route("/favicon.ico")
def favicon():
    """Favicon endpoint to prevent 404 logs."""
    return current_app.send_static_file("brand/monogram-on-dark.svg")
