import csv
import hashlib
import io
import logging
import os
from typing import Optional
from flask import (
    Blueprint,
    make_response,
    abort,
    redirect,
    url_for,
    flash,
    request,
    Response,
    current_app,
)
from slugify import slugify

from app.domain.models import db, Tournament, Category, Match, Group, Participant, Registration
from app.web.controllers.auth import (
    login_required,
    role_required,
    check_tournament_ownership,
    get_current_user,
)
from app.services.analytics_service import (
    build_financial_ledger_rows,
    get_tournament_analytics_dashboard,
)
from app.services.pdf.draw_adapter import DrawExportAdapter
from app.services.pdf.order_of_play_adapter import OrderOfPlayExportAdapter
from app.services.pdf.participants_adapter import ParticipantsExportAdapter
from app.services.pdf.pdf_generator import DrawPdfService
from app.services.rbac_service import can_export_draw, can_user_export_pdfs
from app.services.utils.time_utils import now_ist, format_datetime_ist
from app.services.utils.validation import parse_date_safe

logger = logging.getLogger(__name__)

export_bp = Blueprint("export", __name__)


def _build_pdf_filename(*parts: str) -> str:
    """Build a clean, filesystem-safe Title-Case hyphenated PDF filename."""
    cleaned = [slugify(str(p), separator="-", lowercase=False) for p in parts if p]
    cleaned = [c for c in cleaned if c]
    return f"{'-'.join(cleaned) or 'Document'}.pdf"


def make_pdf_response(pdf_bytes: bytes, filename: str, etag: Optional[str] = None) -> Response:
    """Build high-performance downloadable PDF response with Content-Length, ETag, and caching."""
    if not etag:
        etag = hashlib.md5(pdf_bytes).hexdigest()

    # Conditional GET support (instant 304 response)
    if_none_match = request.headers.get("If-None-Match")
    if if_none_match and if_none_match.strip('"') == etag.strip('"'):
        return Response(status=304)

    response = make_response(pdf_bytes)
    response.headers["Content-Type"] = "application/pdf"
    response.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
    response.headers["Content-Length"] = str(len(pdf_bytes))
    response.headers["ETag"] = f'"{etag}"'
    response.headers["Cache-Control"] = "private, max-age=120, must-revalidate"
    response.set_cookie("fileDownloadToken", "true", path="/", max_age=30, samesite="Lax")
    return response


def get_category_winners(category):
    winners = []
    if category.status != "completed":
        return winners

    if category.format in ["round_robin", "doubles_round_robin", "group_stage"]:
        has_ko = bool(
            (getattr(category, "qualifiers_per_group", 0) or 0) > 0
            and Match.query.filter_by(
                category_id=category.id,
                match_type="knockout",
                parent_match_id=None,
            ).first()
            is not None
        )
        if category.format == "group_stage":
            return []
        elif has_ko:
            ranked = (
                Participant.query.filter(
                    Participant.category_id == category.id,
                    Participant.final_rank.isnot(None),
                )
                .order_by(Participant.final_rank.asc(), Participant.id.asc())
                .all()
            )
            champ = next((p for p in ranked if p.final_rank == 1), None)
            runner_up = next((p for p in ranked if p.final_rank == 2), None)
            sfs = [p for p in ranked if p.final_rank in (3, 4)][:2]
            if champ:
                winners.append({"place": "1st", "name": champ.display_name_with_players})
            if runner_up:
                winners.append({"place": "2nd", "name": runner_up.display_name_with_players})
            for sf in sfs:
                winners.append({"place": "3rd", "name": sf.display_name_with_players})
        else:
            from app.services.format_engine.round_robin.logic import (
                RoundRobinFormat,
                is_single_group_round_robin,
            )

            single_group_rr = is_single_group_round_robin(category)
            standings = [
                s["participant"]
                for s in RoundRobinFormat.calculate_final_rankings(category, commit=False)
            ]
            if len(standings) > 0:
                winners.append({"place": "1st", "name": standings[0].display_name_with_players})
            if len(standings) > 1:
                winners.append({"place": "2nd", "name": standings[1].display_name_with_players})
            if len(standings) > 2:
                winners.append({"place": "3rd", "name": standings[2].display_name_with_players})
            if len(standings) > 3 and not single_group_rr:
                winners.append({"place": "4th", "name": standings[3].display_name_with_players})
    else:
        matches = Match.query.filter_by(category_id=category.id).all()
        if not matches:
            return winners

        max_round = max([m.round for m in matches])
        final_matches = [m for m in matches if m.round == max_round]
        final_match = sorted(final_matches, key=lambda m: m.match_number, reverse=True)[0]

        if final_match and final_match.winner_id:
            p1 = final_match.participant1
            p2 = final_match.participant2

            if final_match.winner_id == p1.id:
                winners.append({"place": "1st", "name": p1.display_name_with_players})
                winners.append(
                    {"place": "2nd", "name": p2.display_name_with_players if p2 else "Unknown"}
                )
            else:
                winners.append(
                    {"place": "1st", "name": p2.display_name_with_players if p2 else "Unknown"}
                )
                winners.append({"place": "2nd", "name": p1.display_name_with_players})

    return winners


@export_bp.route("/tournaments/<slug>/category/<int:category_id>/export_pdf")
@export_bp.route("/tournaments/<slug>/category/<int:category_id>/export_draw_pdf")
@export_bp.route("/tournaments/<slug>/categories/<int:category_id>/export_pdf")
@export_bp.route("/tournaments/<slug>/categories/<int:category_id>/export_draw_pdf")
@export_bp.route("/t/<slug>/categories/<int:category_id>/export_pdf")
@export_bp.route("/t/<slug>/categories/<int:category_id>/export_draw_pdf")
def export_category_pdf(slug, category_id):
    """
    Retrieve the existing saved Single Elimination draw, populate the template,
    and return a downloadable PDF.
    Read-only: Never regenerates, reseeds, advances, or mutates database state.
    Publicly accessible when category.draw_published is True. Restricted to owner/superadmin/staff when unpublished.
    """
    slug = slug.strip()
    tournament = Tournament.query.filter_by(url_slug=slug).first_or_404()
    category = Category.query.get_or_404(category_id)

    # Validate tournament/category association
    if category.tournament_id != tournament.id:
        abort(404)

    # Enforce authorization: public if published; owner/superadmin/staff if unpublished
    current_user = get_current_user()
    if not can_export_draw(category, current_user):
        if not current_user:
            flash(
                "The tournament draw is currently in draft mode and has not been published yet.",
                "warning",
            )
            return redirect(url_for("category.view_category", slug=slug, category_id=category_id))
        abort(403)

    # Verify that a saved draw (knockout, group stage, or round robin) exists in the database
    matches = Match.query.filter(
        Match.category_id == category.id,
        Match.parent_match_id.is_(None),
    ).all()

    if not matches or category.status == "setup":
        flash(
            "The tournament draw has not been generated yet. "
            "Please start the category to generate the draw before exporting.",
            "warning",
        )
        return redirect(url_for("category.view_category", slug=slug, category_id=category_id))

    # Sanitize filename to prevent path traversal or invalid characters
    tournament_part = tournament.name or f"Tournament-{tournament.id}"
    category_part = category.name or f"Category-{category.id}"
    filename = _build_pdf_filename(tournament_part, category_part, "Draw")

    # Fast fingerprint check against in-memory cache
    m_stats = (
        db.session.query(
            db.func.count(Match.id),
            db.func.count(Match.completed_at),
            db.func.max(Match.completed_at),
            db.func.max(Match.winner_id),
        )
        .filter(Match.category_id == category.id, Match.parent_match_id.is_(None))
        .first()
    )
    safe_cat_name = slugify(category.name or "", separator="_")
    from app.domain.models import Group
    grp_times = "_".join(
        f"{g.id}:{g.start_time or ''}"
        for g in Group.query.filter_by(category_id=category.id).order_by(Group.id).all()
    )
    tpl_path = os.path.join(current_app.root_path, "web", "templates", "export", "draw_pdf.html")
    tpl_mtime = int(os.path.getmtime(tpl_path)) if os.path.exists(tpl_path) else 0
    cache_key = (
        f"draw_pdf_v3_{tpl_mtime}_{tournament.url_slug}_{category.id}_{safe_cat_name}_{category.format}"
        f"_{m_stats[0]}_{m_stats[1]}_{m_stats[2]}_{m_stats[3]}_{category.start_date}_{category.start_time}_{grp_times}"
    )

    cached_pdf = (
        None if current_app.config.get("TESTING") else DrawPdfService.get_cached_pdf(cache_key)
    )
    if cached_pdf:
        return make_pdf_response(cached_pdf, filename)

    try:
        # Load and adapt the existing saved draw (read-only)
        draw_data = DrawExportAdapter.adapt(tournament, category)
        pdf_buffer = DrawPdfService.render_draw_pdf(draw_data, cache_key=cache_key)
    except Exception as e:
        logger.error(f"Error exporting draw PDF for category {category_id}: {e}", exc_info=True)
        flash("An error occurred while generating the draw PDF.", "danger")
        return redirect(url_for("category.view_category", slug=slug, category_id=category_id))

    return make_pdf_response(pdf_buffer.getvalue(), filename)


@export_bp.route("/tournaments/<slug>/export_all_draws_pdf", methods=["GET", "POST"])
@export_bp.route("/t/<slug>/export_all_draws_pdf", methods=["GET", "POST"])
def export_all_draws_pdf(slug):
    """Export one or more category draw PDFs combined into a single downloadable PDF."""
    import io
    from pypdf import PdfReader, PdfWriter

    slug = slug.strip()
    tournament = Tournament.query.filter_by(url_slug=slug).first_or_404()
    current_user = get_current_user()
    if not can_user_export_pdfs(current_user, tournament):
        if not current_user:
            return redirect(url_for("auth.login", next=request.url))
        abort(403)

    raw_ids = (
        request.form.getlist("category_ids")
        if request.method == "POST"
        else request.args.getlist("category_ids")
    )
    selected_ids = {int(cid) for cid in raw_ids if str(cid).isdigit()}

    eligible_cats = []
    for cat in tournament.categories:
        if cat.status == "setup":
            continue
        if selected_ids and cat.id not in selected_ids:
            continue
        has_matches = (
            Match.query.filter(
                Match.category_id == cat.id,
                Match.parent_match_id.is_(None),
            ).count()
            > 0
        )
        if has_matches:
            eligible_cats.append(cat)

    if not eligible_cats:
        flash("No generated brackets available to export.", "warning")
        return redirect(url_for("tournament.manage_tournament", slug=slug))

    writer = PdfWriter()
    exported_cats = []
    for cat in eligible_cats:
        try:
            draw_data = DrawExportAdapter.adapt(tournament, cat)
            pdf_buf = DrawPdfService.render_draw_pdf(draw_data)
            reader = PdfReader(io.BytesIO(pdf_buf.getvalue()))
            for page in reader.pages:
                writer.add_page(page)
            exported_cats.append(cat)
        except Exception as exc:
            logger.error("Error exporting category %s in bulk PDF: %s", cat.id, exc, exc_info=True)

    if not exported_cats:
        flash("Could not generate PDFs for the selected brackets.", "danger")
        return redirect(url_for("tournament.manage_tournament", slug=slug))

    out = io.BytesIO()
    writer.write(out)
    out.seek(0)

    t_part = tournament.name or f"Tournament-{tournament.id}"
    if len(exported_cats) == 1:
        filename = _build_pdf_filename(t_part, exported_cats[0].name or "Category", "Draw")
    else:
        filename = _build_pdf_filename(t_part, "All", "Brackets")

    return make_pdf_response(out.getvalue(), filename)


@export_bp.route("/t/<slug>/order-of-play/export_pdf")
@export_bp.route("/tournaments/<slug>/order-of-play/export_pdf")
def export_order_of_play_pdf(slug):
    """
    Retrieve and format the existing Order of Play schedule for a tournament,
    render the static template, and return a downloadable PDF.
    Read-only: Never regenerates, reschedules, or mutates database state.
    """
    slug = slug.strip()
    tournament = Tournament.query.filter_by(url_slug=slug).first_or_404()
    current_user = get_current_user()
    if not can_user_export_pdfs(current_user, tournament):
        if not current_user:
            return redirect(url_for("auth.login", next=request.url))
        abort(403)

    # Parse optional filter arguments
    filter_date = parse_date_safe(request.args.get("date"))

    selected_court = request.args.get("court") or None
    session_filter = request.args.get("session", "all")
    if session_filter not in ("all", "day", "evening"):
        session_filter = "all"

    # Build safe, sanitized download filename
    tournament_part = tournament.name or f"Tournament-{tournament.id}"
    date_part = filter_date.strftime("%Y%m%d") if filter_date else "Full"
    session_part = session_filter.title() if session_filter in ("day", "evening") else ""
    filename = _build_pdf_filename(
        tournament_part, "Order-of-Play", date_part, selected_court or "", session_part
    )

    # Build fast state fingerprint for OOP cache
    oop_stats = (
        db.session.query(
            db.func.count(Match.id),
            db.func.count(Match.completed_at),
            db.func.max(Match.completed_at),
            db.func.max(Match.id),
        )
        .filter(Match.tournament_id == tournament.id)
        .first()
    )
    court_part = (
        slugify(selected_court, separator="-", lowercase=False) if selected_court else "all"
    )
    cache_key = f"oop_pdf_{tournament.url_slug}_{date_part}_{court_part}_{session_filter}_{oop_stats[0]}_{oop_stats[1]}_{oop_stats[2]}_{oop_stats[3]}"

    cached_pdf = (
        None if current_app.config.get("TESTING") else DrawPdfService.get_cached_pdf(cache_key)
    )
    if cached_pdf:
        return make_pdf_response(cached_pdf, filename)

    try:
        oop_data = OrderOfPlayExportAdapter.adapt(
            tournament=tournament,
            filter_date=filter_date,
            selected_court=selected_court,
            session_filter=session_filter,
        )
        pdf_buffer = DrawPdfService.render_order_of_play_pdf(oop_data, cache_key=cache_key)
    except Exception as e:
        logger.error(f"Error exporting Order of Play PDF for tournament {slug}: {e}", exc_info=True)
        flash("An error occurred while generating the Order of Play PDF.", "danger")
        return redirect(
            url_for("tournament.order_of_play", slug=slug, date=request.args.get("date", ""))
        )

    return make_pdf_response(pdf_buffer.getvalue(), filename)


def _sanitize_csv_cell(value):
    """Neutralize spreadsheet formula injection (CWE-1236) by prefixing dangerous leading chars."""
    if value is None:
        return ""
    if isinstance(value, (int, float)):
        return value
    s = str(value)
    if s and s[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + s
    return s


def _require_csv_export_access(tournament, category):
    """Enforce tournament privacy and draw publication checks for CSV exports."""
    current_user = get_current_user()
    from app.core.security import has_tournament_access

    is_private_or_unpub = getattr(tournament, "is_private", False) or not getattr(
        tournament, "is_published", True
    )
    if is_private_or_unpub or not getattr(category, "draw_published", False):
        if not current_user:
            abort(401)
        if not has_tournament_access(tournament, min_role="scorer"):
            abort(403)


@export_bp.route("/tournaments/<slug>/category/<int:category_id>/export_matches_csv")
@export_bp.route("/tournaments/<slug>/categories/<int:category_id>/export_matches_csv")
@export_bp.route("/t/<slug>/categories/<int:category_id>/export_matches_csv")
def export_matches_csv(slug, category_id):
    slug = slug.strip()
    tournament = Tournament.query.filter_by(url_slug=slug).first_or_404()
    category = Category.query.get_or_404(category_id)

    if category.tournament_id != tournament.id:
        abort(404)

    _require_csv_export_access(tournament, category)

    si = io.StringIO()
    writer = csv.writer(si)

    writer.writerow(["Round", "Match Number", "Status", "Player 1", "Player 2", "Score", "Winner"])

    matches = (
        Match.query.filter_by(category_id=category.id)
        .order_by(Match.round, Match.match_number)
        .all()
    )
    for match in matches:
        p1_name = match.participant1.name if match.participant1 else "TBD"
        p2_name = match.participant2.name if match.participant2 else "TBD"

        score = ""
        if match.score1 or match.score2:
            score = f"{match.score1 or '0'} - {match.score2 or '0'}"

        winner_name = ""
        if match.winner_id:
            if match.winner_id == match.participant1_id:
                winner_name = p1_name
            elif match.winner_id == match.participant2_id:
                winner_name = p2_name

        writer.writerow(
            [
                _sanitize_csv_cell(match.round),
                _sanitize_csv_cell(match.match_number),
                _sanitize_csv_cell(match.status),
                _sanitize_csv_cell(p1_name),
                _sanitize_csv_cell(p2_name),
                _sanitize_csv_cell(score),
                _sanitize_csv_cell(winner_name),
            ]
        )

    safe_tournament = slugify(tournament.name, separator="_") or f"tournament_{tournament.id}"
    safe_category = slugify(category.name, separator="_") or f"category_{category.id}"
    filename = f"{safe_tournament}_{safe_category}_Matches.csv"

    output = make_response(si.getvalue())
    output.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
    output.headers["Content-type"] = "text/csv"
    return output


@export_bp.route("/tournaments/<slug>/category/<int:category_id>/export_standings_csv")
@export_bp.route("/tournaments/<slug>/categories/<int:category_id>/export_standings_csv")
@export_bp.route("/t/<slug>/categories/<int:category_id>/export_standings_csv")
def export_standings_csv(slug, category_id):
    slug = slug.strip()
    tournament = Tournament.query.filter_by(url_slug=slug).first_or_404()
    category = Category.query.get_or_404(category_id)

    if category.tournament_id != tournament.id:
        abort(404)

    _require_csv_export_access(tournament, category)

    if category.format not in ["round_robin", "group_stage"]:
        abort(400, "Standings export is only available for Round Robin and Group Stage formats.")

    si = io.StringIO()
    writer = csv.writer(si)

    groups_data = []
    if category.format == "group_stage":
        groups = Group.query.filter_by(category_id=category.id).order_by(Group.name).all()
        for group in groups:
            groups_data.append({"name": group.name, "standings": group.get_standings()})
    else:
        groups_data.append({"name": "Standings", "standings": category.get_standings()})

    for group in groups_data:
        writer.writerow([_sanitize_csv_cell(f"--- {group['name']} ---")])
        writer.writerow(
            [
                "Rank",
                "Player",
                "Played",
                "Won",
                "Lost",
                "Points For",
                "Points Against",
                "Points Diff",
            ]
        )

        for idx, p in enumerate(group["standings"]):
            writer.writerow(
                [
                    idx + 1,
                    _sanitize_csv_cell(p.name),
                    p.matches_played,
                    p.matches_won,
                    p.matches_lost,
                    p.points_for,
                    p.points_against,
                    p.points_difference,
                ]
            )
        writer.writerow([])

    safe_tournament = slugify(tournament.name, separator="_") or f"tournament_{tournament.id}"
    safe_category = slugify(category.name, separator="_") or f"category_{category.id}"
    filename = f"{safe_tournament}_{safe_category}_Standings.csv"

    output = make_response(si.getvalue())
    output.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
    output.headers["Content-type"] = "text/csv"
    return output


@export_bp.route("/tournaments/<slug>/participants/export_pdf")
@export_bp.route("/tournaments/<slug>/export_participants_pdf")
@export_bp.route("/t/<slug>/participants/export_pdf")
@login_required
@role_required("organizer", "admin", "superadmin")
def export_participants_pdf(slug):
    """
    Retrieve and format all tournament participants grouped by category with payment method
    and multi-category tags, and return a downloadable PDF.
    Read-only: Never mutates tournament state.
    """
    slug = slug.strip()
    tournament = Tournament.query.filter_by(url_slug=slug).first_or_404()
    current_user = get_current_user()
    if not can_user_export_pdfs(current_user, tournament):
        if not current_user:
            return redirect(url_for("auth.login", next=request.url))
        abort(403)

    # Enforce tournament ownership and authorization
    check_tournament_ownership(tournament)

    tournament_part = tournament.name or f"Tournament-{tournament.id}"
    filename = _build_pdf_filename(tournament_part, "Participants-Roster")

    # Fast state fingerprint check for participants roster cache
    p_stats = (
        db.session.query(db.func.count(Participant.id), db.func.max(Participant.id))
        .filter(Participant.tournament_id == tournament.id)
        .first()
    )
    reg_stats = (
        db.session.query(db.func.count(Registration.id), db.func.max(Registration.id))
        .filter(Registration.tournament_id == tournament.id)
        .first()
    )
    cache_key = f"participants_pdf_v2_{tournament.url_slug}_{p_stats[0]}_{p_stats[1]}_{reg_stats[0]}_{reg_stats[1]}"

    cached_pdf = (
        None if current_app.config.get("TESTING") else DrawPdfService.get_cached_pdf(cache_key)
    )
    if cached_pdf:
        return make_pdf_response(cached_pdf, filename)

    try:
        participants_data = ParticipantsExportAdapter.adapt(tournament)
        pdf_buffer = DrawPdfService.render_participants_pdf(participants_data, cache_key=cache_key)
    except Exception as e:
        logger.error(
            f"Error exporting participants PDF for tournament {tournament.id}: {e}", exc_info=True
        )
        flash("An error occurred while generating the participants PDF.", "danger")
        return redirect(url_for("tournament.view_tournament", slug=slug))

    return make_pdf_response(pdf_buffer.getvalue(), filename)


@export_bp.route("/tournaments/<slug>/categories/<int:category_id>/export_tier_roster_pdf")
@export_bp.route("/t/<slug>/categories/<int:category_id>/export_tier_roster_pdf")
def export_category_tier_roster_pdf(slug, category_id):
    """Export category player roster (Name, Gender) with blank Tier assignment column as PDF."""
    from app.domain.models import PlayerCategoryTier

    slug = slug.strip()
    tournament = Tournament.query.filter_by(url_slug=slug).first_or_404()
    category = Category.query.get_or_404(category_id)
    if category.tournament_id != tournament.id:
        abort(404)

    current_user = get_current_user()
    if not can_user_export_pdfs(current_user, tournament):
        if not current_user:
            return redirect(url_for("auth.login", next=request.url))
        abort(403)
    check_tournament_ownership(tournament)

    is_tier_roster = category.format in ("group_stage", "team_doubles_championship")

    seen_player_ids = set()
    players_out = []

    tier_rows = (
        PlayerCategoryTier.query.filter_by(category_id=category.id)
        .order_by(PlayerCategoryTier.id.asc())
        .all()
    )
    player_tier_map = {}
    for tr in tier_rows:
        lbl = (getattr(tr, "tier", None) or "").strip().upper()
        if tr.player_id and lbl:
            player_tier_map[tr.player_id] = lbl

    def _add_player(p_obj):
        if not p_obj or p_obj.id in seen_player_ids:
            return
        if getattr(p_obj, "is_dummy", False):
            return
        seen_player_ids.add(p_obj.id)
        players_out.append(
            {
                "id": p_obj.id,
                "name": p_obj.name,
                "gender": getattr(p_obj, "gender", None) or "-",
                "tier": player_tier_map.get(p_obj.id),
            }
        )

    participants = (
        Participant.query.filter_by(category_id=category.id).order_by(Participant.id.asc()).all()
    )
    for p in participants:
        if p.team_members:
            for m in sorted(p.team_members, key=lambda x: (x.roster_order or 99, x.id)):
                _add_player(m.player)
        elif p.player:
            _add_player(p.player)
            if getattr(p, "player2", None):
                _add_player(p.player2)
        elif p.name:
            players_out.append({"id": None, "name": p.name, "gender": "-", "tier": None})

    for tr in tier_rows:
        _add_player(tr.player)

    for reg in (
        Registration.query.filter_by(category_id=category.id, status="approved")
        .order_by(Registration.id.asc())
        .all()
    ):
        _add_player(reg.player)

    players_out.sort(key=lambda item: (item["name"] or "").lower())

    k = 3 if category.format == "team_doubles_championship" else (category.max_players_per_team or 3)
    k = max(2, min(int(k), 10))
    tier_letters = [chr(65 + idx) for idx in range(k)]
    tier_set = set(tier_letters)

    def _tier_role_label(idx: int) -> str:
        if idx == 0:
            return "Captain"
        if idx == 1:
            return "Vice-Captain"
        return f"Member {idx - 1}"

    tiers_grouped = []
    for idx, letter in enumerate(tier_letters):
        t_players = [p for p in players_out if p.get("tier") == letter]
        tiers_grouped.append(
            {
                "letter": letter,
                "role_label": _tier_role_label(idx),
                "players": t_players,
            }
        )

    unassigned_players = [p for p in players_out if p.get("tier") not in tier_set]
    assigned_count = len(players_out) - len(unassigned_players)

    from app.services.format_engine import TOURNAMENT_FORMATS

    fmt_obj = TOURNAMENT_FORMATS.get(category.format)
    fmt_label = (
        fmt_obj.get("name") if isinstance(fmt_obj, dict) else getattr(fmt_obj, "name", None)
    ) or (category.format or "Division")

    roster_data = {
        "tournament_name": tournament.name,
        "category_name": category.name,
        "format_label": (
            "Team Doubles Championship"
            if category.format == "team_doubles_championship"
            else ("Group Stage + Knockout" if category.format == "group_stage" else fmt_label)
        ),
        "is_tier_roster": is_tier_roster,
        "players": players_out,
        "tiers": tiers_grouped,
        "unassigned_players": unassigned_players,
        "assigned_count": assigned_count,
        "tier_letters": tier_letters,
        "generated_at": format_datetime_ist(now_ist(), "%d %b %Y, %H:%M IST"),
    }

    suffix = "Tier-Roster" if is_tier_roster else "Roster"
    filename = _build_pdf_filename(tournament.name or f"Tournament-{tournament.id}", category.name, suffix)
    pdf_buffer = DrawPdfService.render_category_tier_roster_pdf(roster_data)
    return make_pdf_response(pdf_buffer.getvalue(), filename)


@export_bp.route("/tournaments/<slug>/results/export_pdf")
@export_bp.route("/t/<slug>/results/export_pdf")
def export_results_pdf(slug):
    """Export official Tournament Results & Standings (Champion, Runner-Up, Semi-Finalists) as PDF."""
    from app.services.format_engine import TOURNAMENT_FORMATS

    slug = slug.strip()
    tournament = Tournament.query.filter_by(url_slug=slug).first_or_404()
    current_user = get_current_user()
    if not can_user_export_pdfs(current_user, tournament):
        if not current_user:
            return redirect(url_for("auth.login", next=request.url))
        abort(403)

    category_id = request.args.get("category_id", type=int)
    completed_cats = [c for c in tournament.categories if c.status == "completed"]
    if category_id:
        completed_cats = [c for c in completed_cats if c.id == category_id]

    if not completed_cats:
        flash("No completed divisions available to export.", "warning")
        return redirect(url_for("tournament.view_tournament", slug=slug) + "#results")

    from app.services.format_engine.round_robin.logic import is_single_group_round_robin

    divisions = []
    for cat in completed_cats:
        single_group_rr = is_single_group_round_robin(cat)
        champ = next((p for p in cat.participants if p.final_rank == 1), None)
        runner_up = next((p for p in cat.participants if p.final_rank == 2), None)
        sf_list = [
            p.display_name_with_players
            for p in cat.participants
            if p.final_rank == 3 or (p.final_rank == 4 and not single_group_rr)
        ][: 1 if single_group_rr else 2]
        fmt_obj = TOURNAMENT_FORMATS.get(cat.format)
        fmt_label = (
            fmt_obj.get("name")
            if isinstance(fmt_obj, dict)
            else getattr(fmt_obj, "name", None)
        ) or (cat.format or "Division")
        divisions.append(
            {
                "name": cat.name,
                "format_label": fmt_label,
                "champion": champ.display_name_with_players if champ else None,
                "champion_seed": (champ.manual_seed or champ.seed) if champ else None,
                "runner_up": runner_up.display_name_with_players if runner_up else None,
                "semi_finalists": sf_list,
            }
        )

    results_data = {
        "tournament_name": tournament.name,
        "venue": getattr(tournament, "venue", None),
        "generated_at": format_datetime_ist(now_ist()),
        "divisions": divisions,
    }

    t_part = tournament.name or f"Tournament-{tournament.id}"
    if category_id and len(completed_cats) == 1:
        filename = _build_pdf_filename(t_part, completed_cats[0].name or "Division", "Results")
    else:
        filename = _build_pdf_filename(t_part, "Results")

    try:
        pdf_buffer = DrawPdfService.render_results_pdf(results_data)
    except Exception as e:
        logger.error("Error exporting results PDF for tournament %s: %s", tournament.id, e, exc_info=True)
        flash("An error occurred while generating the results PDF.", "danger")
        return redirect(url_for("tournament.view_tournament", slug=slug) + "#results")

    return make_pdf_response(pdf_buffer.getvalue(), filename)


@export_bp.route("/tournaments/<slug>/export/financial-report")
@export_bp.route("/t/<slug>/export/financial-report")
@login_required
@role_required("organizer", "admin", "superadmin")
def export_financial_report_pdf(slug):
    """Export an Executive Financial & Analytics PDF debrief report."""

    slug = slug.strip()
    tournament = Tournament.query.filter_by(url_slug=slug).first_or_404()
    current_user = get_current_user()
    if not can_user_export_pdfs(current_user, tournament):
        if not current_user:
            return redirect(url_for("auth.login", next=request.url))
        abort(403)
    check_tournament_ownership(tournament)

    tournament_part = tournament.name or f"Tournament-{tournament.id}"
    filename = _build_pdf_filename(tournament_part, "Financial-Report")

    try:
        analytics_data = get_tournament_analytics_dashboard(tournament)
        generated_at_ist = format_datetime_ist(now_ist(aware=True), "%d %b %Y, %H:%M")
        pdf_buffer = DrawPdfService.render_financial_report_pdf(
            tournament, analytics_data, generated_at_ist=generated_at_ist
        )
    except Exception as e:
        logger.error(
            f"Error exporting financial PDF for tournament {tournament.id}: {e}", exc_info=True
        )
        flash("An error occurred while generating the executive financial report PDF.", "error")
        return redirect(url_for("tournament.manage_tournament", slug=slug) + "#analytics")

    return make_pdf_response(pdf_buffer.getvalue(), filename)


@export_bp.route("/tournaments/<slug>/export/financial-ledger-csv")
@export_bp.route("/t/<slug>/export/financial-ledger-csv")
@login_required
@role_required("organizer", "admin", "superadmin")
def export_financial_ledger_csv(slug):
    """Export itemized inflows, sponsors, and operating expenses as a CSV ledger."""
    slug = slug.strip()
    tournament = Tournament.query.filter_by(url_slug=slug).first_or_404()
    current_user = get_current_user()
    if not can_user_export_pdfs(current_user, tournament):
        if not current_user:
            return redirect(url_for("auth.login", next=request.url))
        abort(403)
    check_tournament_ownership(tournament)

    rows = build_financial_ledger_rows(tournament)

    si = io.StringIO()
    si.write("\ufeff")  # UTF-8 BOM for clean Excel opening with INR symbols
    writer = csv.writer(si)
    writer.writerow(
        [
            "Date (IST)",
            "Type",
            "Category / Source",
            "Party / Item",
            "Payment Mode",
            "Reference / Notes",
            "Amount (INR)",
        ]
    )

    for row in rows:
        writer.writerow(
            [
                row["date"],
                row["type"],
                row["source"],
                row["party"],
                row["method"],
                row["reference"],
                f"{row['amount']:.2f}",
            ]
        )

    safe_tournament = slugify(tournament.name, separator="_") or f"tournament_{tournament.id}"
    filename = f"{safe_tournament}_Financial_Ledger.csv"

    output = make_response(si.getvalue())
    output.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
    output.headers["Content-type"] = "text/csv; charset=utf-8"
    return output
