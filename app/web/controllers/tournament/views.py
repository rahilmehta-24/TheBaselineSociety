"""Tournament CRUD, view, print, manage, seeding, and deletion routes."""

from app.services.utils.time_utils import now_utc
from app.services.utils.validation import get_safe_redirect_url
from datetime import datetime, timedelta
import json

from flask import (
    abort,
    flash,
    redirect,
    render_template,
    request,
    url_for,
)
from slugify import slugify

from app.core.security import (
    check_tournament_ownership,
    get_current_user,
    login_required,
    role_required,
)
from app.domain.constants import PERM_TOURNAMENT_CREATE
from app.domain.models import (
    Category,
    Match,
    Participant,
    ParticipantImportBatch,
    Player,
    Registration,
    Tournament,
    TournamentSettings,
    TournamentStaff,
    User,
    db,
)
from app.services.analytics_service import get_tournament_analytics_dashboard
from app.services.format_engine import TOURNAMENT_FORMATS, get_format
from app.services.rbac_service import has_permission
from app.services.utils.audit import log_audit
from app.services.utils.validation import (
    parse_date_safe,
    parse_datetime_safe,
    sanitize_rich_html,
    validate_email,
    validate_mobile,
    validate_name,
    validate_operating_hours,
    validate_partner_name,
    validate_tournament_dates,
    validate_upi_id,
)


from app.web.controllers.tournament import tournament_bp
from app.web.controllers.tournament.helpers import (
    _get_hostable_academies,
    _resolve_academy_context,
    _user_can_access_internal_academy_tournament,
)


@tournament_bp.route("/tournaments/new", methods=["GET", "POST"])
@login_required
def create_tournament():
    """Create new tournament"""
    current_u = get_current_user()
    if not has_permission(current_u, PERM_TOURNAMENT_CREATE):
        abort(403)

    academy_id = request.args.get("academy_id")
    academy = _resolve_academy_context(academy_id, current_u)
    hostable_academies = _get_hostable_academies(current_u)

    if request.method == "POST":
        name = request.form.get("name")
        creator_name = (
            (request.form.get("creator_name") or "").strip()
            or current_u.full_name
            or current_u.username
        )
        description = sanitize_rich_html(request.form.get("description", "")) or ""
        payment_upi_id = request.form.get("payment_upi_id", "").strip()
        game_info = request.form.get("game_info", "")
        academy_id = request.form.get("academy_id") or academy_id
        academy = _resolve_academy_context(academy_id, current_u)
        academy_id = academy.id if academy else None
        is_internal = bool(academy_id) and (request.form.get("is_internal") == "on")

        # Handle custom tournament logo upload
        logo_url = None
        if "logo" in request.files:
            logo_file = request.files.get("logo")
            if logo_file and logo_file.filename:
                try:
                    from app.services.utils.uploads import save_uploaded_logo

                    logo_url = save_uploaded_logo(logo_file, subfolder="tournaments/logos")
                except ValueError as e:
                    flash(str(e), "error")
                    return render_template(
                        "tournament/create.html",
                        academy_id=academy_id,
                        academy=academy,
                        hostable_academies=hostable_academies,
                        formats=TOURNAMENT_FORMATS,
                    )

        ok, clean_name = validate_name(name, min_len=3, max_len=100, field_name="Tournament Name")
        if not ok:
            flash(clean_name, "error")
            return render_template(
                "tournament/create.html",
                academy_id=academy_id,
                academy=academy,
                hostable_academies=hostable_academies,
                formats=TOURNAMENT_FORMATS,
            )
        name = clean_name

        if payment_upi_id:
            ok, clean_upi = validate_upi_id(payment_upi_id, required=False)
            if not ok:
                flash(clean_upi, "error")
                return render_template(
                    "tournament/create.html",
                    academy_id=academy_id,
                    academy=academy,
                    hostable_academies=hostable_academies,
                    formats=TOURNAMENT_FORMATS,
                )
            payment_upi_id = clean_upi

        # Set legacy values for backwards compatibility, but do not prompt for them
        format_type = None
        max_participants = None
        num_sets = 1
        games_per_set = 6

        # Extract tournament duration & daily operating timings
        start_date_str = request.form.get("start_date")
        end_date_str = request.form.get("end_date")
        duration_days = request.form.get("duration_days", type=int)
        court_operating_start = request.form.get("court_operating_start") or "09:00"
        court_operating_end = request.form.get("court_operating_end") or "19:00"
        num_courts = request.form.get("num_courts", type=int) or 2
        court_names = request.form.get("court_names", "").strip() or None

        start_date = parse_date_safe(start_date_str)
        end_date = parse_date_safe(end_date_str)

        if start_date and duration_days and duration_days >= 1:
            computed_end = start_date + timedelta(days=duration_days - 1)
            if not end_date or end_date < start_date:
                end_date = computed_end
        elif start_date and not end_date:
            end_date = start_date
        elif end_date and not start_date:
            start_date = end_date
        if start_date and end_date and end_date < start_date:
            end_date = start_date

        # Parse dynamic per-day operating hours
        daily_dict = {}
        raw_json = request.form.get("daily_operating_hours")
        if raw_json:
            try:
                daily_dict = json.loads(raw_json)
            except Exception:
                daily_dict = {}

        for k, v in request.form.items():
            if k.startswith("daily_start_"):
                d_key = k[len("daily_start_") :]
                if d_key not in daily_dict:
                    daily_dict[d_key] = {}
                daily_dict[d_key]["start"] = v
            elif k.startswith("daily_end_"):
                d_key = k[len("daily_end_") :]
                if d_key not in daily_dict:
                    daily_dict[d_key] = {}
                daily_dict[d_key]["end"] = v

        if start_date and end_date:
            num_days = (end_date - start_date).days + 1
            valid_range = {
                (start_date + timedelta(days=i)).strftime("%Y-%m-%d") for i in range(num_days)
            }
            daily_dict = {dk: dv for dk, dv in daily_dict.items() if dk in valid_range}

        daily_operating_hours = json.dumps(daily_dict) if daily_dict else None

        # Parse flexible format status & registration lifecycle
        format_status = (request.form.get("format_status") or "NOT_DECIDED").strip().upper()
        if format_status not in ["NOT_DECIDED", "FINALIZED"]:
            format_status = "NOT_DECIDED"

        registration_status = (request.form.get("registration_status") or "").strip().upper()
        if registration_status not in ["DRAFT", "UPCOMING", "OPEN", "CLOSED"]:
            if (
                request.form.get("open_registration") == "on"
                or request.form.get("status") == "registration"
            ):
                registration_status = "OPEN"
            else:
                registration_status = "DRAFT"

        initial_status = request.form.get("status")
        if initial_status not in ["setup", "registration", "in_progress", "completed"]:
            initial_status = "registration" if registration_status == "OPEN" else "setup"

        tz_offset = request.form.get("tz_offset", type=int)
        registration_opens_at = parse_datetime_safe(request.form.get("registration_opens_at"))
        if registration_opens_at and tz_offset is not None:
            registration_opens_at += timedelta(minutes=tz_offset)

        registration_closes_at = parse_datetime_safe(request.form.get("registration_closes_at"))
        if registration_closes_at and tz_offset is not None:
            registration_closes_at += timedelta(minutes=tz_offset)

        is_published = request.form.get("is_published", "on") in ["on", "true", "1", True]

        # Generate URL slug
        url_slug = slugify(name)

        # Check if slug already exists
        existing = Tournament.query.filter_by(url_slug=url_slug).first()
        if existing:
            url_slug = f"{url_slug}-{datetime.now().strftime('%Y%m%d%H%M%S')}"

        # Create tournament
        order_of_play_mode = request.form.get("order_of_play_mode", "manual").strip().lower()
        if order_of_play_mode not in ("order_of_play", "manual", "dynamic"):
            order_of_play_mode = "manual"

        tournament = Tournament(
            user_id=get_current_user().id,
            creator_name=creator_name,
            name=name,
            url_slug=url_slug,
            description=description,
            game_info=game_info,
            format=format_type,
            format_status=format_status,
            status=initial_status,
            max_participants=max_participants,
            num_sets=num_sets,
            games_per_set=games_per_set,
            has_categories=True,  # Force categories for all new tournaments
            academy_id=academy_id if academy_id else None,
            is_internal=is_internal,
            payment_upi_id=payment_upi_id if payment_upi_id else None,
            registration_status=registration_status,
            registration_opens_at=registration_opens_at,
            registration_closes_at=registration_closes_at,
            is_published=is_published,
            start_date=start_date,
            end_date=end_date,
            court_operating_start=court_operating_start,
            court_operating_end=court_operating_end,
            daily_operating_hours=daily_operating_hours,
            num_courts=num_courts,
            court_names=court_names,
            order_of_play_mode=order_of_play_mode,
            logo_url=logo_url,
        )

        try:
            db.session.add(tournament)
            db.session.commit()

            # Create default settings
            settings = TournamentSettings.query.filter_by(tournament_id=tournament.id).first()
            if not settings:
                settings = TournamentSettings(tournament_id=tournament.id)
                db.session.add(settings)

            # Handle initial categories configured during creation
            initial_cats = request.form.getlist("category_names") or request.form.getlist(
                "categories"
            )
            if not initial_cats and request.form.get("category_names_csv"):
                initial_cats = [
                    c.strip()
                    for c in request.form.get("category_names_csv").split(",")
                    if c.strip()
                ]

            for cat_name in initial_cats:
                cat_name_clean = cat_name.strip()
                if cat_name_clean:
                    new_cat = Category(
                        tournament_id=tournament.id,
                        name=cat_name_clean,
                        format=None if format_status == "NOT_DECIDED" else "single_elimination",
                        format_status=format_status,
                        registration_status="OPEN",
                        is_registration_open=True,
                    )
                    db.session.add(new_cat)

            db.session.commit()
            log_audit(
                action_type="CREATE_TOURNAMENT",
                target_id=tournament.id,
                target_name=tournament.name,
                reason="Created new tournament",
                details={"creator_name": creator_name, "academy_id": academy_id},
            )

            flash("Tournament created successfully!", "success")
            return redirect(url_for("tournament.manage_tournament", slug=tournament.url_slug))
        except Exception:
            db.session.rollback()
            flash("Error creating tournament. Please try again.", "error")

    academy_id = request.args.get("academy_id")
    academy = _resolve_academy_context(academy_id, current_u)
    return render_template(
        "tournament/create.html",
        academy_id=academy.id if academy else academy_id,
        academy=academy,
        hostable_academies=hostable_academies,
        formats=TOURNAMENT_FORMATS,
    )


@tournament_bp.route("/t/<slug>")
@tournament_bp.route("/tournaments/<slug>")
def view_tournament(slug):
    """View tournament hub (brackets, schedule, organizer dashboard)"""
    tournament = (
        Tournament.query.options(
            db.joinedload(Tournament.categories).joinedload(Category.participants)
        )
        .filter_by(url_slug=slug)
        .first_or_404()
    )

    if not _user_can_access_internal_academy_tournament(get_current_user(), tournament):
        abort(403)

    participants = (
        Participant.query.filter_by(tournament_id=tournament.id).order_by(Participant.seed).all()
    )
    matches = (
        Match.query.options(
            db.joinedload(Match.participant1),
            db.joinedload(Match.participant2),
            db.joinedload(Match.winner),
            db.joinedload(Match.category),
        )
        .filter_by(tournament_id=tournament.id)
        .order_by(Match.round, Match.match_number)
        .all()
    )

    # Group matches by round
    rounds = {}
    winners_rounds = {}
    losers_rounds = {}
    grand_finals = []
    for match in matches:
        if match.round not in rounds:
            rounds[match.round] = []
        rounds[match.round].append(match)

        # Double elimination separation
        if match.bracket_type == "winners":
            if match.round not in winners_rounds:
                winners_rounds[match.round] = []
            winners_rounds[match.round].append(match)
        elif match.bracket_type == "losers":
            if match.round not in losers_rounds:
                losers_rounds[match.round] = []
            losers_rounds[match.round].append(match)
        elif match.bracket_type in ["grand_finals", "grand_final"]:
            grand_finals.append(match)

    def _is_bye_match(m):
        if getattr(m, "is_bye", False):
            return True
        s1 = (m.score1 or "").strip().lower()
        s2 = (m.score2 or "").strip().lower()
        if s1 == "bye" or s2 == "bye":
            return True
        return bool(
            (m.round or 1) == 1
            and (not m.participant1_id or not m.participant2_id)
            and (m.status == "completed" or m.match_type == "knockout")
        )

    withdrawn_pids_by_cat = {
        cat.id: {p.id for p in cat.participants if getattr(p, "withdrawal_status", None)}
        for cat in tournament.categories
    }

    def _is_active_top_level_match(m, cat_obj):
        if getattr(m, "parent_match_id", None) is not None:
            return False
        if _is_bye_match(m):
            return False
        if m.status != "completed":
            w_ids = withdrawn_pids_by_cat.get(m.category_id, set())
            if m.participant1_id in w_ids or m.participant2_id in w_ids:
                return False
            if cat_obj and cat_obj.status == "completed":
                return False
        return True

    def compute_category_match_counts(cat_obj):
        top_matches = [m for m in cat_obj.matches if _is_active_top_level_match(m, cat_obj)]
        completed = sum(1 for m in top_matches if m.status == "completed")
        total = len(top_matches)
        progress = int((completed / total) * 100) if total > 0 else 0
        return {"completed": completed, "total": total, "progress": progress}

    def _parse_match_games(score_str):
        if not score_str:
            return 0, 0
        raw = str(score_str).strip()
        if not raw or raw.upper() in ("N/A", "W/O", "BYE"):
            return 0, 0
        gf, ga = 0, 0
        for token in raw.split(","):
            part = token.strip()
            if not part or part.upper() in ("RET", "W/O") or "-" not in part:
                continue
            left, right = part.split("-", 1)
            left_num = left.split("(")[0].strip()
            right_num = right.split("(")[0].strip()
            if left_num.isdigit() and right_num.isdigit():
                gf += int(left_num)
                ga += int(right_num)
        return gf, ga

    # Aggregate player performance and upcoming match schedule
    player_stats = {}
    if tournament.has_categories:
        # Pre-build stats dictionary from participants
        for category in tournament.categories:
            for participant in category.participants:
                if participant.name not in player_stats:
                    p_age = None
                    if participant.player and getattr(participant.player, "age", None) is not None:
                        p_age = participant.player.age
                    elif getattr(participant, "dob", None):
                        from app.domain.models import calculate_age_from_dob

                        p_age = calculate_age_from_dob(participant.dob)
                    player_stats[participant.name] = {
                        "name": participant.name,
                        "player_id": participant.player_id,
                        "age": p_age,
                        "categories": [],
                        "total_matches": 0,
                        "total_wins": 0,
                        "total_losses": 0,
                        "win_rate": 0.0,
                        "games_won": 0,
                        "games_lost": 0,
                        "game_diff": 0,
                        "placements": [],
                    }
                if not player_stats[participant.name]["player_id"] and participant.player_id:
                    player_stats[participant.name]["player_id"] = participant.player_id
                if category.name not in player_stats[participant.name]["categories"]:
                    player_stats[participant.name]["categories"].append(category.name)

        # Iterate over pre-loaded matches once to count played matches, wins, and games
        for match in matches:
            if (
                match.status == "completed"
                and match.category_id
                and match.participant1_id
                and match.participant2_id
                and not _is_bye_match(match)
            ):
                p1_name = match.participant1.name if match.participant1 else None
                p2_name = match.participant2.name if match.participant2 else None
                winner_name = match.winner.name if match.winner else None
                g1, g2 = _parse_match_games(match.score1)

                if p1_name and p1_name in player_stats:
                    player_stats[p1_name]["total_matches"] += 1
                    player_stats[p1_name]["games_won"] += g1
                    player_stats[p1_name]["games_lost"] += g2
                if p2_name and p2_name in player_stats:
                    player_stats[p2_name]["total_matches"] += 1
                    player_stats[p2_name]["games_won"] += g2
                    player_stats[p2_name]["games_lost"] += g1
                if winner_name and winner_name in player_stats:
                    player_stats[winner_name]["total_wins"] += 1

        # Calculate placements
        for category in tournament.categories:
            if category.status == "completed":
                cat_matches = [
                    m
                    for m in matches
                    if m.category_id == category.id and m.match_type != "round_robin"
                ]
                if cat_matches:
                    max_round = max([m.round for m in cat_matches], default=0)
                    finals = [m for m in cat_matches if m.round == max_round]
                    semis = (
                        [m for m in cat_matches if m.round == max_round - 1]
                        if max_round >= 2
                        else []
                    )

                    for participant in category.participants:
                        p_name = participant.name
                        if p_name in player_stats:
                            if finals and finals[0].winner_id == participant.id:
                                player_stats[p_name]["placements"].append(
                                    ("Champion", category.name)
                                )
                            elif finals and participant.id in [
                                finals[0].participant1_id,
                                finals[0].participant2_id,
                            ]:
                                player_stats[p_name]["placements"].append(
                                    ("Runner-Up", category.name)
                                )
                            else:
                                for sm in semis:
                                    if (
                                        participant.id in [sm.participant1_id, sm.participant2_id]
                                        and sm.winner_id != participant.id
                                    ):
                                        player_stats[p_name]["placements"].append(
                                            ("Semi-Finalist", category.name)
                                        )
                                        break

    # Sort placements & compute derived performance metrics
    placement_weights = {"Champion": 3, "Runner-Up": 2, "Semi-Finalist": 1}
    for player in player_stats.values():
        if player["placements"]:
            player["placements"].sort(key=lambda x: placement_weights.get(x[0], 0), reverse=True)
        tm = player["total_matches"]
        tw = player["total_wins"]
        player["total_losses"] = max(0, tm - tw)
        player["win_rate"] = round((tw / tm) * 100, 1) if tm > 0 else 0.0
        player["game_diff"] = player["games_won"] - player["games_lost"]

    player_registry = sorted(
        player_stats.values(),
        key=lambda x: (
            placement_weights.get(x["placements"][0][0], 0) if x["placements"] else 0,
            x["total_wins"],
            x["win_rate"],
            x["game_diff"],
            -x["total_losses"],
            x["name"].lower(),
        ),
        reverse=True,
    )

    # Build per-player scheduled/upcoming matches for "Search the Player" tab
    from app.services.utils.time_utils import format_datetime_ist

    cat_by_id = {c.id: c for c in tournament.categories}
    cat_max_ko_round = {}
    for m in matches:
        if m.category_id and m.match_type != "round_robin":
            cat_max_ko_round[m.category_id] = max(
                cat_max_ko_round.get(m.category_id, 0), m.round or 1
            )

    upcoming_by_player = {}
    for match in matches:
        if (
            match.status not in ("pending", "in_progress")
            or not match.category_id
            or _is_bye_match(match)
            or (not match.participant1_id and not match.participant2_id)
        ):
            continue

        cat_obj = cat_by_id.get(match.category_id)
        if match.match_type == "round_robin" or match.group_id:
            round_label = f"Group {match.group.name}" if match.group else "Group Stage"
        else:
            max_r = cat_max_ko_round.get(match.category_id, 1)
            diff = max_r - (match.round or 1)
            if diff == 0:
                round_label = "Final"
            elif diff == 1:
                round_label = "Semi-Finals"
            elif diff == 2:
                round_label = "Quarter-Finals"
            else:
                round_label = f"Round {match.round or 1}"

        sched_display = (
            f"{format_datetime_ist(match.scheduled_time, '%d %b, %H:%M')} IST"
            if match.scheduled_time
            else "Time TBD"
        )
        sort_key = (
            0 if match.status == "in_progress" else 1,
            0 if match.scheduled_time else 1,
            match.scheduled_time.isoformat() if match.scheduled_time else "",
            match.round or 1,
            match.match_number or 0,
        )
        draw_url = url_for(
            "category.view_category", slug=tournament.url_slug, category_id=match.category_id
        )

        for p_obj, opp_obj in [
            (match.participant1, match.participant2),
            (match.participant2, match.participant1),
        ]:
            if not p_obj:
                continue
            upcoming_by_player.setdefault(p_obj.name, []).append(
                {
                    "opponent_name": opp_obj.name if opp_obj else "TBD",
                    "category_name": cat_obj.name if cat_obj else "",
                    "round_label": round_label,
                    "scheduled_time": sched_display,
                    "court_name": match.court_name or "",
                    "status": match.status,
                    "draw_url": draw_url,
                    "_sort": sort_key,
                }
            )

    searchable_players = []
    for p_name in sorted(player_stats.keys(), key=lambda s: s.lower()):
        p_info = player_stats[p_name]
        raw_upcoming = upcoming_by_player.get(p_name, [])
        raw_upcoming.sort(key=lambda item: item["_sort"])
        clean_upcoming = [{k: v for k, v in item.items() if k != "_sort"} for item in raw_upcoming]
        searchable_players.append(
            {
                "name": p_info["name"],
                "player_id": p_info["player_id"],
                "categories": p_info["categories"],
                "upcoming_matches": clean_upcoming,
            }
        )

    # Compute overall tournament performance KPIs & stage/division-scoped analytics
    analytics_stage = (request.args.get("analytics_stage") or "all").strip().lower()
    if analytics_stage not in ("all", "round_robin", "knockout"):
        analytics_stage = "all"
    analytics_cat = request.args.get("analytics_cat", type=int)
    if analytics_cat and analytics_cat not in cat_by_id:
        analytics_cat = None

    def _is_rr_match(m):
        return (m.match_type in ("round_robin", "group_stage")) or (m.group_id is not None)

    def _parse_match_score_by_format(m, cat_obj):
        s1_raw = (m.score1 or "").strip()
        s2_raw = (m.score2 or "").strip()
        fmt = (
            getattr(m, "scoring_format", None)
            or (getattr(cat_obj, "scoring_format", None) if cat_obj else None)
            or ""
        ).lower()
        if fmt == "points" or (s1_raw.isdigit() and s2_raw.isdigit()):
            v1 = int(s1_raw) if s1_raw.isdigit() else 0
            v2 = int(s2_raw) if s2_raw.isdigit() else 0
            return "points", v1, v2
        g1, g2 = _parse_match_games(s1_raw)
        return "games", g1, g2

    rr_total = 0
    rr_played = 0
    ko_total = 0
    ko_played = 0
    analytics_matches = []
    for match in matches:
        if not match.category_id:
            continue
        cat_obj = cat_by_id.get(match.category_id)
        if not _is_active_top_level_match(match, cat_obj):
            continue
        if analytics_cat and match.category_id != analytics_cat:
            continue
        is_rr = _is_rr_match(match)
        if is_rr:
            rr_total += 1
            if match.status == "completed" and match.participant1_id and match.participant2_id:
                rr_played += 1
        else:
            ko_total += 1
            if match.status == "completed" and match.participant1_id and match.participant2_id:
                ko_played += 1

        if analytics_stage == "round_robin" and not is_rr:
            continue
        if analytics_stage == "knockout" and is_rr:
            continue
        analytics_matches.append(match)

    # Compute stage/division-scoped player stats for Tournament Analytics
    analytics_player_stats = {}
    for category in tournament.categories:
        if analytics_cat and category.id != analytics_cat:
            continue
        for participant in category.participants:
            if participant.name not in analytics_player_stats:
                base_p = player_stats.get(participant.name, {})
                analytics_player_stats[participant.name] = {
                    "name": participant.name,
                    "player_id": participant.player_id or base_p.get("player_id"),
                    "categories": [],
                    "total_matches": 0,
                    "total_wins": 0,
                    "total_losses": 0,
                    "win_rate": 0.0,
                    "games_won": 0,
                    "games_lost": 0,
                    "game_diff": 0,
                    "points_won": 0,
                    "points_lost": 0,
                    "point_diff": 0,
                    "placements": list(base_p.get("placements", [])),
                }
            if category.name not in analytics_player_stats[participant.name]["categories"]:
                analytics_player_stats[participant.name]["categories"].append(category.name)

    for match in analytics_matches:
        if (
            match.status == "completed"
            and match.participant1_id
            and match.participant2_id
        ):
            p1_name = match.participant1.name if match.participant1 else None
            p2_name = match.participant2.name if match.participant2 else None
            winner_name = match.winner.name if match.winner else None
            cat_obj = cat_by_id.get(match.category_id)
            kind, v1, v2 = _parse_match_score_by_format(match, cat_obj)

            for pname, s_for, s_against in ((p1_name, v1, v2), (p2_name, v2, v1)):
                if pname and pname in analytics_player_stats:
                    analytics_player_stats[pname]["total_matches"] += 1
                    if kind == "points":
                        analytics_player_stats[pname]["points_won"] += s_for
                        analytics_player_stats[pname]["points_lost"] += s_against
                    else:
                        analytics_player_stats[pname]["games_won"] += s_for
                        analytics_player_stats[pname]["games_lost"] += s_against
            if winner_name and winner_name in analytics_player_stats:
                analytics_player_stats[winner_name]["total_wins"] += 1

    for p in analytics_player_stats.values():
        tm = p["total_matches"]
        tw = p["total_wins"]
        p["total_losses"] = max(0, tm - tw)
        p["win_rate"] = round((tw / tm) * 100, 1) if tm > 0 else 0.0
        p["game_diff"] = p["games_won"] - p["games_lost"]
        p["point_diff"] = p["points_won"] - p["points_lost"]
        p["net_diff"] = p["game_diff"] + p["point_diff"]

    analytics_player_registry = sorted(
        analytics_player_stats.values(),
        key=lambda x: (
            placement_weights.get(x["placements"][0][0], 0) if x["placements"] else 0,
            x["total_wins"],
            x["win_rate"],
            x["net_diff"],
            -x["total_losses"],
            x["name"].lower(),
        ),
        reverse=True,
    )

    academies_set = set()
    for p in participants:
        if analytics_cat and p.category_id != analytics_cat:
            continue
        p_player = getattr(p, "player", None)
        p_player_acad = getattr(p_player, "academy", None) if p_player else None
        if p_player_acad and not isinstance(p_player_acad, str):
            p_player_acad = getattr(p_player_acad, "name", "")
        acad = (getattr(p, "academy_name", None) or p_player_acad or "").strip()
        if acad and acad.lower() != "other":
            academies_set.add(acad)

    total_active_matches = 0
    played_matches = 0
    live_matches = 0
    walkover_ret_matches = 0
    total_games = 0
    games_match_count = 0
    total_points = 0
    points_match_count = 0
    total_sets = 0
    bagel_sets = 0
    tiebreak_matches = 0
    marathon_match = None
    closest_points_match = None

    for match in analytics_matches:
        total_active_matches += 1
        if match.status == "in_progress":
            live_matches += 1
        elif match.status == "completed" and match.participant1_id and match.participant2_id:
            played_matches += 1
            s1_raw = (match.score1 or "").strip()
            s2_raw = (match.score2 or "").strip()
            combined_lower = f"{s1_raw} {s2_raw}".lower()
            is_wo_ret = ("w/o" in combined_lower) or ("ret" in combined_lower)
            if is_wo_ret:
                walkover_ret_matches += 1

            cat_obj = cat_by_id.get(match.category_id)
            kind, v1, v2 = _parse_match_score_by_format(match, cat_obj)
            if kind == "points":
                total_points += v1 + v2
                if not is_wo_ret:
                    points_match_count += 1
                if not is_wo_ret and (v1 + v2) > 0 and match.winner:
                    margin = abs(v1 - v2)
                    cand_key = (margin, -(v1 + v2))
                    if closest_points_match is None or cand_key < closest_points_match["_key"]:
                        loser_obj = (
                            match.participant2
                            if match.winner_id == match.participant1_id
                            else match.participant1
                        )
                        win_score = f"{v1}–{v2} pts" if match.winner_id == match.participant1_id else f"{v2}–{v1} pts"
                        closest_points_match = {
                            "winner_name": match.winner.name,
                            "loser_name": loser_obj.name if loser_obj else "Opponent",
                            "score": win_score,
                            "category_name": cat_obj.name if cat_obj else "",
                            "_key": cand_key,
                        }
            else:
                match_games = v1 + v2
                total_games += match_games
                if not is_wo_ret:
                    games_match_count += 1
                if "(" in s1_raw:
                    tiebreak_matches += 1
                for tok in s1_raw.split(","):
                    part = tok.strip()
                    if "-" in part and part.upper() not in ("W/O", "RET"):
                        total_sets += 1
                        l_str, r_str = part.split("-", 1)
                        l_num = l_str.split("(")[0].strip()
                        r_num = r_str.split("(")[0].strip()
                        if l_num.isdigit() and r_num.isdigit():
                            li, ri = int(l_num), int(r_num)
                            if (li == 6 and ri == 0) or (li == 0 and ri == 6):
                                bagel_sets += 1
                if not is_wo_ret and match_games > 0 and match.winner:
                    if marathon_match is None or match_games > marathon_match["total_games"]:
                        loser_obj = (
                            match.participant2
                            if match.winner_id == match.participant1_id
                            else match.participant1
                        )
                        win_score = s1_raw if match.winner_id == match.participant1_id else s2_raw
                        marathon_match = {
                            "winner_name": match.winner.name,
                            "loser_name": loser_obj.name if loser_obj else "Opponent",
                            "score": win_score,
                            "total_games": match_games,
                            "category_name": cat_obj.name if cat_obj else "",
                        }

    if marathon_match is None and closest_points_match is not None:
        marathon_match = {k: v for k, v in closest_points_match.items() if k != "_key"}

    completed_on_court = max(0, played_matches - walkover_ret_matches)
    completion_pct = (
        round((played_matches / total_active_matches) * 100, 1)
        if total_active_matches > 0
        else 0.0
    )
    avg_games_per_match = round(total_games / games_match_count, 1) if games_match_count > 0 else 0.0
    avg_points_per_match = round(total_points / points_match_count, 1) if points_match_count > 0 else 0.0
    tiebreak_pct = round((tiebreak_matches / games_match_count) * 100, 1) if games_match_count > 0 else 0.0

    played_players = [p for p in analytics_player_registry if p["total_matches"] > 0]
    top_wins_player = (
        max(played_players, key=lambda x: (x["total_wins"], x["win_rate"], x["net_diff"]))
        if played_players
        else None
    )
    top_diff_player = (
        max(played_players, key=lambda x: (x["net_diff"], x["total_wins"], x["win_rate"]))
        if played_players
        else None
    )
    eligible_wr = [p for p in played_players if p["total_matches"] >= 2] or played_players
    top_winrate_player = (
        max(eligible_wr, key=lambda x: (x["win_rate"], x["total_wins"], x["net_diff"]))
        if eligible_wr
        else None
    )

    perf_kpis = {
        "total_players": len(analytics_player_registry),
        "academies_count": len(academies_set),
        "total_divisions": 1 if analytics_cat else len(tournament.categories),
        "completed_divisions": (
            1 if (analytics_cat and cat_by_id[analytics_cat].status == "completed")
            else (0 if analytics_cat else sum(1 for c in tournament.categories if c.status == "completed"))
        ),
        "played_matches": played_matches,
        "total_active_matches": total_active_matches,
        "rr_played": rr_played,
        "rr_total": rr_total,
        "ko_played": ko_played,
        "ko_total": ko_total,
        "live_matches": live_matches,
        "completion_pct": completion_pct,
        "total_games": total_games,
        "games_match_count": games_match_count,
        "avg_games_per_match": avg_games_per_match,
        "total_points": total_points,
        "points_match_count": points_match_count,
        "avg_points_per_match": avg_points_per_match,
        "total_sets": total_sets,
        "bagel_sets": bagel_sets,
        "tiebreak_matches": tiebreak_matches,
        "tiebreak_pct": tiebreak_pct,
        "walkover_ret_matches": walkover_ret_matches,
        "completed_on_court": completed_on_court,
        "top_wins_player": top_wins_player,
        "top_diff_player": top_diff_player,
        "top_winrate_player": top_winrate_player,
        "marathon_match": marathon_match,
    }

    # Compute detailed analytics panels
    div_stats_map = {
        c.id: {
            "name": c.name,
            "played": 0,
            "total": 0,
            "live": 0,
            "total_games": 0,
            "total_points": 0,
        }
        for c in tournament.categories
        if not analytics_cat or c.id == analytics_cat
    }
    court_map = {}
    comp_dominant = 0
    comp_competitive = 0
    comp_thrillers = 0
    seeded_matches = 0
    upset_count = 0
    biggest_upsets = []

    for match in analytics_matches:
        d_entry = div_stats_map.get(match.category_id)
        if d_entry is not None:
            d_entry["total"] += 1
            if match.status == "in_progress":
                d_entry["live"] += 1
            elif match.status == "completed" and match.participant1_id and match.participant2_id:
                d_entry["played"] += 1
                kind, dv1, dv2 = _parse_match_score_by_format(match, cat_by_id.get(match.category_id))
                if kind == "points":
                    d_entry["total_points"] += dv1 + dv2
                else:
                    d_entry["total_games"] += dv1 + dv2

        c_name = (match.court_name or "").strip()
        if c_name:
            c_entry = court_map.setdefault(
                c_name, {"court_name": c_name, "completed": 0, "upcoming": 0, "total": 0}
            )
            c_entry["total"] += 1
            if match.status == "completed":
                c_entry["completed"] += 1
            else:
                c_entry["upcoming"] += 1

        if match.status == "completed" and match.participant1_id and match.participant2_id:
            s1_raw = (match.score1 or "").strip()
            s2_raw = (match.score2 or "").strip()
            combined_lower = f"{s1_raw} {s2_raw}".lower()
            is_wo_ret = ("w/o" in combined_lower) or ("ret" in combined_lower)
            if not is_wo_ret and s1_raw:
                cat_obj = cat_by_id.get(match.category_id)
                kind, v1, v2 = _parse_match_score_by_format(match, cat_obj)
                if kind == "points":
                    target = (
                        getattr(match, "points_to_win", None)
                        or (getattr(cat_obj, "points_to_win", None) if cat_obj else None)
                        or 11
                    )
                    margin = abs(v1 - v2)
                    loser_pts = min(v1, v2)
                    if margin <= 2:
                        comp_thrillers += 1
                    elif loser_pts <= max(3, int(target * 0.35)):
                        comp_dominant += 1
                    else:
                        comp_competitive += 1
                else:
                    loser_games = v2 if match.winner_id == match.participant1_id else v1
                    num_sets_played = sum(
                        1
                        for tok in s1_raw.split(",")
                        if "-" in tok and tok.strip().upper() not in ("W/O", "RET")
                    )
                    if (
                        "(" in s1_raw
                        or num_sets_played >= 3
                        or (num_sets_played > 0 and (loser_games / num_sets_played) >= 5)
                    ):
                        comp_thrillers += 1
                    elif num_sets_played > 0 and (loser_games / num_sets_played) <= 2:
                        comp_dominant += 1
                    else:
                        comp_competitive += 1

            if match.winner_id and match.participant1 and match.participant2:
                s_p1 = match.participant1.manual_seed or match.participant1.seed
                s_p2 = match.participant2.manual_seed or match.participant2.seed
                if s_p1 or s_p2:
                    seeded_matches += 1
                    is_p1_win = match.winner_id == match.participant1_id
                    win_p = match.participant1 if is_p1_win else match.participant2
                    lose_p = match.participant2 if is_p1_win else match.participant1
                    win_seed = s_p1 if is_p1_win else s_p2
                    lose_seed = s_p2 if is_p1_win else s_p1
                    is_upset = False
                    seed_gap = 0
                    if lose_seed and not win_seed:
                        is_upset = True
                        seed_gap = 100 - lose_seed
                    elif lose_seed and win_seed and win_seed > lose_seed:
                        is_upset = True
                        seed_gap = win_seed - lose_seed
                    if is_upset:
                        upset_count += 1
                        cat_obj = cat_by_id.get(match.category_id)
                        win_score = s1_raw if is_p1_win else s2_raw
                        biggest_upsets.append(
                            {
                                "winner_name": win_p.name,
                                "winner_seed": win_seed,
                                "loser_name": lose_p.name,
                                "loser_seed": lose_seed,
                                "score": win_score,
                                "category_name": cat_obj.name if cat_obj else "",
                                "_gap": seed_gap,
                            }
                        )

    division_breakdown = []
    for d in div_stats_map.values():
        d["completion_pct"] = round((d["played"] / d["total"]) * 100, 1) if d["total"] > 0 else 0.0
        division_breakdown.append(d)

    court_utilization = sorted(
        court_map.values(),
        key=lambda c: (-c["total"], -c["completed"], c["court_name"].lower()),
    )
    max_court_total = max((c["total"] for c in court_utilization), default=1)
    for c in court_utilization:
        c["pct_of_max"] = round((c["total"] / max_court_total) * 100, 1)

    comp_total = comp_dominant + comp_competitive + comp_thrillers
    competitiveness = {
        "total": comp_total,
        "dominant": comp_dominant,
        "competitive": comp_competitive,
        "thrillers": comp_thrillers,
        "dominant_pct": round((comp_dominant / comp_total) * 100, 1) if comp_total > 0 else 0.0,
        "competitive_pct": (
            round((comp_competitive / comp_total) * 100, 1) if comp_total > 0 else 0.0
        ),
        "thrillers_pct": round((comp_thrillers / comp_total) * 100, 1) if comp_total > 0 else 0.0,
    }

    biggest_upsets.sort(key=lambda u: u["_gap"], reverse=True)
    clean_upsets = [
        {k: v for k, v in u.items() if k != "_gap"} for u in biggest_upsets[:5]
    ]
    upset_pct = round((upset_count / seeded_matches) * 100, 1) if seeded_matches > 0 else 0.0
    upset_analytics = {
        "seeded_matches": seeded_matches,
        "upset_count": upset_count,
        "upset_pct": upset_pct,
        "favorite_hold_pct": round(100.0 - upset_pct, 1) if seeded_matches > 0 else 0.0,
        "biggest_upsets": clean_upsets,
    }

    perf_analytics = {
        "division_breakdown": division_breakdown,
        "court_utilization": court_utilization,
        "competitiveness": competitiveness,
        "upset_analytics": upset_analytics,
    }

    sorted_categories = sorted(
        tournament.categories,
        key=lambda c: (-len(c.participants), c.id),
    )
    category_match_counts = {
        c.id: compute_category_match_counts(c) for c in tournament.categories
    }

    return render_template(
        "tournament/view.html",
        tournament=tournament,
        sorted_categories=sorted_categories,
        category_match_counts=category_match_counts,
        participants=participants,
        matches=matches,
        rounds=rounds,
        winners_rounds=winners_rounds,
        losers_rounds=losers_rounds,
        grand_finals=grand_finals,
        player_registry=player_registry,
        analytics_player_registry=analytics_player_registry,
        analytics_stage=analytics_stage,
        analytics_cat=analytics_cat,
        searchable_players=searchable_players,
        perf_kpis=perf_kpis,
        perf_analytics=perf_analytics,
        formats=TOURNAMENT_FORMATS,
    )


@tournament_bp.route("/t/<slug>/print")
@tournament_bp.route("/tournaments/<slug>/print")
def print_tournament(slug):
    """Print tournament participants roster or export PDF."""
    tournament = Tournament.query.filter_by(url_slug=slug).first_or_404()
    return redirect(url_for("export.export_participants_pdf", slug=tournament.url_slug))


@tournament_bp.route("/t/<slug>/manage", methods=["GET", "POST"])
@tournament_bp.route("/tournaments/<slug>/manage", methods=["GET", "POST"])
@login_required
def manage_tournament(slug):
    """Manage tournament (add participants, start tournament)"""
    tournament = Tournament.query.filter_by(url_slug=slug).first_or_404()
    check_tournament_ownership(tournament)

    participants = (
        Participant.query.filter_by(tournament_id=tournament.id).order_by(Participant.seed).all()
    )

    if request.method == "POST":
        action = request.form.get("action")

        try:
            if action == "approve_registration":
                reg_ids_str = request.form.get("registration_ids", "").strip()
                reg_id = request.form.get("registration_id", type=int)

                reg_ids = []
                if reg_ids_str:
                    reg_ids = [
                        int(x.strip()) for x in reg_ids_str.split(",") if x.strip().isdigit()
                    ]
                elif reg_id:
                    reg_ids = [reg_id]

                approval_mode = (
                    (request.form.get("approval_mode") or "approve_entry").strip().lower()
                )
                payment_method = (request.form.get("payment_method") or "online").strip().lower()
                if approval_mode == "cash_received":
                    payment_method = "cash"
                elif payment_method not in ("online", "cash", "free"):
                    payment_method = "online"
                custom_tx_id = request.form.get("transaction_id", "").strip()
                if custom_tx_id:
                    import re as _re

                    from app.services.utils.validation import blank_to_none

                    cleaned_tx = (blank_to_none(custom_tx_id) or "").replace(" ", "").upper()
                    if (
                        not cleaned_tx
                        or len(cleaned_tx) < 4
                        or len(cleaned_tx) > 50
                        or not _re.match(r"^[A-Z0-9_-]+$", cleaned_tx)
                    ):
                        flash("Please enter a valid transaction reference ID.", "error")
                        return redirect(url_for("tournament.manage_tournament", slug=slug))
                    custom_tx_id = cleaned_tx
                modal_partner_name = request.form.get("partner_name", "").strip()
                modal_partner_mobile = request.form.get("partner_mobile", "").strip()

                approved_count = 0
                player_display_name = ""

                for rid in reg_ids:
                    reg = db.session.get(Registration, rid)
                    if not reg or reg.status != "pending":
                        continue

                    # Only apply partner fields to categories that actually require a partner on registration
                    cat_accepts_partner = bool(
                        not reg.category
                        or reg.category.requires_partner_registration
                    )
                    if not cat_accepts_partner:
                        reg.partner_name = None
                        reg.partner_mobile = None
                        reg.player2_id = None
                    elif modal_partner_name and cat_accepts_partner:
                        ok_p, clean_pname = validate_partner_name(
                            modal_partner_name,
                            primary_player_name=reg.player.name if reg.player else None,
                            category_name=reg.category.name if reg.category else None,
                            required=False,
                        )
                        if not ok_p:
                            flash(clean_pname, "error")
                            return redirect(url_for("tournament.manage_tournament", slug=slug))
                        reg.partner_name = clean_pname
                        if modal_partner_mobile:
                            ok_mob, clean_pmob = validate_mobile(
                                modal_partner_mobile, required=False
                            )
                            if not ok_mob:
                                flash(clean_pmob, "error")
                                return redirect(url_for("tournament.manage_tournament", slug=slug))
                            reg.partner_mobile = clean_pmob
                        p2 = None
                        if reg.partner_mobile and reg.partner_name:
                            p2 = Player.query.filter(
                                Player.contact_number == reg.partner_mobile,
                                db.func.lower(Player.name) == reg.partner_name.strip().lower(),
                            ).first()
                        if not p2 and reg.partner_name:
                            p2 = Player.query.filter(
                                db.func.lower(Player.name) == reg.partner_name.strip().lower(),
                                db.or_(
                                    Player.contact_number.is_(None),
                                    Player.contact_number == reg.partner_mobile,
                                ),
                            ).first()
                        if not p2:
                            p2 = Player(
                                name=reg.partner_name,
                                contact_number=reg.partner_mobile,
                                gender=reg.player.gender if reg.player else "Male",
                            )
                            db.session.add(p2)
                            db.session.flush()
                        reg.player2_id = p2.id

                    eff_partner_name = reg.partner_name if cat_accepts_partner else None
                    eff_partner_mobile = reg.partner_mobile if cat_accepts_partner else None
                    eff_player2_id = reg.player2_id if cat_accepts_partner else None
                    check_ids = [pid for pid in (reg.player_id, eff_player2_id) if pid]
                    if reg.category_id and check_ids:
                        try:
                            locked_cat = (
                                Category.query.filter_by(id=reg.category_id).with_for_update().first()
                            )
                        except Exception:
                            locked_cat = db.session.get(Category, reg.category_id)
                        existing_part = Participant.query.filter(
                            Participant.tournament_id == tournament.id,
                            Participant.category_id == reg.category_id,
                            db.or_(
                                Participant.player_id.in_(check_ids),
                                Participant.player2_id.in_(check_ids),
                            ),
                        ).first()
                        if existing_part:
                            cat_label = reg.category.name if reg.category else tournament.name
                            p_label = reg.player.name if reg.player else "Player"
                            flash(
                                f"Cannot approve '{p_label}' for '{cat_label}': player or partner is already in this category.",
                                "error",
                            )
                            continue
                        if (
                            locked_cat
                            and locked_cat.max_participants
                            and Participant.query.filter_by(category_id=reg.category_id).count()
                            >= locked_cat.max_participants
                        ):
                            flash(
                                f"Cannot approve entry for '{locked_cat.name}': category has reached maximum capacity.",
                                "error",
                            )
                            continue

                    reg.status = "approved"
                    if approval_mode == "cash_received":
                        reg_p_status = "paid"
                    elif payment_method == "cash":
                        reg_p_status = "free" if (reg.amount_due or 0) == 0 else "pending"
                    elif payment_method == "free":
                        reg_p_status = "free"
                    else:
                        reg_p_status = "paid"
                    reg.payment_status = reg_p_status
                    reg.payment_method = payment_method

                    if custom_tx_id and payment_method == "online":
                        reg.transaction_id = custom_tx_id

                    # Create Participant
                    participant_name = (
                        f"{reg.player.name}{' / ' + eff_partner_name if eff_partner_name else ''}"
                    )
                    if not player_display_name:
                        player_display_name = reg.player.name if reg.player else participant_name

                    participant = Participant(
                        tournament_id=tournament.id,
                        category_id=reg.category_id,
                        name=participant_name,
                        player_id=reg.player_id,
                        player2_id=eff_player2_id,
                        partner_name=eff_partner_name,
                        partner_mobile=eff_partner_mobile,
                        email=reg.player.email or "",
                        mobile=reg.player.contact_number or "",
                        gender=reg.player.gender or "",
                        dob=reg.player.dob,
                        payment_status=reg_p_status,
                        payment_method=payment_method,
                    )
                    db.session.add(participant)
                    approved_count += 1
                    try:
                        from app.services.notification_service import notify_registration_status

                        notify_registration_status(reg, "approved")
                    except Exception:
                        pass

                if approved_count > 0:
                    db.session.commit()
                    status_note = (
                        "Cash received"
                        if approval_mode == "cash_received"
                        else (
                            "Approved — Cash pending at desk"
                            if payment_method == "cash"
                            else "Online payment verified"
                        )
                    )
                    if approved_count == 1:
                        flash(
                            f"Registration for {player_display_name} approved ({status_note}).",
                            "success",
                        )
                    else:
                        flash(
                            f"Approved {approved_count} categories for {player_display_name} ({status_note}).",
                            "success",
                        )
                return redirect(url_for("tournament.manage_tournament", slug=slug) + "#players")

            elif action == "mark_cash_received":
                participant_id = request.form.get("participant_id", type=int)
                participant = (
                    db.session.get(Participant, participant_id) if participant_id else None
                )
                if not participant or participant.tournament_id != tournament.id:
                    flash("Participant not found.", "error")
                    return redirect(url_for("tournament.manage_tournament", slug=slug) + "#players")

                participant.payment_method = "cash"
                participant.payment_status = "paid"

                if participant.player_id:
                    matching_regs = Registration.query.filter_by(
                        tournament_id=tournament.id,
                        category_id=participant.category_id,
                        player_id=participant.player_id,
                        status="approved",
                    ).all()
                    for r in matching_regs:
                        r.payment_method = "cash"
                        r.payment_status = "paid"

                db.session.commit()
                flash(f"Marked cash received for {participant.name}.", "success")
                return redirect(url_for("tournament.manage_tournament", slug=slug) + "#players")

            elif action == "reject_registration":
                reg_ids_str = request.form.get("registration_ids", "").strip()
                reg_id = request.form.get("registration_id", type=int)

                reg_ids = []
                if reg_ids_str:
                    reg_ids = [
                        int(x.strip()) for x in reg_ids_str.split(",") if x.strip().isdigit()
                    ]
                elif reg_id:
                    reg_ids = [reg_id]

                rejected_count = 0
                player_name = ""

                for rid in reg_ids:
                    reg = db.session.get(Registration, rid)
                    if reg and reg.status == "pending":
                        if not player_name and reg.player:
                            player_name = reg.player.name
                        reg.status = "rejected"
                        rejected_count += 1
                        try:
                            from app.services.notification_service import notify_registration_status

                            notify_registration_status(reg, "rejected")
                        except Exception:
                            pass

                if rejected_count > 0:
                    db.session.commit()
                    if rejected_count == 1:
                        flash(f"Registration for {player_name or 'player'} rejected.", "warning")
                    else:
                        flash(
                            f"Rejected {rejected_count} registrations for {player_name or 'player'}.",
                            "warning",
                        )
                return redirect(url_for("tournament.manage_tournament", slug=slug) + "#players")

            elif action == "add_participant":
                participant_name = request.form.get("participant_name", "").strip()
                participant_dob_str = request.form.get("participant_dob", "").strip()
                participant_mobile = request.form.get("participant_mobile", "").strip()
                participant_email = request.form.get("participant_email", "").strip()
                participant_gender = request.form.get("participant_gender", "").strip()
                participant_acad_choice = request.form.get("participant_academy_choice", "").strip()
                participant_other_acad = request.form.get("participant_other_academy_name", "").strip()
                category_id = request.form.get("category_id", type=int)
                manual_seed = request.form.get("manual_seed", type=int)

                partner_name = request.form.get("partner_name", "").strip()
                partner_dob_str = request.form.get("partner_dob", "").strip()
                partner_mobile = request.form.get("partner_mobile", "").strip()
                partner_email = request.form.get("partner_email", "").strip()
                partner_gender = request.form.get("partner_gender", "").strip()
                partner_acad_choice = request.form.get("partner_academy_choice", "").strip()
                partner_other_acad = request.form.get("partner_other_academy_name", "").strip()

                if manual_seed is not None and manual_seed < 1:
                    flash("Seed must be a positive integer (1 or greater).", "error")
                    return redirect(url_for("tournament.manage_tournament", slug=slug))

                from app.services.utils.validation import validate_standardized_player_fields

                ok_p1, p1_std = validate_standardized_player_fields(
                    name=participant_name,
                    mobile=participant_mobile,
                    dob_str=participant_dob_str,
                    gender=participant_gender,
                    academy_choice=participant_acad_choice,
                    other_academy_name=participant_other_acad,
                    field_prefix="Player",
                )
                if not ok_p1:
                    flash(p1_std, "error")
                    return redirect(url_for("tournament.manage_tournament", slug=slug))
                participant_name = p1_std["name"]
                participant_mobile = p1_std["mobile"]
                p1_dob = p1_std["dob"]
                p1_cat = p1_std["age_category"]
                participant_gender = p1_std["gender"]
                p1_academy = p1_std["academy"]

                if participant_email:
                    ok, clean_em = validate_email(participant_email, required=False)
                    if not ok:
                        flash(clean_em, "error")
                        return redirect(url_for("tournament.manage_tournament", slug=slug))
                    participant_email = clean_em

                target_cat = db.session.get(Category, category_id) if category_id else None
                needs_partner = bool(
                    target_cat and getattr(target_cat, "requires_partner_registration", False)
                )

                p2_std = None
                if needs_partner:
                    ok_p2_name, clean_pname = validate_partner_name(
                        partner_name,
                        primary_player_name=participant_name,
                        category_name=target_cat.name if target_cat else None,
                        required=True,
                    )
                    if not ok_p2_name:
                        flash(clean_pname, "error")
                        return redirect(url_for("tournament.manage_tournament", slug=slug))
                    ok_p2, p2_std = validate_standardized_player_fields(
                        name=clean_pname,
                        mobile=partner_mobile,
                        dob_str=partner_dob_str,
                        gender=partner_gender,
                        academy_choice=partner_acad_choice,
                        other_academy_name=partner_other_acad,
                        field_prefix="Partner",
                    )
                    if not ok_p2:
                        flash(p2_std, "error")
                        return redirect(url_for("tournament.manage_tournament", slug=slug))
                    partner_name = p2_std["name"]
                    partner_mobile = p2_std["mobile"]
                    partner_gender = p2_std["gender"]
                else:
                    partner_name = ""
                    partner_mobile = ""
                    partner_email = ""
                    partner_gender = ""

                if partner_email:
                    ok, clean_pem = validate_email(
                        partner_email, required=False, field_name="Partner Email"
                    )
                    if not ok:
                        flash(clean_pem, "error")
                        return redirect(url_for("tournament.manage_tournament", slug=slug))
                    partner_email = clean_pem

                target_category = db.session.get(Category, category_id) if category_id else None
                names = [participant_name]
                added_names = []
                placed_notes = []
                no_bye_warning = False

                for name in names:
                    p1_name = name
                    p2_name = partner_name
                    p1_mobile = participant_mobile
                    p2_mobile = partner_mobile

                    p1_player = Player.query.filter(
                        Player.contact_number == p1_mobile,
                        db.func.lower(Player.name) == p1_name.strip().lower(),
                    ).first()
                    if not p1_player:
                        p1_player = Player.query.filter(
                            db.func.lower(Player.name) == p1_name.strip().lower(),
                            db.or_(
                                Player.contact_number.is_(None),
                                Player.contact_number == p1_mobile,
                            ),
                        ).first()

                    if not p1_player:
                        p1_player = Player(
                            name=p1_name,
                            contact_number=p1_mobile,
                            email=participant_email or None,
                            gender=participant_gender,
                            dob=p1_dob,
                            age_category=p1_cat,
                            academy=p1_academy,
                        )
                        db.session.add(p1_player)
                        db.session.flush()
                    else:
                        p1_player.contact_number = p1_mobile
                        p1_player.dob = p1_dob
                        p1_player.gender = participant_gender
                        p1_player.age_category = p1_cat
                        p1_player.academy = p1_academy
                        if participant_email and not p1_player.email:
                            p1_player.email = participant_email

                    p2_player = None
                    if p2_name and p2_std:
                        p2_dob = p2_std["dob"]
                        p2_cat = p2_std["age_category"]
                        p2_gender = p2_std["gender"]
                        p2_academy = p2_std["academy"]

                        p2_player = Player.query.filter(
                            Player.contact_number == p2_mobile,
                            db.func.lower(Player.name) == p2_name.strip().lower(),
                        ).first()
                        if not p2_player:
                            p2_player = Player.query.filter(
                                db.func.lower(Player.name) == p2_name.strip().lower(),
                                db.or_(
                                    Player.contact_number.is_(None),
                                    Player.contact_number == p2_mobile,
                                ),
                            ).first()

                        if not p2_player:
                            p2_player = Player(
                                name=p2_name,
                                contact_number=p2_mobile,
                                email=partner_email or None,
                                gender=p2_gender,
                                dob=p2_dob,
                                age_category=p2_cat,
                                academy=p2_academy,
                            )
                            db.session.add(p2_player)
                            db.session.flush()
                        else:
                            p2_player.contact_number = p2_mobile
                            p2_player.dob = p2_dob
                            p2_player.gender = p2_gender
                            p2_player.age_category = p2_cat
                            p2_player.academy = p2_academy
                            if partner_email and not p2_player.email:
                                p2_player.email = partner_email

                    dup_player_ids = [p1_player.id] + ([p2_player.id] if p2_player else [])
                    dup_participant = Participant.query.filter(
                        Participant.tournament_id == tournament.id,
                        Participant.category_id == category_id,
                        db.or_(
                            Participant.player_id.in_(dup_player_ids),
                            Participant.player2_id.in_(dup_player_ids),
                        ),
                    ).first()
                    if dup_participant:
                        cat_label = target_category.name if target_category else tournament.name
                        flash(
                            f"The player has already registered for '{cat_label}' ({p1_name}). Duplicate entry is not allowed.",
                            "error",
                        )
                        continue

                    display_name = f"{p1_name} / {p2_name}" if p2_name else p1_name
                    late_payment_method = (
                        request.form.get("payment_method", "online").strip().lower()
                    )
                    if late_payment_method == "cash_pending":
                        stored_pm = "cash"
                        stored_ps = "pending"
                    elif late_payment_method == "cash":
                        stored_pm = "cash"
                        stored_ps = "paid"
                    elif late_payment_method == "free":
                        stored_pm = "free"
                        stored_ps = "free"
                    else:
                        stored_pm = "online"
                        stored_ps = "paid"
                    participant = Participant(
                        tournament_id=tournament.id,
                        category_id=category_id,
                        player_id=p1_player.id,
                        player2_id=p2_player.id if p2_player else None,
                        name=display_name,
                        email=participant_email if len(names) == 1 else "",
                        mobile=p1_mobile if len(names) == 1 else "",
                        gender=participant_gender,
                        dob=p1_dob,
                        partner_name=p2_name if p2_name else None,
                        partner_mobile=p2_mobile if p2_mobile else None,
                        manual_seed=manual_seed if len(names) == 1 else None,
                        payment_status=stored_ps,
                        payment_method=stored_pm,
                    )
                    db.session.add(participant)
                    db.session.flush()
                    added_names.append(display_name)

                    if target_category:
                        if target_category.format in ("round_robin", "doubles_round_robin"):
                            from app.services.format_engine.round_robin.logic import (
                                place_late_entrant_in_round_robin_group,
                            )

                            rr_placed, rr_group = place_late_entrant_in_round_robin_group(
                                target_category, participant
                            )
                            if rr_placed:
                                grp_label = rr_group.name if rr_group else "Round Robin pool"
                                placed_notes.append(f"{display_name} -> {grp_label}")
                        else:
                            from app.services.format_engine.single_elimination.logic import (
                                place_late_entrant_in_bye_slot,
                            )

                            placed, bye_res = place_late_entrant_in_bye_slot(
                                target_category.id, participant
                            )
                            if placed:
                                slot_label = getattr(bye_res, "_filled_slot_label", "BYE")
                                slot_note = (
                                    "placed in D. slot" if slot_label == "D." else "replaced BYE"
                                )
                                placed_notes.append(
                                    f"{display_name} -> Round 1 Match #{bye_res.match_number} ({slot_note})"
                                )
                            elif bye_res == "no_bye":
                                no_bye_warning = True

                db.session.commit()

                if added_names:
                    msg = f"Added participant(s): {', '.join(added_names)}"
                    if placed_notes:
                        msg += f" | Placed into draw: {'; '.join(placed_notes)}"
                    flash(msg, "success")
                if no_bye_warning:
                    flash(
                        "Draw already exists with no remaining eligible Round 1 BYE slots; "
                        "late entrant was added to the roster only.",
                        "warning",
                    )
                return redirect(url_for("tournament.manage_tournament", slug=slug) + "#players")

            elif action == "delete_participant":
                participant_id = request.form.get("participant_id", type=int)
                participant = db.session.get(Participant, participant_id)
                if participant:
                    reason = request.form.get("audit_reason")
                    explanation = request.form.get("audit_explanation", "")
                    if not reason:
                        flash(
                            "Audit validation failed: Reason required to delete a participant.",
                            "error",
                        )
                        return redirect(
                            url_for("tournament.manage_tournament", slug=slug) + "#players"
                        )

                    log_audit(
                        action_type="delete_participant",
                        target_id=participant.id,
                        target_name=participant.name,
                        reason=reason,
                        explanation=explanation,
                    )
                    from app.web.controllers.tournament.registration import (
                        cancel_registrations_for_participant,
                    )

                    cancel_registrations_for_participant(participant)
                    db.session.delete(participant)
                    db.session.commit()
                    flash(f"Removed participant: {participant.name}", "info")
                return redirect(url_for("tournament.manage_tournament", slug=slug) + "#players")

            elif action in ["update_participant_partner", "update_registration_partner"]:
                participant_id = request.form.get("participant_id", type=int)
                registration_id = request.form.get("registration_id", type=int)
                partner_name = request.form.get("partner_name", "").strip()
                partner_mobile = request.form.get("partner_mobile", "").strip()

                if registration_id and not participant_id:
                    reg = db.session.get(Registration, registration_id)
                    if not reg or reg.tournament_id != tournament.id:
                        flash("Registration not found.", "error")
                        return redirect(url_for("tournament.manage_tournament", slug=slug))

                    p1_name = reg.player.name if reg.player else "Player"
                    target_cat = reg.category
                    is_doubles = target_cat and (
                        getattr(target_cat, "is_doubles", False)
                        or "doubles" in (target_cat.name or "").lower()
                        or (target_cat.format and "doubles" in target_cat.format.lower())
                    )
                    needs_partner = bool(
                        target_cat
                        and getattr(target_cat, "requires_partner_registration", is_doubles)
                    )

                    if partner_name:
                        ok, clean_pname = validate_partner_name(
                            partner_name,
                            primary_player_name=p1_name,
                            category_name=target_cat.name if target_cat else None,
                            required=needs_partner,
                        )
                        if not ok:
                            flash(clean_pname, "error")
                            return redirect(url_for("tournament.manage_tournament", slug=slug))
                        partner_name = clean_pname
                    elif needs_partner:
                        flash(
                            f"Doubles partner full name is required for {target_cat.name if target_cat else 'Doubles'}.",
                            "error",
                        )
                        return redirect(url_for("tournament.manage_tournament", slug=slug))

                    if partner_mobile:
                        ok, clean_pmob = validate_mobile(
                            partner_mobile, required=False, field_name="Partner Mobile"
                        )
                        if not ok:
                            flash(clean_pmob, "error")
                            return redirect(url_for("tournament.manage_tournament", slug=slug))
                        partner_mobile = clean_pmob

                    p2_player = None
                    if partner_name:
                        if partner_mobile:
                            p2_player = Player.query.filter(
                                Player.contact_number == partner_mobile,
                                db.func.lower(Player.name) == partner_name.strip().lower(),
                            ).first()
                        if not p2_player:
                            p2_player = Player.query.filter(
                                db.func.lower(Player.name) == partner_name.strip().lower(),
                                db.or_(
                                    Player.contact_number.is_(None),
                                    Player.contact_number == (partner_mobile or None),
                                ),
                            ).first()
                        if not p2_player:
                            p2_player = Player(
                                name=partner_name,
                                contact_number=partner_mobile or None,
                                gender=reg.player.gender if reg.player else "Male",
                            )
                            db.session.add(p2_player)
                            db.session.flush()

                    reg.partner_name = partner_name or None
                    reg.partner_mobile = partner_mobile or None
                    reg.player2_id = p2_player.id if p2_player else None
                    db.session.commit()
                    if partner_name:
                        flash(
                            f"Updated doubles partner for {p1_name} to {partner_name}.",
                            "success",
                        )
                    else:
                        flash(f"Removed doubles partner for {p1_name}.", "info")
                    return redirect(url_for("tournament.manage_tournament", slug=slug))

                participant = db.session.get(Participant, participant_id)
                if not participant or participant.tournament_id != tournament.id:
                    flash("Participant not found.", "error")
                    return redirect(url_for("tournament.manage_tournament", slug=slug) + "#players")

                # Determine primary player's name
                if participant.player and participant.player.name:
                    p1_name = participant.player.name
                elif "/" in (participant.name or ""):
                    p1_name = participant.name.split("/")[0].strip()
                else:
                    p1_name = participant.name or "Player"

                if partner_name:
                    ok, clean_pname = validate_partner_name(
                        partner_name,
                        primary_player_name=p1_name,
                        category_name=participant.category.name if participant.category else None,
                        required=False,
                    )
                    if not ok:
                        flash(clean_pname, "error")
                        return redirect(
                            url_for("tournament.manage_tournament", slug=slug) + "#players"
                        )
                    partner_name = clean_pname

                if partner_mobile:
                    ok, clean_pmob = validate_mobile(
                        partner_mobile, required=False, field_name="Partner Mobile"
                    )
                    if not ok:
                        flash(clean_pmob, "error")
                        return redirect(
                            url_for("tournament.manage_tournament", slug=slug) + "#players"
                        )
                    partner_mobile = clean_pmob

                p2_player = None
                if partner_name:
                    if partner_mobile:
                        p2_player = Player.query.filter(
                            Player.contact_number == partner_mobile,
                            db.func.lower(Player.name) == partner_name.strip().lower(),
                        ).first()
                    if not p2_player:
                        p2_player = Player.query.filter(
                            db.func.lower(Player.name) == partner_name.strip().lower(),
                            db.or_(
                                Player.contact_number.is_(None),
                                Player.contact_number == (partner_mobile or None),
                            ),
                        ).first()
                    if not p2_player:
                        p2_player = Player(
                            name=partner_name,
                            contact_number=partner_mobile or None,
                            gender=participant.gender or "Male",
                        )
                        db.session.add(p2_player)
                        db.session.flush()

                participant.player2_id = p2_player.id if p2_player else None
                participant.partner_name = partner_name or None
                participant.partner_mobile = partner_mobile or None
                participant.name = f"{p1_name} / {partner_name}" if partner_name else p1_name

                # Sync corresponding registration if one exists
                if participant.player_id and participant.category_id:
                    reg = Registration.query.filter_by(
                        tournament_id=tournament.id,
                        category_id=participant.category_id,
                        player_id=participant.player_id,
                    ).first()
                    if reg:
                        reg.partner_name = partner_name or None
                        reg.partner_mobile = partner_mobile or None
                        reg.player2_id = p2_player.id if p2_player else None

                db.session.commit()
                if partner_name:
                    flash(
                        f"Updated doubles partner for {p1_name} to {partner_name}.",
                        "success",
                    )
                else:
                    flash(f"Removed doubles partner for {p1_name}.", "info")
                return redirect(url_for("tournament.manage_tournament", slug=slug) + "#players")

            elif action == "open_registration":
                tournament.status = "registration"
                tournament.registration_status = "OPEN"

                reg_closes_str = request.form.get("registration_closes_at")
                if reg_closes_str:
                    local_dt = parse_datetime_safe(reg_closes_str)
                    if local_dt:
                        tz_offset = request.form.get("tz_offset", type=int)
                        tournament.registration_closes_at = (
                            local_dt + timedelta(minutes=tz_offset)
                            if tz_offset is not None
                            else local_dt
                        )

                db.session.commit()
                flash("Tournament registration is now open!", "success")
                return redirect(url_for("tournament.manage_tournament", slug=slug))

            elif action == "close_registration":
                tournament.status = "setup"
                tournament.registration_status = "CLOSED"
                db.session.commit()
                flash("Tournament registration is now closed. Status returned to setup.", "info")
                return redirect(url_for("tournament.manage_tournament", slug=slug))

            elif action == "extend_registration_deadline":
                reg_closes_str = request.form.get("registration_closes_at", "").strip()
                new_closes_at = parse_datetime_safe(reg_closes_str) if reg_closes_str else None
                if not new_closes_at:
                    flash("Please select a valid new registration deadline.", "error")
                    return redirect(
                        url_for("tournament.manage_tournament", slug=slug) + "#settings"
                    )

                tz_offset = request.form.get("tz_offset", type=int)
                if tz_offset is not None:
                    new_closes_at = new_closes_at + timedelta(minutes=tz_offset)

                tournament.registration_closes_at = new_closes_at
                tournament.registration_status = "OPEN"
                if tournament.status == "setup":
                    tournament.status = "registration"
                db.session.commit()

                from app.services.utils.time_utils import format_datetime_ist

                flash(
                    f"Registration deadline extended to {format_datetime_ist(new_closes_at, '%d %b %Y, %H:%M IST')}.",
                    "success",
                )
                return redirect(url_for("tournament.manage_tournament", slug=slug) + "#settings")

            elif action == "generate_selected_brackets":
                raw_ids = request.form.getlist("category_ids")
                selected_ids = {int(cid) for cid in raw_ids if str(cid).isdigit()}
                setup_cats = [
                    c
                    for c in tournament.categories
                    if c.status == "setup" and len(c.participants or []) >= 2
                ]
                targets = (
                    [c for c in setup_cats if c.id in selected_ids]
                    if selected_ids
                    else setup_cats
                )
                if not targets:
                    flash("No eligible setup categories with at least 2 entrants selected.", "warning")
                    return redirect(url_for("tournament.manage_tournament", slug=slug))

                if tournament.status in ("setup", "registration"):
                    tournament.status = "in_progress"
                    tournament.registration_status = "CLOSED"
                    tournament.started_at = now_utc()
                    db.session.commit()

                from app.web.controllers.category import start_single_category

                generated_names = []
                for cat in targets:
                    try:
                        start_single_category(cat, tournament)
                        generated_names.append(cat.name)
                    except Exception as exc:
                        flash(f"Could not generate '{cat.name}': {exc}", "warning")

                if generated_names:
                    flash(
                        f"Generated live brackets for {len(generated_names)} category(ies): {', '.join(generated_names)}.",
                        "success",
                    )
                return redirect(url_for("tournament.manage_tournament", slug=slug))

            elif action == "start_tournament":
                if tournament.status not in ["setup", "registration"]:
                    flash("Tournament is already started.", "warning")
                    return redirect(url_for("tournament.manage_tournament", slug=slug))

                from app.services.utils.scheduler import auto_schedule_tournament

                if tournament.has_categories:
                    tournament.status = "in_progress"
                    tournament.registration_status = "CLOSED"
                    tournament.started_at = now_utc()
                    db.session.commit()

                    from app.web.controllers.category import start_single_category

                    for cat in tournament.categories:
                        if cat.status == "setup":
                            start_single_category(cat, tournament)

                    from app.services.scheduling.progression import (
                        should_auto_schedule_order_of_play,
                    )

                    if should_auto_schedule_order_of_play(tournament):
                        sched_result = auto_schedule_tournament(tournament.id)
                        num_sched = (
                            sched_result.get("scheduled", 0)
                            if isinstance(sched_result, dict)
                            else 0
                        )
                        flash(
                            f"Tournament started! Brackets generated and Order of Play automatically scheduled ({num_sched} matches assigned to courts).",
                            "success",
                        )
                    else:
                        flash(
                            "Tournament started! Brackets generated. Order of Play is off by default — generate it anytime from the Order of Play page.",
                            "success",
                        )
                    return redirect(url_for("tournament.manage_tournament", slug=slug))
                else:
                    # Legacy tournament without categories
                    if tournament.format == "single_elimination":
                        fmt = get_format(tournament.format)
                        if fmt:
                            matches_data = fmt.generate(tournament, participants)
                        else:
                            matches_data = []

                        # Create match records
                        for match_data in matches_data:
                            match = Match(**match_data, tournament_id=tournament.id)
                            db.session.add(match)

                        tournament.status = "in_progress"
                        tournament.registration_status = "CLOSED"
                        tournament.started_at = now_utc()
                        db.session.commit()

                        from app.services.scheduling.progression import (
                            should_auto_schedule_order_of_play,
                        )

                        if should_auto_schedule_order_of_play(tournament):
                            sched_result = auto_schedule_tournament(tournament.id)
                            num_sched = (
                                sched_result.get("scheduled", 0)
                                if isinstance(sched_result, dict)
                                else 0
                            )
                            flash(
                                f"Tournament started! Bracket generated and Order of Play automatically scheduled ({num_sched} matches assigned to courts).",
                                "success",
                            )
                        else:
                            flash(
                                "Tournament started! Bracket generated. Order of Play is off by default — generate it anytime from the Order of Play page.",
                                "success",
                            )
                        return redirect(url_for("tournament.manage_tournament", slug=slug))
                    else:
                        flash(
                            f'Format "{tournament.format}" is not yet implemented. Coming soon!',
                            "warning",
                        )

            elif action == "reset_tournament":
                if tournament.status in ["in_progress", "completed"]:
                    reason = request.form.get("audit_reason")
                    explanation = request.form.get("audit_explanation", "")
                    if not reason:
                        flash(
                            "Audit validation failed: Reason required to reset a tournament.",
                            "error",
                        )
                        return redirect(url_for("tournament.manage_tournament", slug=slug))
                    if len(explanation.strip()) < 20:
                        flash(
                            "Audit validation failed: A detailed explanation (minimum 20 characters) is required for high-risk actions.",
                            "error",
                        )
                        return redirect(url_for("tournament.manage_tournament", slug=slug))

                    log_audit(
                        action_type="reset_tournament",
                        target_id=tournament.id,
                        target_name=f"Tournament Bracket: {tournament.name}",
                        reason=reason,
                        explanation=explanation,
                    )

                    # Delete matches
                    Match.query.filter_by(tournament_id=tournament.id).delete()

                    # Reset participants stats
                    for p in participants:
                        p.final_rank = None

                    tournament.status = "setup"
                    tournament.started_at = None
                    tournament.completed_at = None

                    db.session.commit()
                    flash(
                        "Tournament bracket stopped and reset! You can now edit settings and add/remove players.",
                        "success",
                    )
                    return redirect(url_for("tournament.manage_tournament", slug=slug))
                else:
                    flash("Tournament is already in setup status.", "warning")
                    return redirect(url_for("tournament.manage_tournament", slug=slug))

            elif action == "update_schedule_settings":
                start_date_str = request.form.get("start_date", "").strip()
                end_date_str = request.form.get("end_date", "").strip()
                duration_days = request.form.get("duration_days", type=int)
                if start_date_str and duration_days and duration_days >= 1 and not end_date_str:
                    s_dt = parse_date_safe(start_date_str)
                    if s_dt:
                        end_date_str = (s_dt + timedelta(days=duration_days - 1)).strftime(
                            "%Y-%m-%d"
                        )
                if start_date_str or end_date_str:
                    parsed_start = parse_date_safe(start_date_str) or tournament.start_date
                    parsed_end = parse_date_safe(end_date_str) or tournament.end_date
                    ok, date_err = validate_tournament_dates(parsed_start, parsed_end)
                    if not ok:
                        flash(date_err, "error")
                        return redirect(
                            url_for("tournament.manage_tournament", slug=slug) + "#schedule"
                        )
                    tournament.start_date = parsed_start
                    tournament.end_date = parsed_end

                num_courts_val = request.form.get("num_courts", type=int, default=1)
                resolved_num_courts = max(1, num_courts_val) if num_courts_val else 1
                tournament.num_courts = resolved_num_courts
                tournament.court_names = request.form.get("court_names", "").strip()

                avg_dur = request.form.get("avg_match_duration", type=int, default=60)
                resolved_avg_dur = max(15, min(360, avg_dur if avg_dur else 60))
                tournament.avg_match_duration = resolved_avg_dur

                court_operating_start = request.form.get("court_operating_start", "08:00").strip()
                court_operating_end = request.form.get("court_operating_end", "20:00").strip()
                ok, hours_err = validate_operating_hours(
                    court_operating_start,
                    court_operating_end,
                    resolved_num_courts,
                    resolved_avg_dur,
                )
                if not ok:
                    flash(hours_err, "error")
                    return redirect(
                        url_for("tournament.manage_tournament", slug=slug) + "#schedule"
                    )
                tournament.court_operating_start = court_operating_start
                tournament.court_operating_end = court_operating_end

                buffer_mins = request.form.get("court_buffer_minutes", type=int, default=10)
                tournament.court_buffer_minutes = max(
                    0, min(120, buffer_mins if buffer_mins is not None else 10)
                )

                min_rest_str = request.form.get("min_rest_minutes")
                if min_rest_str and min_rest_str.strip() != "":
                    try:
                        tournament.min_rest_minutes = max(0, min(240, int(min_rest_str)))
                    except ValueError:
                        tournament.min_rest_minutes = 0
                else:
                    tournament.min_rest_minutes = 0

                max_matches_str = request.form.get("max_matches_per_player_day")
                if max_matches_str and max_matches_str.strip() != "":
                    try:
                        tournament.max_matches_per_player_day = max(
                            1, min(20, int(max_matches_str))
                        )
                    except ValueError:
                        tournament.max_matches_per_player_day = None
                else:
                    tournament.max_matches_per_player_day = None

                # Parse dynamic daily operating hours
                daily_dict = {}
                raw_json = request.form.get("daily_operating_hours")
                if raw_json:
                    try:
                        daily_dict = json.loads(raw_json)
                    except Exception:
                        daily_dict = {}

                for k, v in request.form.items():
                    if k.startswith("daily_start_"):
                        d_key = k[len("daily_start_") :]
                        if d_key not in daily_dict:
                            daily_dict[d_key] = {}
                        daily_dict[d_key]["start"] = v
                    elif k.startswith("daily_end_"):
                        d_key = k[len("daily_end_") :]
                        if d_key not in daily_dict:
                            daily_dict[d_key] = {}
                        daily_dict[d_key]["end"] = v

                if tournament.start_date and tournament.end_date:
                    num_days = (tournament.end_date - tournament.start_date).days + 1
                    valid_range = {
                        (tournament.start_date + timedelta(days=i)).strftime("%Y-%m-%d")
                        for i in range(num_days)
                    }
                    daily_dict = {dk: dv for dk, dv in daily_dict.items() if dk in valid_range}

                tournament.daily_operating_hours = json.dumps(daily_dict) if daily_dict else None

                raw_mode = request.form.get("order_of_play_mode", "").strip().lower()
                if raw_mode in ("order_of_play", "manual", "dynamic"):
                    tournament.order_of_play_mode = raw_mode

                db.session.commit()

                # If tournament is already started and Order of Play is enabled, recalculate with new hours
                from app.services.scheduling.progression import should_auto_schedule_order_of_play

                if tournament.status == "in_progress" and should_auto_schedule_order_of_play(
                    tournament
                ):
                    from app.services.utils.scheduler import auto_schedule_tournament

                    auto_schedule_tournament(tournament.id)

                flash(
                    "Tournament dates, courts, and operating hours updated successfully!", "success"
                )
                return redirect(url_for("tournament.manage_tournament", slug=slug))

            elif action in ["update_description", "update_details"]:
                tournament.description = sanitize_rich_html(request.form.get("description", ""))

                if "game_info" in request.form:
                    tournament.game_info = request.form.get("game_info", "").strip() or None

                if "creator_name" in request.form:
                    new_creator = request.form.get("creator_name", "").strip()
                    if new_creator:
                        tournament.creator_name = new_creator[:100]

                if "academy_id" in request.form:
                    raw_acad_id = request.form.get("academy_id", "").strip()
                    if raw_acad_id:
                        linked_acad = _resolve_academy_context(raw_acad_id, get_current_user())
                        if linked_acad:
                            tournament.academy_id = linked_acad.id
                            tournament.is_internal = request.form.get("is_internal") == "on"
                    else:
                        tournament.academy_id = None
                        tournament.is_internal = False

                if "name" in request.form:
                    raw_t_name = request.form.get("name", "").strip()
                    if raw_t_name:
                        ok_tn, clean_t_name = validate_name(
                            raw_t_name, field_name="Tournament Name"
                        )
                        if not ok_tn:
                            flash(clean_t_name, "error")
                            return redirect(
                                url_for("tournament.manage_tournament", slug=slug) + "#settings"
                            )
                        tournament.name = clean_t_name

                if "logo" in request.files:
                    logo_file = request.files.get("logo")
                    if logo_file and logo_file.filename:
                        from app.services.utils.uploads import save_uploaded_logo

                        try:
                            new_logo_url = save_uploaded_logo(
                                logo_file, subfolder="tournaments/logos"
                            )
                            if new_logo_url:
                                tournament.logo_url = new_logo_url
                        except ValueError as e:
                            flash(str(e), "warning")

                if "is_published_present" in request.form:
                    tournament.is_published = request.form.get("is_published") == "on"

                if "registration_status" in request.form:
                    reg_st = request.form.get("registration_status", "").strip().upper()
                    if reg_st in ("DRAFT", "UPCOMING", "OPEN", "CLOSED"):
                        tournament.registration_status = reg_st

                tz_offset = request.form.get("tz_offset", type=int)
                if "registration_opens_at" in request.form:
                    raw_opens = request.form.get("registration_opens_at", "").strip()
                    if raw_opens:
                        opens_dt = parse_datetime_safe(raw_opens)
                        if opens_dt:
                            if tz_offset is not None:
                                opens_dt = opens_dt + timedelta(minutes=tz_offset)
                            tournament.registration_opens_at = opens_dt
                    else:
                        tournament.registration_opens_at = None

                if "registration_closes_at" in request.form:
                    raw_closes = request.form.get("registration_closes_at", "").strip()
                    if raw_closes:
                        closes_dt = parse_datetime_safe(raw_closes)
                        if closes_dt:
                            if tz_offset is not None:
                                closes_dt = closes_dt + timedelta(minutes=tz_offset)
                            tournament.registration_closes_at = closes_dt
                    else:
                        tournament.registration_closes_at = None

                if "payment_upi_id" in request.form:
                    upi_val = request.form.get("payment_upi_id", "").strip()
                    if upi_val:
                        ok, clean_upi = validate_upi_id(upi_val, required=False)
                        if not ok:
                            flash(clean_upi, "error")
                            return redirect(
                                url_for("tournament.manage_tournament", slug=slug) + "#settings"
                            )
                        tournament.payment_upi_id = clean_upi
                    else:
                        tournament.payment_upi_id = None

                db.session.commit()
                flash("Tournament description and details updated successfully!", "success")
                return redirect(url_for("tournament.manage_tournament", slug=slug) + "#settings")

            elif action == "finish_tournament":
                tournament.status = "completed"
                tournament.completed_at = now_utc()
                db.session.commit()

                flash("Tournament completed! 🏆", "success")
                return redirect(url_for("tournament.manage_tournament", slug=slug))

            elif action == "add_staff":
                from app.services.tournament_service import add_or_update_tournament_staff

                _, msg, cat = add_or_update_tournament_staff(
                    tournament.id,
                    request.form.get("staff_identifier", ""),
                    request.form.get("role", "official").strip(),
                    request.form.get("assigned_court", "").strip() or None,
                )
                flash(msg, cat)
                return redirect(url_for("tournament.manage_tournament", slug=slug))

            elif action == "generate_court_pin":
                from app.services.tournament_service import generate_court_pin

                _, msg = generate_court_pin(
                    tournament.id,
                    role=request.form.get("role", "official").strip(),
                    assigned_court=request.form.get("assigned_court", "").strip() or None,
                    hours_valid=request.form.get("hours_valid", 24, type=int),
                )
                flash(msg, "success")
                return redirect(url_for("tournament.manage_tournament", slug=slug))

            elif action == "remove_staff":
                from app.services.tournament_service import remove_tournament_staff

                if remove_tournament_staff(tournament.id, request.form.get("staff_id", type=int)):
                    flash("Staff / PIN access removed successfully.", "info")
                return redirect(url_for("tournament.manage_tournament", slug=slug))

            elif action == "add_tournament_expense":
                from app.services.tournament_service import create_tournament_expense

                _, msg, cat = create_tournament_expense(
                    tournament.id,
                    title=request.form.get("title", ""),
                    category=request.form.get("category", "other"),
                    amount_raw=request.form.get("amount", "0"),
                    payment_method=request.form.get("payment_method", "cash"),
                    reference_number=request.form.get("reference_number"),
                    notes=request.form.get("notes"),
                    incurred_date_str=request.form.get("incurred_date", ""),
                )
                flash(msg, cat)
                return redirect(url_for("tournament.manage_tournament", slug=slug) + "#analytics")

            elif action == "delete_tournament_expense":
                from app.services.tournament_service import delete_tournament_expense

                title = delete_tournament_expense(
                    tournament.id, request.form.get("expense_id", type=int)
                )
                if title:
                    flash(f"Deleted expense '{title}'.", "info")
                return redirect(url_for("tournament.manage_tournament", slug=slug) + "#analytics")

            elif action == "add_tournament_sponsor":
                from app.services.tournament_service import create_tournament_sponsor

                _, msg, cat = create_tournament_sponsor(
                    tournament.id,
                    name=request.form.get("name", ""),
                    tier=request.form.get("tier", "Co-Sponsor"),
                    amount_raw=request.form.get("amount", "0"),
                    status=request.form.get("status", "received"),
                    payment_method=request.form.get("payment_method", "bank_transfer"),
                    contact_person=request.form.get("contact_person"),
                    contact_phone=request.form.get("contact_phone"),
                    deliverables=request.form.get("deliverables"),
                )
                flash(msg, cat)
                return redirect(url_for("tournament.manage_tournament", slug=slug) + "#analytics")

            elif action == "toggle_sponsor_status":
                from app.services.tournament_service import toggle_tournament_sponsor

                res = toggle_tournament_sponsor(
                    tournament.id, request.form.get("sponsor_id", type=int)
                )
                if res:
                    flash(f"Updated '{res[0]}' status to {res[1].title()}.", "success")
                return redirect(url_for("tournament.manage_tournament", slug=slug) + "#analytics")

            elif action == "delete_tournament_sponsor":
                from app.services.tournament_service import delete_tournament_sponsor

                name = delete_tournament_sponsor(
                    tournament.id, request.form.get("sponsor_id", type=int)
                )
                if name:
                    flash(f"Removed sponsor '{name}'.", "info")
                return redirect(url_for("tournament.manage_tournament", slug=slug) + "#analytics")
        except Exception as e:
            db.session.rollback()
            flash(f"Failed to perform action: {str(e)}", "error")
            return redirect(url_for("tournament.manage_tournament", slug=slug))

    # Calculate total unique players and group enrolled entries by player
    enrolled_players_grouped = []
    player_group_index = {}
    player_id_alias = {}

    for participant in participants:
        p_name = (
            participant.player.name
            if (participant.player and participant.player.name)
            else (
                participant.name.split("/")[0].strip()
                if "/" in (participant.name or "")
                else (participant.name or "")
            )
        )
        raw_email = (participant.email or "").strip()
        raw_gender = (
            (participant.player.gender if participant.player and participant.player.gender else participant.gender)
            or ""
        ).strip()
        norm_name = p_name.strip().lower()
        name_key = ("name", norm_name, raw_email.lower())

        grp = None
        if participant.player_id and participant.player_id in player_id_alias:
            grp = player_id_alias[participant.player_id]
        elif name_key in player_group_index:
            grp = player_group_index[name_key]

        if grp is None:
            grp = {
                "display_name": p_name or participant.name,
                "gender": raw_gender or None,
                "email": raw_email or None,
                "entries": [],
                "payment_methods": [],
                "has_editable_entry": False,
            }
            enrolled_players_grouped.append(grp)
            player_group_index[name_key] = grp
            if participant.player_id:
                player_id_alias[participant.player_id] = grp
        else:
            if not grp["gender"] and raw_gender:
                grp["gender"] = raw_gender
            if not grp["email"] and raw_email:
                grp["email"] = raw_email
            if participant.player_id:
                player_id_alias[participant.player_id] = grp

        if participant.category:
            is_doubles = bool(participant.category.is_doubles)
        else:
            is_doubles = bool(participant.partner_name or (" / " in (participant.name or "")))
        p2_display = (
            (
                participant.partner_name
                or (
                    participant.name.split("/")[1].strip()
                    if "/" in (participant.name or "")
                    else ""
                )
            )
            if is_doubles
            else ""
        )
        can_delete = bool(
            (not tournament.has_categories and tournament.status in ("setup", "registration"))
            or (
                tournament.has_categories
                and participant.category
                and participant.category.status in ("setup", "registration")
            )
        )
        if can_delete:
            grp["has_editable_entry"] = True

        pm = participant.payment_method or ""
        if pm and pm not in grp["payment_methods"]:
            grp["payment_methods"].append(pm)

        grp["entries"].append(
            {
                "participant": participant,
                "category": participant.category,
                "is_doubles": is_doubles,
                "p1_display": p_name,
                "p2_display": p2_display,
                "payment_method": pm,
                "can_delete": can_delete,
            }
        )

    enrolled_players_grouped.sort(key=lambda g: (g.get("display_name") or "").strip().lower())
    total_players = len(enrolled_players_grouped)

    parsed_daily_hours = {}
    if tournament.daily_operating_hours:
        try:
            parsed_daily_hours = json.loads(tournament.daily_operating_hours)
        except Exception:
            parsed_daily_hours = {}

    pending_registrations = (
        Registration.query.filter_by(tournament_id=tournament.id, status="pending")
        .order_by(Registration.created_at.asc())
        .all()
    )

    grouped_pending = []
    seen_groups = {}
    for reg in pending_registrations:
        group_key = (
            reg.player_id,
            reg.transaction_id.strip() if reg.transaction_id else (reg.payment_method or "pending"),
        )
        p_name = reg.partner_name or (reg.player2.name if reg.player2 else None)
        if group_key not in seen_groups:
            group_item = {
                "player": reg.player,
                "player_id": reg.player_id,
                "partner_name": p_name,
                "transaction_id": reg.transaction_id,
                "payment_method": reg.payment_method or "online",
                "contact_number": reg.player.contact_number if reg.player else "",
                "created_at": reg.created_at,
                "registrations": [reg],
                "total_amount_due": float(reg.amount_due or 0.0),
                "reg_ids": [reg.id],
            }
            seen_groups[group_key] = group_item
            grouped_pending.append(group_item)
        else:
            seen_groups[group_key]["registrations"].append(reg)
            seen_groups[group_key]["total_amount_due"] += float(reg.amount_due or 0.0)
            seen_groups[group_key]["reg_ids"].append(reg.id)
            if not seen_groups[group_key]["partner_name"] and p_name:
                seen_groups[group_key]["partner_name"] = p_name

    for g in grouped_pending:
        g["reg_ids_csv"] = ",".join(str(i) for i in g["reg_ids"])
        g["categories_display"] = " & ".join(
            r.category.name for r in g["registrations"] if r.category
        )
        pl = g.get("player")
        disp_name = pl.name if pl else "Guest"
        if pl and pl.user_id:
            usr = db.session.get(User, pl.user_id)
            if usr and usr.full_name and (not pl.name or pl.name == usr.username):
                disp_name = usr.full_name
        g["display_name"] = disp_name
    staff_members = TournamentStaff.query.filter_by(tournament_id=tournament.id).all()
    import_batches = (
        ParticipantImportBatch.query.filter_by(tournament_id=tournament.id)
        .order_by(ParticipantImportBatch.created_at.desc())
        .all()
    )
    active_batch_id = request.args.get("batch_id", type=int)
    active_batch = (
        db.session.get(ParticipantImportBatch, active_batch_id) if active_batch_id else None
    )
    active_batch_errors = []
    if active_batch and active_batch.error_data:
        try:
            active_batch_errors = json.loads(active_batch.error_data)
        except Exception:
            active_batch_errors = []

    analytics_data = get_tournament_analytics_dashboard(tournament)

    from app.domain.models import Academy

    academies = Academy.query.filter_by(status="ACTIVE").order_by(Academy.name.asc()).all()

    return render_template(
        "tournament/manage.html",
        academies=academies,
        pending_registrations=pending_registrations,
        grouped_pending_registrations=grouped_pending,
        tournament=tournament,
        participants=participants,
        enrolled_players_grouped=enrolled_players_grouped,
        total_players=total_players,
        parsed_daily_hours=parsed_daily_hours,
        staff_members=staff_members,
        import_batches=import_batches,
        active_batch=active_batch,
        active_batch_errors=active_batch_errors,
        formats=TOURNAMENT_FORMATS,
        analytics=analytics_data,
        hostable_academies=_get_hostable_academies(get_current_user()),
    )


@tournament_bp.route("/t/<slug>/edit-description", methods=["POST"])
@tournament_bp.route("/tournaments/<slug>/edit-description", methods=["POST"])
@login_required
@role_required("organizer", "admin", "superadmin")
def edit_tournament_description(slug):
    """Update tournament description with sanitized rich-text HTML."""
    tournament = Tournament.query.filter_by(url_slug=slug).first_or_404()
    check_tournament_ownership(tournament)

    tournament.description = sanitize_rich_html(request.form.get("description", ""))

    db.session.commit()
    flash("Tournament description updated successfully!", "success")
    next_url = get_safe_redirect_url(
        request.form.get("next") or request.referrer,
        url_for("tournament.view_tournament", slug=slug),
        host_url=request.host_url,
    )
    return redirect(next_url)


@tournament_bp.route("/tournaments/<slug>/seeding", methods=["GET", "POST"])
@login_required
@role_required("organizer", "admin", "superadmin")
def manage_tournament_seeding(slug):
    """Manage manual seeding for tournament participants"""
    tournament = Tournament.query.filter_by(url_slug=slug).first_or_404()
    check_tournament_ownership(tournament)

    participants = Participant.query.filter_by(tournament_id=tournament.id).all()

    if request.method == "POST":
        try:
            # Update seeds from form
            for participant in participants:
                seed_key = f"seed_{participant.id}"
                if seed_key in request.form:
                    new_seed = request.form.get(seed_key, type=int)
                    participant.manual_seed = new_seed

            db.session.commit()
            flash("Seeding updated successfully!", "success")
            return redirect(url_for("tournament.manage_tournament", slug=slug))
        except Exception as e:
            db.session.rollback()
            flash(f"Failed to update seeding: {str(e)}", "error")
            return redirect(url_for("tournament.manage_tournament", slug=slug))

    return render_template(
        "tournament/seeding.html", tournament=tournament, participants=participants
    )


@tournament_bp.route("/tournaments/<slug>/delete", methods=["POST"])
@login_required
@role_required("organizer", "admin", "superadmin")
def delete_tournament(slug):
    """Delete tournament"""
    tournament = Tournament.query.filter_by(url_slug=slug).first_or_404()
    check_tournament_ownership(tournament)

    # Audit Validation
    reason = request.form.get("audit_reason")
    explanation = request.form.get("audit_explanation", "")
    if not reason:
        flash("Audit validation failed: Reason required to delete a tournament.", "error")
        return redirect(url_for("tournament.manage_tournament", slug=slug))
    if len(explanation.strip()) < 20:
        flash(
            "Audit validation failed: A detailed explanation (minimum 20 characters) is required for high-risk actions.",
            "error",
        )
        return redirect(url_for("tournament.manage_tournament", slug=slug))

    try:
        log_audit(
            action_type="delete_tournament",
            target_id=tournament.id,
            target_name=tournament.name,
            reason=reason,
            explanation=explanation,
        )
        db.session.delete(tournament)
        db.session.commit()
        flash("Tournament deleted successfully!", "info")
    except Exception as e:
        db.session.rollback()
        flash(f"Failed to delete tournament: {str(e)}", "error")

    return redirect(url_for("main.index"))


@tournament_bp.route("/tournaments/<slug>/category-timings", methods=["POST"])
@login_required
def save_category_timings(slug):
    """Bulk update Start Date, End Date, Start Time, End Time, and Number of Courts per category."""
    import json
    from datetime import timedelta

    from app.web.controllers.category.helpers import (
        clear_pending_category_schedule,
        parse_and_validate_category_schedule,
    )

    tournament = Tournament.query.filter_by(url_slug=slug).first_or_404()
    check_tournament_ownership(tournament)

    updates = []
    for cat in tournament.categories:
        vals, err = parse_and_validate_category_schedule(
            tournament,
            request.form.get(f"start_date_{cat.id}"),
            request.form.get(f"end_date_{cat.id}"),
            request.form.get(f"start_time_{cat.id}"),
            request.form.get(f"end_time_{cat.id}"),
            request.form.get(f"num_courts_{cat.id}"),
        )
        if err:
            flash(f"{cat.name}: {err}", "error")
            return redirect(url_for("tournament.manage_tournament", slug=slug) + "#schedule")
        updates.append((cat, vals))

    for cat, vals in updates:
        cat.start_date = vals["start_date"]
        cat.end_date = vals["end_date"]
        cat.start_time = vals["start_time"]
        cat.end_time = vals["end_time"]
        cat.start_date_time = vals["start_date_time"]
        cat.num_courts = vals["num_courts"]

        if cat.start_date and cat.end_date and (cat.start_time or cat.end_time):
            daily_dict = {}
            cur = cat.start_date
            while cur <= cat.end_date:
                d_str = cur.strftime("%Y-%m-%d")
                daily_dict[d_str] = {
                    "start": cat.start_time or (tournament.court_operating_start or "09:00"),
                    "end": cat.end_time or (tournament.court_operating_end or "19:00"),
                }
                cur += timedelta(days=1)
            cat.daily_schedule = json.dumps(daily_dict)
        else:
            cat.daily_schedule = None

        if not cat.start_date or not cat.start_time:
            clear_pending_category_schedule(cat.id)

    db.session.commit()
    flash("Category Schedule & Courts saved!", "success")
    return redirect(url_for("tournament.manage_tournament", slug=slug) + "#schedule")
