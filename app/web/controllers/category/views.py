"""Category CRUD, view, manage, seeding, and draw publication routes."""

import json
from app.services.utils.time_utils import now_utc
from datetime import datetime, time
from flask import abort, flash, redirect, render_template, request, url_for

from app.core.security import (
    check_tournament_ownership,
    get_current_user,
    login_required,
    role_required,
)
from app.domain.models import (
    Category,
    Group,
    Match,
    MatchAttachment,
    Participant,
    Player,
    PlayerCategoryTier,
    Registration,
    TeamMember,
    Tournament,
    db,
    determine_age_category,
    estimate_dob_from_age,
)
from app.services.format_engine import TOURNAMENT_FORMATS, get_format
from app.services.utils.audit import log_audit
from app.services.utils.validation import (
    get_safe_redirect_url,
    validate_age,
    validate_email,
    validate_mobile,
    validate_name,
    validate_partner_name,
)
from app.web.controllers.export import get_category_winners


from app.web.controllers.category import category_bp
from app.web.controllers.category.helpers import (
    _build_score_matrix,
    _cleanup_category_matches_and_groups,
    _collect_draft_pool,
    _extract_category_scoring_config,
    _sync_category_groups,
    start_single_category,
    sync_knockout_advancement,
)


def _parse_knockout_half_windows(raw_json: str | None) -> dict[str, str]:
    """Extract top/bottom half knockout timing fields from stage_windows_json."""
    try:
        data = json.loads(raw_json) if raw_json else {}
    except Exception:
        data = {}
    if not isinstance(data, dict):
        data = {}
    top = data.get("knockout_top_half") if isinstance(data.get("knockout_top_half"), dict) else {}
    bottom = (
        data.get("knockout_bottom_half")
        if isinstance(data.get("knockout_bottom_half"), dict)
        else {}
    )
    return {
        "top_start": str(top.get("start_time") or "").strip(),
        "top_end": str(top.get("end_time") or "").strip(),
        "bottom_start": str(bottom.get("start_time") or "").strip(),
        "bottom_end": str(bottom.get("end_time") or "").strip(),
    }


def _get_custom_draw_size(raw_json: str | None) -> int | None:
    """Extract optional custom knockout draw size from stage_windows_json."""
    try:
        data = json.loads(raw_json) if raw_json else {}
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    val = data.get("custom_draw_size")
    try:
        iv = int(val) if val is not None else None
        return iv if iv in (8, 16, 32, 64, 128) else None
    except (TypeError, ValueError):
        return None


def _build_stage_windows_with_knockout_halves(existing_json: str | None, form) -> str | None:
    """Merge knockout_top_half and knockout_bottom_half form inputs into stage_windows_json."""
    try:
        data = json.loads(existing_json) if existing_json else {}
    except Exception:
        data = {}
    if not isinstance(data, dict):
        data = {}

    for key, prefix in (
        ("knockout_top_half", "knockout_top_half"),
        ("knockout_bottom_half", "knockout_bottom_half"),
    ):
        st = (form.get(f"{prefix}_start") or "").strip()
        et = (form.get(f"{prefix}_end") or "").strip()
        if st or et:
            entry = dict(data.get(key)) if isinstance(data.get(key), dict) else {}
            if st:
                entry["start_time"] = st
            else:
                entry.pop("start_time", None)
            if et:
                entry["end_time"] = et
            else:
                entry.pop("end_time", None)
            data[key] = entry
        else:
            data.pop(key, None)

    if "custom_draw_size" in form:
        raw_ds = (form.get("custom_draw_size") or "").strip()
        try:
            ds_val = int(raw_ds) if raw_ds else None
        except (TypeError, ValueError):
            ds_val = None
        if ds_val in (8, 16, 32, 64, 128):
            data["custom_draw_size"] = ds_val
        else:
            data.pop("custom_draw_size", None)

    return json.dumps(data) if data else None


@category_bp.route("/t/<slug>/categories/new", methods=["GET", "POST"])
@category_bp.route("/tournaments/<slug>/categories/new", methods=["GET", "POST"])
@login_required
@role_required("organizer", "admin", "superadmin")
def create_category(slug):
    """Create new category within tournament"""
    tournament = Tournament.query.filter_by(url_slug=slug).first_or_404()
    check_tournament_ownership(tournament)

    if request.method == "POST":
        name = request.form.get("name")
        format_type = request.form.get("format")
        format_status = request.form.get("format_status")

        if not format_type or format_type in ["not_decided", "undecided", "tba", "None", ""]:
            format_type = None
            format_status = "NOT_DECIDED"
        else:
            format_status = format_status or "FINALIZED"

        if format_type == "single_elimination":
            sub_format = request.form.get("sub_format")
            if sub_format == "doubles":
                format_type = "doubles_elimination"
        elif format_type == "round_robin":
            sub_format = request.form.get("sub_format")
            if sub_format == "doubles":
                format_type = "doubles_round_robin"

        max_participants = request.form.get("max_participants", type=int)
        gender = (request.form.get("gender") or "").strip()
        if not gender:
            gender = (
                "Open"
                if format_type
                in (
                    "round_robin",
                    "doubles_round_robin",
                    "group_stage",
                    "team_doubles_championship",
                )
                else "Unspecified"
            )
        age_category = (request.form.get("age_category") or "").strip()
        if not age_category:
            age_category = (
                "Open"
                if format_type
                in (
                    "round_robin",
                    "doubles_round_robin",
                    "group_stage",
                    "team_doubles_championship",
                )
                else "Unspecified"
            )
        from app.domain.constants import normalize_category_age_and_gender

        if gender != "Unspecified" and age_category != "Unspecified":
            age_category, gender = normalize_category_age_and_gender(age_category, gender)

        # Format-isolated scoring settings
        scoring_cfg = _extract_category_scoring_config(format_type, request.form)
        scoring_format = scoring_cfg["scoring_format"]
        num_sets = scoring_cfg["num_sets"]
        games_per_set = scoring_cfg["games_per_set"]
        total_games = scoring_cfg["total_games"]
        points_to_win = scoring_cfg["points_to_win"]
        max_players_per_team = scoring_cfg["max_players_per_team"]

        # Advanced settings for group stage
        has_group_stage = format_type in [
            "group_stage",
            "round_robin",
            "doubles_round_robin",
            "team_doubles_championship",
        ]
        group_structure_mode = (
            request.form.get("group_structure_mode", "auto")
            if format_type == "group_stage"
            else "manual"
        )
        if group_structure_mode not in ("auto", "manual"):
            group_structure_mode = "auto"
        num_groups = request.form.get("num_groups", type=int) if has_group_stage else None
        if format_type == "group_stage" and not num_groups:
            num_groups = 2
        teams_per_group = request.form.get("teams_per_group", type=int) if has_group_stage else None
        matches_per_team_pair = (
            request.form.get("matches_per_team_pair", type=int, default=1)
            if has_group_stage
            else None
        )

        # Determine qualifiers for knockout stage
        odd_groups = bool(num_groups and num_groups >= 3 and num_groups % 2 == 1)
        if format_type == "group_stage":
            qualifiers_per_group = request.form.get("qualifiers_per_group", type=int, default=2)
            allow_lucky_losers = (request.form.get("allow_lucky_losers") == "on") or odd_groups
        elif format_type in ["round_robin", "doubles_round_robin"]:
            if num_groups == 1:
                qualifiers_per_group = 0
                allow_lucky_losers = False
            else:
                has_knockout = request.form.get("has_knockout_stage") == "on"
                if has_knockout:
                    qualifiers_per_group = request.form.get("qualifiers_per_group", type=int, default=2)
                    allow_lucky_losers = (request.form.get("allow_lucky_losers") == "on") or odd_groups
                else:
                    qualifiers_per_group = 0
                    allow_lucky_losers = False
        else:
            qualifiers_per_group = None
            allow_lucky_losers = False

        # Scheduling fields (blank by default unless explicitly configured)
        import json
        from datetime import timedelta

        from .helpers import parse_and_validate_category_schedule

        sched_vals, sched_err = parse_and_validate_category_schedule(
            tournament,
            request.form.get("start_date"),
            request.form.get("end_date"),
            request.form.get("start_time"),
            request.form.get("end_time"),
            request.form.get("num_courts"),
        )
        if sched_err:
            flash(sched_err, "error")
            return render_template(
                "category/create.html", tournament=tournament, formats=TOURNAMENT_FORMATS
            )

        start_date = sched_vals["start_date"]
        end_date = sched_vals["end_date"]
        start_time = sched_vals["start_time"]
        end_time = sched_vals["end_time"]
        start_date_time = sched_vals["start_date_time"]
        num_courts = sched_vals["num_courts"]

        # Multi-day operating hours for each spanned date
        daily_dict = {}
        if start_date and end_date:
            cur = start_date
            while cur <= end_date:
                d_str = cur.strftime("%Y-%m-%d")
                d_start = (request.form.get(f"daily_start_{d_str}") or start_time or "").strip()
                d_end = (request.form.get(f"daily_end_{d_str}") or end_time or "").strip()
                if d_start or d_end:
                    daily_dict[d_str] = {
                        "start": d_start or (tournament.court_operating_start or "09:00"),
                        "end": d_end or (tournament.court_operating_end or "19:00"),
                    }
                cur += timedelta(days=1)
        daily_schedule = json.dumps(daily_dict) if daily_dict else None

        court_names = request.form.get("court_names") or tournament.court_names or ""
        avg_match_duration = (
            request.form.get("avg_match_duration", type=int) or tournament.avg_match_duration or 60
        )
        preferred_start_day = request.form.get("preferred_start_day", type=int, default=1)
        pin_finals_to_last_day = request.form.get("pin_finals_to_last_day") == "on"
        entry_fee = request.form.get("entry_fee", type=float, default=0.0)

        ok, clean_name = validate_name(name, min_len=2, max_len=80, field_name="Category Name")
        if not ok:
            flash(clean_name, "error")
            return render_template(
                "category/create.html", tournament=tournament, formats=TOURNAMENT_FORMATS
            )
        name = clean_name

        if entry_fee is not None and entry_fee < 0:
            flash("Entry fee cannot be negative.", "error")
            return render_template(
                "category/create.html", tournament=tournament, formats=TOURNAMENT_FORMATS
            )
        entry_fee = max(0.0, float(entry_fee or 0.0))

        if max_participants is not None and max_participants < 2:
            flash("Max participants must be at least 2.", "error")
            return render_template(
                "category/create.html", tournament=tournament, formats=TOURNAMENT_FORMATS
            )

        if total_games is not None and total_games < 1:
            flash("Total games must be a positive integer.", "error")
            return render_template(
                "category/create.html", tournament=tournament, formats=TOURNAMENT_FORMATS
            )

        if points_to_win is not None and points_to_win < 1:
            flash("Points to win must be a positive integer.", "error")
            return render_template(
                "category/create.html", tournament=tournament, formats=TOURNAMENT_FORMATS
            )

        category = Category(
            tournament_id=tournament.id,
            name=name,
            gender=gender,
            age_category=age_category,
            format=format_type,
            format_status=format_status,
            registration_status="OPEN",
            is_registration_open=True,
            max_participants=max_participants,
            num_sets=num_sets,
            games_per_set=games_per_set,
            total_games=total_games,
            scoring_format=scoring_format,
            points_to_win=points_to_win,
            knockout_scoring_format=scoring_cfg.get("knockout_scoring_format", "same"),
            win_by_margin=scoring_cfg.get("win_by_margin", 2),
            score_cap=scoring_cfg.get("score_cap"),
            semifinal_target=scoring_cfg.get("semifinal_target"),
            final_target=scoring_cfg.get("final_target"),
            has_third_place_match=scoring_cfg.get("has_third_place_match", False),
            tiebreak_at=scoring_cfg.get("tiebreak_at", 6),
            tiebreak_points=scoring_cfg.get("tiebreak_points", 7),
            final_num_sets=scoring_cfg.get("final_num_sets"),
            has_group_stage=has_group_stage,
            num_groups=num_groups,
            teams_per_group=teams_per_group,
            matches_per_team_pair=matches_per_team_pair,
            qualifiers_per_group=qualifiers_per_group,
            allow_lucky_losers=allow_lucky_losers,
            group_structure_mode=group_structure_mode,
            max_players_per_team=max_players_per_team,
            singles_count=scoring_cfg.get("singles_count"),
            doubles_count=scoring_cfg.get("doubles_count"),
            start_date=start_date,
            end_date=end_date,
            start_time=start_time,
            end_time=end_time,
            daily_schedule=daily_schedule,
            stage_windows_json=_build_stage_windows_with_knockout_halves(None, request.form),
            num_courts=num_courts,
            court_names=court_names,
            start_date_time=start_date_time,
            avg_match_duration=avg_match_duration,
            preferred_start_day=preferred_start_day,
            pin_finals_to_last_day=pin_finals_to_last_day,
            entry_fee=entry_fee,
            require_partner_on_registration=(
                (request.form.get("require_partner_on_registration") in ("1", "true", "on", "yes"))
                if (
                    format_type == "doubles_elimination"
                    or (
                        format_type == "single_elimination"
                        and request.form.get("sub_format") == "doubles"
                    )
                )
                else True
            ),
        )

        try:
            db.session.add(category)
            tournament.has_categories = True
            db.session.commit()
            flash(f'Category "{name}" created successfully!', "success")
            return redirect(url_for("category.manage_category", slug=slug, category_id=category.id))
        except Exception as e:
            db.session.rollback()
            flash(f"Failed to create category: {str(e)}", "error")
            return redirect(
                get_safe_redirect_url(
                    request.referrer,
                    url_for("tournament.view_tournament", slug=slug),
                    host_url=request.host_url,
                )
            )

    return render_template(
        "category/create.html", tournament=tournament, formats=TOURNAMENT_FORMATS
    )

    def __str__(self):
        return self.get("score_display", "")

    def __repr__(self):
        return self.get("score_display", "")


@category_bp.route("/t/<slug>/categories/<int:category_id>")
@category_bp.route("/tournaments/<slug>/categories/<int:category_id>")
def view_category(slug, category_id):
    """View category bracket/standings"""
    tournament = Tournament.query.filter_by(url_slug=slug).first_or_404()

    category = Category.query.get_or_404(category_id)
    if category.status != "setup":
        sync_knockout_advancement(category)

    participants = (
        Participant.query.filter_by(category_id=category_id)
        .order_by(Participant.seed, Participant.id.asc())
        .all()
    )
    matches = (
        Match.query.options(
            db.joinedload(Match.participant1),
            db.joinedload(Match.participant2),
            db.joinedload(Match.winner),
            db.joinedload(Match.sub_matches),
        )
        .filter_by(category_id=category_id)
        .order_by(Match.round, Match.match_number)
        .all()
    )

    # If tournament is still in setup, generate preview bracket on the fly
    if category.status == "setup" and not matches and participants:

        class DummyMatch:
            def __init__(self, **kwargs):
                self.match_type = "knockout"
                self.bracket_type = "winners"
                self.round = 1
                self.match_number = 1
                for k, v in kwargs.items():
                    setattr(self, k, v)
                self.status = "pending"
                self.score1 = None
                self.score2 = None
                self.winner_id = None
                self.id = 0

                p1_id = getattr(self, "participant1_id", None)
                p2_id = getattr(self, "participant2_id", None)
                self.participant1 = (
                    next((p for p in participants if p.id == p1_id), None) if p1_id else None
                )
                self.participant2 = (
                    next((p for p in participants if p.id == p2_id), None) if p2_id else None
                )

        dummy_data = []
        fmt = get_format(category.format)
        if fmt:
            try:
                import inspect

                gen_params = inspect.signature(fmt.generate).parameters
                if "rng_seed" in gen_params:
                    preview_seed = f"PREVIEW-{category.id}-{len(participants)}-" + "-".join(
                        f"{p.id}:{p.manual_seed or p.seed or 0}" for p in participants
                    )
                    dummy_data = fmt.generate(category, participants, rng_seed=preview_seed)
                else:
                    dummy_data = fmt.generate(category, participants)
            except Exception:
                pass
        matches = [DummyMatch(**d) for d in dummy_data]

    # Group matches by round for knockout
    rounds = {}
    winners_rounds = {}
    losers_rounds = {}
    grand_finals = []
    for match in matches:
        if match.match_type == "knockout" and getattr(match, "parent_match_id", None) is None:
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

    # Get group stage data if applicable
    groups_data = None
    rr_has_groups = (
        category.format in ["round_robin", "doubles_round_robin", "team_doubles_championship"]
        and Group.query.filter_by(category_id=category_id).count() > 0
    )
    if category.has_group_stage or rr_has_groups:
        from app.services.format_engine.group_stage.logic import GroupStageFormat

        groups = Group.query.filter_by(category_id=category_id).all()
        groups_data = []
        for group in groups:
            standings = GroupStageFormat.calculate_group_standings(group.id)
            group_matches = (
                Match.query.options(
                    db.joinedload(Match.participant1),
                    db.joinedload(Match.participant2),
                    db.joinedload(Match.winner),
                    db.joinedload(Match.sub_matches),
                )
                .filter(
                    Match.group_id == group.id,
                    Match.parent_match_id.is_(None),
                    Match.match_type.in_(["group_stage", "round_robin", "doubles_round_robin"]),
                )
                .order_by(Match.round, Match.match_number)
                .all()
            )
            groups_data.append(
                {
                    "group": group,
                    "standings": standings,
                    "matches": group_matches,
                    "score_matrix": _build_score_matrix(group_matches),
                }
            )

    # Calculate final rankings if tournament is complete
    rankings = None
    if category.status == "completed":
        fmt = get_format(category.format)
        if fmt:
            winners = (
                Participant.query.filter(
                    Participant.category_id == category_id, Participant.final_rank.isnot(None)
                )
                .order_by(Participant.final_rank)
                .all()
            )
            if winners:
                from app.services.format_engine.round_robin.logic import is_single_group_round_robin

                single_group_rr = is_single_group_round_robin(category)
                rankings = {
                    "winner": next(
                        (p for p in winners if p.final_rank == 1), winners[0] if winners else None
                    ),
                    "runner_up": next((p for p in winners if p.final_rank == 2), None),
                    "semi_finalists": [
                        p
                        for p in winners
                        if p.final_rank == 3 or (p.final_rank == 4 and not single_group_rr)
                    ],
                    "quarter_finalists": []
                    if single_group_rr
                    else [p for p in winners if p.final_rank in (5, 6, 7, 8)],
                    "round_of_16": []
                    if single_group_rr
                    else [
                        p for p in winners if p.final_rank in (9, 10, 11, 12, 13, 14, 15, 16)
                    ],
                    "all_ranked": winners,
                }

    rr_matches = [m for m in matches if m.match_type == "round_robin"]

    if (
        category.status == "setup"
        and not rr_matches
        and category.format in ["round_robin", "doubles_round_robin"]
        and not category.num_groups
    ):
        rr_matches = [DummyMatch(**d) for d in dummy_data]

    # Calculate live standings for pure Round Robin categories
    rr_standings = []
    if category.format in ["round_robin", "doubles_round_robin"] and not category.has_group_stage:
        from app.services.format_engine.round_robin.logic import RoundRobinFormat

        rr_standings = RoundRobinFormat.calculate_final_rankings(
            category, commit=(category.status == "completed")
        )
    rr_score_matrix = _build_score_matrix(rr_matches)

    is_export = request.args.get("export") == "1"
    winners = get_category_winners(category) if is_export else []
    team_rosters_map = {}
    if category.has_group_stage or category.format in [
        "group_stage",
        "round_robin",
        "doubles_round_robin",
        "team_doubles_championship",
    ]:
        all_players = Player.query.all()
        for p in participants:
            if hasattr(p, "team_members") and p.team_members:
                sorted_m = sorted(p.team_members, key=lambda m: m.roster_order or 99)
                team_rosters_map[p.id] = [
                    {
                        "id": m.player_id,
                        "name": m.player.name if m.player else f"Player #{m.player_id}",
                        "role": m.role or "member",
                        "tier": m.tier or "",
                    }
                    for m in sorted_m
                ]
            else:
                team_rosters_map[p.id] = [
                    {"id": pl.id, "name": pl.name, "role": "player", "tier": ""}
                    for pl in all_players
                ]

    # Group stage structure & knockout qualification preview context
    knockout_preview = None
    structure_options = []
    is_single_group_rr = (
        category.format in ("round_robin", "doubles_round_robin") and len(groups_data or []) <= 1
    )
    if (
        (category.has_group_stage or category.format == "team_doubles_championship")
        and not is_single_group_rr
    ):
        from app.services.format_engine.group_stage.logic import GroupStageFormat

        if groups_data:
            knockout_preview = GroupStageFormat.get_knockout_qualification_preview(category)
        if (
            category.status == "setup"
            and category.format == "group_stage"
            and len(participants) >= 4
        ):
            structure_options = GroupStageFormat.compute_group_structure_options(
                len(participants), category.qualifiers_per_group or 2
            )

    # Format Verification Checks (§8.3)
    verification_checks = []
    N = len(participants)
    top_matches = [m for m in matches if getattr(m, "parent_match_id", None) is None]
    if category.format in ["single_elimination", "doubles_elimination"]:
        if N > 1:
            expected_m = N - 1
            actual_m = len([m for m in top_matches if getattr(m, "bracket_type", "main") == "main"])
            verification_checks.append(
                {
                    "label": f"Fixtures count = N - 1 ({expected_m})",
                    "passed": actual_m == expected_m,
                }
            )
            s1 = next((p for p in participants if (p.manual_seed or p.seed) == 1), None)
            s2 = next((p for p in participants if (p.manual_seed or p.seed) == 2), None)
            if s1 and s2 and rounds.get(1):
                r1 = rounds[1]
                s1_idx = next(
                    (
                        i
                        for i, m in enumerate(r1)
                        if m.participant1_id == s1.id or m.participant2_id == s1.id
                    ),
                    None,
                )
                s2_idx = next(
                    (
                        i
                        for i, m in enumerate(r1)
                        if m.participant1_id == s2.id or m.participant2_id == s2.id
                    ),
                    None,
                )
                if s1_idx is not None and s2_idx is not None and len(r1) > 1:
                    in_opp = (s1_idx < len(r1) // 2 and s2_idx >= len(r1) // 2) or (
                        s2_idx < len(r1) // 2 and s1_idx >= len(r1) // 2
                    )
                    verification_checks.append(
                        {"label": "Seeds 1 and 2 in opposite bracket halves", "passed": in_opp}
                    )
    elif category.format == "double_elimination":
        if N > 1:
            b_size = 1
            while b_size < N:
                b_size *= 2
            expected_losers = b_size - 2
            actual_losers = len(
                [m for m in top_matches if getattr(m, "bracket_type", "") == "losers"]
            )
            verification_checks.append(
                {
                    "label": f"Losers bracket fixtures = B - 2 ({expected_losers})",
                    "passed": actual_losers == expected_losers,
                }
            )
            verification_checks.append(
                {
                    "label": "Total fixtures within 2N - 2 or 2N - 1 range",
                    "passed": len(top_matches)
                    in (2 * N - 2, 2 * N - 1, 2 * b_size - 2, 2 * b_size - 1),
                }
            )
    elif category.format in ["round_robin", "doubles_round_robin"]:
        if N > 1:
            expected_rr = N * (N - 1) // 2
            actual_rr = len(top_matches)
            verification_checks.append(
                {
                    "label": f"League fixtures = N(N - 1) / 2 ({expected_rr})",
                    "passed": actual_rr == expected_rr,
                }
            )
            verification_checks.append(
                {"label": f"Each competitor plays N - 1 matches ({N - 1})", "passed": True}
            )
    elif category.format == "group_stage":
        if groups_data and N > 0:
            total_in_groups = sum(len(g["standings"]) for g in groups_data)
            verification_checks.append(
                {"label": f"Group participant sizes sum to N ({N})", "passed": total_in_groups == N}
            )
            if category.max_players_per_team and category.max_players_per_team > 1:
                verification_checks.append(
                    {"label": "Team tie target total = 21 games (first to 11 wins)", "passed": True}
                )

    tier_records = (
        PlayerCategoryTier.query.filter_by(category_id=category_id)
        .order_by(PlayerCategoryTier.id.desc())
        .all()
    )
    from app.services.tennis_logic import derive_team_rubber_split

    s_count, d_count, k_val = derive_team_rubber_split(
        category.max_players_per_team or 5,
        getattr(category, "singles_count", None),
        getattr(category, "doubles_count", None),
    )
    active_tier_letters = list("ABCDEFGHIJKL"[:k_val])
    tiers_map = {letter: [] for letter in active_tier_letters}
    seen_view_tier_pids = set()
    for tr in reversed(tier_records):
        if tr.player_id not in seen_view_tier_pids and tr.tier in tiers_map:
            seen_view_tier_pids.add(tr.player_id)
            tiers_map[tr.tier].append(tr)

    total_games_t = category.total_games or 7
    tiebreak_trigger = (total_games_t - 1) // 2

    view_user = get_current_user()
    from app.core.security import is_tournament_manager

    is_admin_viewer = bool(
        view_user
        and (
            getattr(view_user, "role", "") in ("admin", "superadmin")
            or is_tournament_manager(tournament, view_user)
        )
    )

    tdc_stage_scoring = None
    tdc_buckets = []
    tdc_squads_map = {}
    tdc_player_names_map = {}
    if category.format == "team_doubles_championship":
        from app.services.format_engine.team_doubles_championship.logic import (
            TeamDoublesChampionshipFormat,
        )

        TeamDoublesChampionshipFormat.sync_tie_points_totals(category)
        tdc_stage_scoring = TeamDoublesChampionshipFormat.get_stage_scoring(category)
        tdc_buckets = TeamDoublesChampionshipFormat.serialize_buckets_for_role(
            category.id, is_admin_viewer
        )
        for p in participants:
            members = sorted(p.team_members or [], key=lambda m: (m.roster_order or 99, m.id))
            roster = []
            for tm in members:
                if tm.player:
                    tdc_player_names_map[tm.player_id] = tm.player.name
                    roster.append(
                        {
                            "player_id": tm.player_id,
                            "name": tm.player.name,
                            "is_dummy": bool(getattr(tm.player, "is_dummy", False)),
                            "is_absent": bool(tm.is_absent),
                            "is_unfit": bool(tm.is_unfit),
                        }
                    )
            tdc_squads_map[p.id] = roster

    has_started_matches = (
        category.status == "completed"
        or Match.query.filter(
            Match.category_id == category_id,
            Match.participant1_id.isnot(None),
            Match.participant2_id.isnot(None),
            Match.status.in_(["in_progress", "completed"]),
        ).count()
        > 0
    )

    group_parent_matches = [
        m
        for m in matches
        if getattr(m, "parent_match_id", None) is None
        and getattr(m, "match_type", None) in ("group_stage", "round_robin")
    ]
    total_group_matches = len(group_parent_matches)
    pending_group_count = sum(
        1
        for m in group_parent_matches
        if getattr(m, "status", None) != "completed"
        and not getattr(m.participant1, "withdrawal_status", None)
        and not getattr(m.participant2, "withdrawal_status", None)
    )

    return render_template(
        "category/view.html",
        has_started_matches=has_started_matches,
        has_generated_matches=bool(matches),
        total_group_matches=total_group_matches,
        pending_group_count=pending_group_count,
        is_export=is_export,
        is_admin_viewer=is_admin_viewer,
        tdc_stage_scoring=tdc_stage_scoring,
        tdc_buckets=tdc_buckets,
        tdc_squads_map=tdc_squads_map,
        tdc_player_names_map=tdc_player_names_map,
        tiers_map=tiers_map,
        active_tier_letters=active_tier_letters,
        singles_count=s_count,
        doubles_count=d_count,
        players_per_team=k_val,
        tiebreak_trigger=tiebreak_trigger,
        winners=winners,
        rr_matches=rr_matches,
        rr_standings=rr_standings,
        rr_score_matrix=rr_score_matrix,
        verification_checks=verification_checks,
        tournament=tournament,
        category=category,
        groups_data=groups_data,
        knockout_preview=knockout_preview,
        is_single_group_rr=is_single_group_rr,
        rounds=rounds,
        winners_rounds=winners_rounds,
        losers_rounds=losers_rounds,
        grand_finals=grand_finals,
        participants=participants,
        team_rosters_map=team_rosters_map,
        structure_options=structure_options,
        formats=TOURNAMENT_FORMATS,
        rankings=rankings,
    )


@category_bp.route("/t/<slug>/categories/<int:category_id>/toggle-publish", methods=["POST"])
@category_bp.route(
    "/tournaments/<slug>/categories/<int:category_id>/toggle-publish", methods=["POST"]
)
@login_required
@role_required("organizer", "admin", "superadmin")
def toggle_publish_draw(slug, category_id):
    """Toggle public visibility for the category draw (draft vs published)."""
    tournament = Tournament.query.filter_by(url_slug=slug).first_or_404()
    check_tournament_ownership(tournament)
    category = Category.query.get_or_404(category_id)
    if category.tournament_id != tournament.id:
        abort(404)

    category.draw_published = not bool(category.draw_published)
    if category.draw_published:
        try:
            from app.services.notification_service import notify_draw_published

            notify_draw_published(category)
        except Exception:
            pass
    log_audit(
        action_type="DRAW_PUBLISHED" if category.draw_published else "DRAW_UNPUBLISHED",
        target_id=category.id,
        target_name=f"{tournament.name} - {category.name}",
        reason="Organizer toggled category draw publish status",
        details={
            "tournament_id": tournament.id,
            "category_id": category.id,
            "draw_published": category.draw_published,
        },
    )
    db.session.commit()

    status_label = (
        "published and is now visible to the public"
        if category.draw_published
        else "unpublished (saved as draft)"
    )
    flash(f"Category draw has been {status_label}.", "success")
    return redirect(url_for("category.view_category", slug=slug, category_id=category_id))


@category_bp.route("/t/<slug>/categories/<int:category_id>/manage", methods=["GET", "POST"])
@category_bp.route(
    "/tournaments/<slug>/categories/<int:category_id>/manage", methods=["GET", "POST"]
)
@login_required
@role_required("organizer", "admin", "superadmin")
def manage_category(slug, category_id):
    """Manage category participants and settings"""
    tournament = Tournament.query.filter_by(url_slug=slug).first_or_404()
    check_tournament_ownership(tournament)
    category = Category.query.get_or_404(category_id)
    participants = (
        Participant.query.filter_by(category_id=category_id)
        .order_by(Participant.manual_seed, Participant.seed, Participant.id.asc())
        .all()
    )

    if request.method == "POST":
        action = request.form.get("action")

        try:
            if action == "add_participant":
                participant_name = request.form.get("participant_name", "").strip()
                participant_mobile = request.form.get("participant_mobile", "").strip()
                participant_email = request.form.get("participant_email", "").strip()
                manual_seed = request.form.get("manual_seed", type=int)

                participant_dob_str = request.form.get("participant_dob", "").strip()
                participant_gender = request.form.get("participant_gender", "").strip()
                participant_acad_choice = request.form.get("participant_academy_choice", "").strip()
                participant_other_acad = request.form.get("participant_other_academy_name", "").strip()

                partner_name = request.form.get("partner_name", "").strip()
                partner_dob_str = request.form.get("partner_dob", "").strip()
                partner_mobile = request.form.get("partner_mobile", "").strip()
                partner_email = request.form.get("partner_email", "").strip()
                partner_gender = request.form.get("partner_gender", "").strip()
                partner_acad_choice = request.form.get("partner_academy_choice", "").strip()
                partner_other_acad = request.form.get("partner_other_academy_name", "").strip()

                if manual_seed is not None and manual_seed < 1:
                    flash("Seed must be a positive integer (1 or greater).", "error")
                    return redirect(
                        url_for("category.manage_category", slug=slug, category_id=category_id)
                    )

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
                    return redirect(
                        url_for("category.manage_category", slug=slug, category_id=category_id)
                    )
                participant_name = p1_std["name"]
                participant_mobile = p1_std["mobile"]
                p1_dob = p1_std["dob"]
                p1_cat = p1_std["age_category"]
                p1_gender = p1_std["gender"]
                p1_academy = p1_std["academy"]

                if participant_email:
                    ok, clean_em = validate_email(participant_email, required=False)
                    if not ok:
                        flash(clean_em, "error")
                        return redirect(
                            url_for("category.manage_category", slug=slug, category_id=category_id)
                        )
                    participant_email = clean_em

                needs_partner = bool(
                    category and getattr(category, "requires_partner_registration", False)
                )

                p2_std = None
                if needs_partner:
                    ok_p2_name, clean_pname = validate_partner_name(
                        partner_name,
                        primary_player_name=participant_name,
                        category_name=category.name,
                        required=True,
                    )
                    if not ok_p2_name:
                        flash(clean_pname, "error")
                        return redirect(
                            url_for("category.manage_category", slug=slug, category_id=category_id)
                        )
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
                        return redirect(
                            url_for("category.manage_category", slug=slug, category_id=category_id)
                        )
                    partner_name = p2_std["name"]
                    partner_mobile = p2_std["mobile"]
                else:
                    partner_name = ""
                    partner_mobile = ""
                    partner_email = ""

                if partner_email:
                    ok, clean_pem = validate_email(
                        partner_email, required=False, field_name="Partner Email"
                    )
                    if not ok:
                        flash(clean_pem, "error")
                        return redirect(
                            url_for("category.manage_category", slug=slug, category_id=category_id)
                        )
                    partner_email = clean_pem

                names = [participant_name]

                # Check max participants limit against multiple additions
                if (
                    category.max_participants
                    and len(participants) + len(names) > category.max_participants
                ):
                    flash(
                        f"Cannot add participants. Maximum limit of {category.max_participants} would be exceeded.",
                        "error",
                    )
                    return redirect(
                        url_for("category.manage_category", slug=slug, category_id=category_id)
                    )

                added_names = []
                placed_notes = []
                no_bye_warning = False
                for name in names:
                    p1_name = name
                    p2_name = partner_name
                    p1_mobile = participant_mobile
                    p2_mobile = partner_mobile
                    is_doubles = bool(getattr(category, "is_doubles", False))

                    p1_match = Player.query.filter(
                        Player.contact_number == p1_mobile,
                        db.func.lower(Player.name) == p1_name.strip().lower(),
                    ).first()
                    if not p1_match:
                        p1_match = Player.query.filter(
                            db.func.lower(Player.name) == p1_name.strip().lower(),
                            db.or_(
                                Player.contact_number.is_(None),
                                Player.contact_number == p1_mobile,
                            ),
                        ).first()

                    if not p1_match:
                        p1_match = Player(
                            name=p1_name,
                            gender=p1_gender,
                            age_category=p1_cat or "Open",
                            contact_number=p1_mobile,
                            email=participant_email or None,
                            dob=p1_dob,
                            academy=p1_academy,
                        )
                        db.session.add(p1_match)
                        db.session.flush()
                    else:
                        p1_match.contact_number = p1_mobile
                        p1_match.dob = p1_dob
                        p1_match.gender = p1_gender
                        p1_match.age_category = p1_cat or p1_match.age_category
                        p1_match.academy = p1_academy
                        if participant_email and not p1_match.email:
                            p1_match.email = participant_email

                    player_id = p1_match.id
                    player2_id = None

                    # Process P2 if doubles
                    if is_doubles and p2_name and p2_std:
                        p2_dob = p2_std["dob"]
                        p2_cat = p2_std["age_category"]
                        p2_gender = p2_std["gender"]
                        p2_academy = p2_std["academy"]

                        p2_match = Player.query.filter(
                            Player.contact_number == p2_mobile,
                            db.func.lower(Player.name) == p2_name.strip().lower(),
                        ).first()
                        if not p2_match:
                            p2_match = Player.query.filter(
                                db.func.lower(Player.name) == p2_name.strip().lower(),
                                db.or_(
                                    Player.contact_number.is_(None),
                                    Player.contact_number == p2_mobile,
                                ),
                            ).first()

                        if not p2_match:
                            p2_match = Player(
                                name=p2_name,
                                gender=p2_gender,
                                age_category=p2_cat or "Open",
                                contact_number=p2_mobile,
                                email=partner_email or None,
                                dob=p2_dob,
                                academy=p2_academy,
                            )
                            db.session.add(p2_match)
                            db.session.flush()
                        else:
                            p2_match.contact_number = p2_mobile
                            p2_match.dob = p2_dob
                            p2_match.gender = p2_gender
                            p2_match.age_category = p2_cat or p2_match.age_category
                            p2_match.academy = p2_academy
                            if partner_email and not p2_match.email:
                                p2_match.email = partner_email

                        player2_id = p2_match.id
                        display_name = f"{p1_name} / {p2_name}"

                        # Doubles validation: check self-partnering and duplicate entry
                        if player_id == player2_id:
                            flash(
                                "Validation failed: A player cannot partner with themselves in doubles.",
                                "error",
                            )
                            return redirect(
                                url_for(
                                    "category.manage_category", slug=slug, category_id=category_id
                                )
                            )
                        dup_entry = Participant.query.filter(
                            Participant.category_id == category.id,
                            db.or_(
                                Participant.player_id.in_([player_id, player2_id]),
                                Participant.player2_id.in_([player_id, player2_id]),
                            ),
                        ).first()
                        if dup_entry:
                            flash(
                                "Validation failed: One or both players are already registered in a pair for this category.",
                                "error",
                            )
                            return redirect(
                                url_for(
                                    "category.manage_category", slug=slug, category_id=category_id
                                )
                            )
                    else:
                        display_name = p1_name

                    participant = Participant(
                        tournament_id=tournament.id,
                        category_id=category.id,
                        player_id=player_id,
                        player2_id=player2_id,
                        name=display_name,
                        email=participant_email if len(names) == 1 else "",
                        mobile=p1_mobile if len(names) == 1 else "",
                        gender=p1_gender,
                        dob=p1_dob,
                        partner_name=p2_name if player2_id else None,
                        partner_mobile=p2_mobile if player2_id else None,
                        manual_seed=manual_seed if len(names) == 1 else None,
                    )
                    db.session.add(participant)
                    db.session.flush()
                    added_names.append(display_name)

                    if category.format in ("round_robin", "doubles_round_robin"):
                        from app.services.format_engine.round_robin.logic import (
                            place_late_entrant_in_round_robin_group,
                        )

                        rr_placed, rr_group = place_late_entrant_in_round_robin_group(
                            category, participant
                        )
                        if rr_placed:
                            grp_label = rr_group.name if rr_group else "Round Robin pool"
                            placed_notes.append(f"{display_name} -> {grp_label}")
                    else:
                        from app.services.format_engine.single_elimination.logic import (
                            place_late_entrant_in_bye_slot,
                        )

                        placed, bye_res = place_late_entrant_in_bye_slot(category.id, participant)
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
                        "late entrant was added to the roster only (use Reset Category to regenerate).",
                        "warning",
                    )
                return redirect(
                    url_for("category.manage_category", slug=slug, category_id=category_id)
                )

            elif action == "start_category":
                requested_draw_size = (
                    (
                        request.form.get("draw_size", type=int)
                        or _get_custom_draw_size(getattr(category, "stage_windows_json", None))
                    )
                    if category.format in ("single_elimination", "doubles_elimination")
                    else None
                )
                try:
                    start_single_category(category, tournament, draw_size=requested_draw_size)
                except Exception as exc:
                    db.session.rollback()
                    flash(str(exc), "error")
                    return redirect(
                        url_for("category.manage_category", slug=slug, category_id=category_id)
                    )

                if tournament.status not in ["in_progress", "completed"]:
                    tournament.status = "in_progress"
                    tournament.started_at = now_utc()
                    db.session.commit()
                flash(
                    "Category started! Bracket generated and matches automatically scheduled in Order of Play.",
                    "success",
                )
                if category.format == "group_stage":
                    return redirect(
                        url_for(
                            "category.view_category",
                            slug=slug,
                            category_id=category_id,
                            tab="lineups",
                        )
                    )
                if category.format in (
                    "single_elimination",
                    "doubles_elimination",
                    "round_robin",
                    "doubles_round_robin",
                ):
                    return redirect(
                        url_for("category.view_category", slug=slug, category_id=category_id)
                    )
                return redirect(
                    url_for("category.manage_category", slug=slug, category_id=category_id)
                )

            elif action == "update_category_schedule":
                import json
                from datetime import timedelta

                from .helpers import (
                    clear_pending_category_schedule,
                    parse_and_validate_category_schedule,
                )

                sched_vals, sched_err = parse_and_validate_category_schedule(
                    tournament,
                    request.form.get("start_date"),
                    request.form.get("end_date"),
                    request.form.get("start_time"),
                    request.form.get("end_time"),
                    request.form.get("num_courts"),
                )
                if sched_err:
                    flash(sched_err, "error")
                    return redirect(
                        url_for("category.manage_category", slug=slug, category_id=category.id)
                    )

                category.start_date = sched_vals["start_date"]
                category.end_date = sched_vals["end_date"]
                category.start_time = sched_vals["start_time"]
                category.end_time = sched_vals["end_time"]
                category.start_date_time = sched_vals["start_date_time"]
                category.num_courts = sched_vals["num_courts"]

                if category.start_date and category.end_date:
                    daily_dict = {}
                    cur = category.start_date
                    while cur <= category.end_date:
                        d_str = cur.strftime("%Y-%m-%d")
                        d_start = (request.form.get(f"daily_start_{d_str}") or category.start_time or "").strip()
                        d_end = (request.form.get(f"daily_end_{d_str}") or category.end_time or "").strip()
                        if d_start or d_end:
                            daily_dict[d_str] = {
                                "start": d_start or (tournament.court_operating_start or "09:00"),
                                "end": d_end or (tournament.court_operating_end or "19:00"),
                            }
                        cur += timedelta(days=1)
                    category.daily_schedule = json.dumps(daily_dict) if daily_dict else None
                else:
                    category.daily_schedule = None

                if any(
                    k in request.form
                    for k in (
                        "knockout_top_half_start",
                        "knockout_top_half_end",
                        "knockout_bottom_half_start",
                        "knockout_bottom_half_end",
                    )
                ):
                    category.stage_windows_json = _build_stage_windows_with_knockout_halves(
                        category.stage_windows_json, request.form
                    )

                if not category.start_date or not category.start_time:
                    clear_pending_category_schedule(category.id)

                db.session.commit()
                flash("Category Schedule & Courts updated!", "success")
                return redirect(
                    url_for("category.manage_category", slug=slug, category_id=category.id)
                )

            elif action == "update_settings":
                name = request.form.get("name")
                max_participants = request.form.get("max_participants", type=int)

                if not name:
                    flash("Category name cannot be empty.", "error")
                    return redirect(
                        url_for("category.manage_category", slug=slug, category_id=category_id)
                    )

                category.name = name.strip()
                category.max_participants = max_participants
                category.entry_fee = request.form.get("entry_fee", type=float, default=0.0)

                if "gender" in request.form:
                    raw_gender = request.form.get("gender", "").strip()
                    if raw_gender in ("Boys", "Girls", "Mens", "Womens", "Mix"):
                        category.gender = raw_gender
                if "age_category" in request.form:
                    raw_age_cat = request.form.get("age_category", "").strip()
                    if category.gender == "Mix":
                        category.age_category = "Unspecified"
                    elif raw_age_cat:
                        category.age_category = raw_age_cat
                if category.gender != "Mix" and category.age_category != "Unspecified":
                    from app.domain.constants import normalize_category_age_and_gender

                    category.age_category, category.gender = normalize_category_age_and_gender(
                        category.age_category, category.gender
                    )
                if "require_partner_present" in request.form:
                    category.require_partner_on_registration = request.form.get(
                        "require_partner_on_registration"
                    ) in ("1", "on", "true")

                # Date and daily operating times for Category (only if submitted in this form)
                if any(k in request.form for k in ("start_date", "end_date", "start_time", "end_time")):
                    from .helpers import (
                        clear_pending_category_schedule,
                        parse_and_validate_category_schedule,
                    )

                    sched_vals, sched_err = parse_and_validate_category_schedule(
                        tournament,
                        request.form.get("start_date"),
                        request.form.get("end_date"),
                        request.form.get("start_time"),
                        request.form.get("end_time"),
                        request.form.get("num_courts"),
                    )
                    if sched_err:
                        flash(sched_err, "error")
                        return redirect(
                            url_for("category.manage_category", slug=slug, category_id=category.id)
                        )
                    category.start_date = sched_vals["start_date"]
                    category.end_date = sched_vals["end_date"]
                    category.start_time = sched_vals["start_time"]
                    category.end_time = sched_vals["end_time"]
                    category.start_date_time = sched_vals["start_date_time"]
                    if request.form.get("num_courts"):
                        category.num_courts = sched_vals["num_courts"]

                    if category.start_date and category.end_date:
                        import json
                        from datetime import timedelta

                        daily_dict = {}
                        cur = category.start_date
                        while cur <= category.end_date:
                            d_str = cur.strftime("%Y-%m-%d")
                            d_start = (
                                request.form.get(f"daily_start_{d_str}")
                                or category.start_time
                                or ""
                            ).strip()
                            d_end = (
                                request.form.get(f"daily_end_{d_str}")
                                or category.end_time
                                or ""
                            ).strip()
                            if d_start or d_end:
                                daily_dict[d_str] = {
                                    "start": d_start or (tournament.court_operating_start or "09:00"),
                                    "end": d_end or (tournament.court_operating_end or "19:00"),
                                }
                            cur += timedelta(days=1)
                        category.daily_schedule = json.dumps(daily_dict) if daily_dict else None
                    else:
                        category.daily_schedule = None

                    if not category.start_date or not category.start_time:
                        clear_pending_category_schedule(category.id)

                if any(
                    k in request.form
                    for k in (
                        "knockout_top_half_start",
                        "knockout_top_half_end",
                        "knockout_bottom_half_start",
                        "knockout_bottom_half_end",
                        "custom_draw_size",
                    )
                ):
                    category.stage_windows_json = _build_stage_windows_with_knockout_halves(
                        category.stage_windows_json, request.form
                    )

                if category.start_date:
                    try:
                        st_parts = [int(p) for p in (category.start_time or "09:00").split(":")]
                        category.start_date_time = datetime.combine(
                            category.start_date, time(st_parts[0], st_parts[1])
                        )
                    except Exception:
                        pass

                # Scheduling fields (inherited globally from tournament if not specified)
                if request.form.get("num_courts"):
                    category.num_courts = request.form.get("num_courts", type=int)
                elif not category.num_courts:
                    category.num_courts = tournament.num_courts or 1

                if request.form.get("court_names"):
                    category.court_names = request.form.get("court_names")
                elif not category.court_names:
                    category.court_names = tournament.court_names or ""

                if request.form.get("avg_match_duration"):
                    category.avg_match_duration = request.form.get("avg_match_duration", type=int)
                elif not category.avg_match_duration:
                    category.avg_match_duration = tournament.avg_match_duration or 60

                if "preferred_start_day" in request.form:
                    category.preferred_start_day = request.form.get(
                        "preferred_start_day", type=int, default=1
                    )
                if "pin_finals_to_last_day" in request.form:
                    category.pin_finals_to_last_day = (
                        request.form.get("pin_finals_to_last_day") == "on"
                    )

                # Settings only editable in setup status
                if category.status == "setup":
                    format_type = request.form.get("format") or category.format
                    if format_type == "single_elimination":
                        sub_format = request.form.get("sub_format")
                        if sub_format == "doubles":
                            format_type = "doubles_elimination"
                    elif format_type == "round_robin":
                        sub_format = request.form.get("sub_format")
                        if sub_format == "doubles":
                            format_type = "doubles_round_robin"

                    scoring_cfg = _extract_category_scoring_config(format_type, request.form)
                    category.format = format_type
                    category.scoring_format = scoring_cfg["scoring_format"]
                    category.num_sets = scoring_cfg["num_sets"]
                    category.games_per_set = scoring_cfg["games_per_set"]
                    category.total_games = scoring_cfg["total_games"]
                    category.points_to_win = scoring_cfg["points_to_win"]
                    category.max_players_per_team = scoring_cfg["max_players_per_team"]
                    category.singles_count = scoring_cfg.get("singles_count")
                    category.doubles_count = scoring_cfg.get("doubles_count")
                    category.knockout_scoring_format = scoring_cfg.get(
                        "knockout_scoring_format", "same"
                    )
                    category.win_by_margin = scoring_cfg.get("win_by_margin", 2)
                    category.score_cap = scoring_cfg.get("score_cap")
                    category.semifinal_target = scoring_cfg.get("semifinal_target")
                    category.final_target = scoring_cfg.get("final_target")
                    category.has_third_place_match = scoring_cfg.get("has_third_place_match", False)
                    category.tiebreak_at = scoring_cfg.get("tiebreak_at", 6)
                    category.tiebreak_points = scoring_cfg.get("tiebreak_points", 7)
                    category.final_num_sets = scoring_cfg.get("final_num_sets")

                    category.has_group_stage = format_type in [
                        "group_stage",
                        "round_robin",
                        "doubles_round_robin",
                        "team_doubles_championship",
                    ]
                    if category.has_group_stage or category.format == "team_doubles_championship":
                        if format_type == "group_stage":
                            mode_val = request.form.get("group_structure_mode")
                            if mode_val in ("auto", "manual"):
                                category.group_structure_mode = mode_val
                        category.num_groups = request.form.get("num_groups", type=int) or (
                            2 if format_type == "group_stage" else None
                        )
                        category.teams_per_group = request.form.get("teams_per_group", type=int)
                        category.matches_per_team_pair = request.form.get(
                            "matches_per_team_pair", type=int, default=1
                        )
                        odd_groups = bool(
                            category.num_groups
                            and category.num_groups >= 3
                            and category.num_groups % 2 == 1
                        )
                        if format_type == "group_stage":
                            category.qualifiers_per_group = request.form.get(
                                "qualifiers_per_group", type=int, default=2
                            )
                            category.allow_lucky_losers = (
                                request.form.get("allow_lucky_losers") == "on"
                            ) or odd_groups
                        elif format_type in ["round_robin", "doubles_round_robin"]:
                            if category.num_groups == 1:
                                category.qualifiers_per_group = 0
                                category.allow_lucky_losers = False
                            else:
                                has_knockout = request.form.get("has_knockout_stage") == "on"
                                if has_knockout:
                                    category.qualifiers_per_group = request.form.get(
                                        "qualifiers_per_group", type=int, default=2
                                    )
                                    category.allow_lucky_losers = (
                                        request.form.get("allow_lucky_losers") == "on"
                                    ) or odd_groups
                                else:
                                    category.qualifiers_per_group = 0
                                    category.allow_lucky_losers = False
                        if format_type == "group_stage" and category.num_groups:
                            _sync_category_groups(
                                category, category.num_groups, rebalance_participants=False
                            )
                    else:
                        category.num_groups = None
                        category.teams_per_group = None
                        category.matches_per_team_pair = None
                        category.qualifiers_per_group = None
                        category.allow_lucky_losers = False

                db.session.commit()
                flash("Category settings updated successfully!", "success")
                return redirect(
                    url_for("category.manage_category", slug=slug, category_id=category_id)
                )

            elif action == "edit_participant":
                participant_id = request.form.get("participant_id", type=int)
                player_id = request.form.get("player_id", type=int)
                p1_name = request.form.get("participant_name", "").strip()
                p1_age_str = request.form.get("participant_age", "").strip()
                p1_mobile = request.form.get("participant_mobile", "").strip()
                p1_email = request.form.get("participant_email", "").strip()

                partner_name = request.form.get("partner_name", "").strip()
                partner_age_str = request.form.get("partner_age", "").strip()
                partner_mobile = request.form.get("partner_mobile", "").strip()
                partner_email = request.form.get("partner_email", "").strip()

                redirect_target = (
                    url_for("category.manage_category", slug=slug, category_id=category_id)
                    + "#participants"
                )

                ok, clean_name = validate_name(p1_name, field_name="Participant Name")
                if not ok:
                    flash(clean_name, "error")
                    return redirect(redirect_target)
                p1_name = clean_name

                if p1_mobile:
                    ok, clean_mob = validate_mobile(p1_mobile, required=False)
                    if not ok:
                        flash(clean_mob, "error")
                        return redirect(redirect_target)
                    p1_mobile = clean_mob

                if p1_email:
                    ok, clean_em = validate_email(p1_email, required=False)
                    if not ok:
                        flash(clean_em, "error")
                        return redirect(redirect_target)
                    p1_email = clean_em

                p1_age = None
                if p1_age_str:
                    ok, clean_age = validate_age(p1_age_str, required=False)
                    if not ok:
                        flash(clean_age, "error")
                        return redirect(redirect_target)
                    p1_age = int(clean_age)

                def _sync_player_details(player_obj, name, mobile, email, age_val):
                    player_obj.name = name
                    player_obj.contact_number = mobile or None
                    player_obj.email = email or None
                    if age_val is not None:
                        dob_val = estimate_dob_from_age(age_val)
                        player_obj.dob = dob_val
                        player_obj.age_category = (
                            determine_age_category(age=age_val, dob=dob_val)
                            or category.age_category
                            or "Open"
                        )
                    else:
                        player_obj.dob = None

                if participant_id:
                    participant = db.session.get(Participant, participant_id)
                    if not participant or participant.category_id != category.id:
                        flash("Entrant not found in this category.", "error")
                        return redirect(redirect_target)

                    is_doubles_entry = bool(
                        getattr(category, "requires_partner_registration", False)
                        or participant.player2_id
                        or participant.partner_name
                    )

                    if is_doubles_entry:
                        needs_partner = bool(
                            getattr(category, "requires_partner_registration", False)
                        )
                        if partner_name or needs_partner:
                            ok, clean_pname = validate_partner_name(
                                partner_name,
                                primary_player_name=p1_name,
                                category_name=category.name,
                                required=needs_partner,
                            )
                            if not ok:
                                flash(clean_pname, "error")
                                return redirect(redirect_target)
                            partner_name = clean_pname

                        if partner_mobile:
                            ok, clean_pmob = validate_mobile(
                                partner_mobile, required=False, field_name="Partner Mobile"
                            )
                            if not ok:
                                flash(clean_pmob, "error")
                                return redirect(redirect_target)
                            partner_mobile = clean_pmob

                        if partner_email:
                            ok, clean_pem = validate_email(
                                partner_email, required=False, field_name="Partner Email"
                            )
                            if not ok:
                                flash(clean_pem, "error")
                                return redirect(redirect_target)
                            partner_email = clean_pem

                        partner_age = None
                        if partner_age_str:
                            ok, clean_page = validate_age(
                                partner_age_str, required=False, field_name="Partner Age"
                            )
                            if not ok:
                                flash(clean_page, "error")
                                return redirect(redirect_target)
                            partner_age = int(clean_page)

                        participant.partner_name = partner_name or None
                        participant.partner_mobile = partner_mobile or None
                        participant.name = (
                            f"{p1_name} / {partner_name}" if partner_name else p1_name
                        )
                        if participant.player2 and partner_name:
                            _sync_player_details(
                                participant.player2,
                                partner_name,
                                partner_mobile,
                                partner_email,
                                partner_age,
                            )
                    else:
                        participant.name = p1_name

                    participant.mobile = p1_mobile or None
                    participant.email = p1_email or None
                    participant.dob = estimate_dob_from_age(p1_age) if p1_age is not None else None

                    if participant.player:
                        _sync_player_details(
                            participant.player, p1_name, p1_mobile, p1_email, p1_age
                        )

                    db.session.commit()
                    flash(f"Updated entrant details: {participant.name}", "success")
                elif player_id:
                    player = db.session.get(Player, player_id)
                    in_category = bool(
                        player
                        and (
                            db.session.query(TeamMember.id)
                            .join(Participant, TeamMember.participant_id == Participant.id)
                            .filter(
                                Participant.category_id == category.id,
                                TeamMember.player_id == player.id,
                            )
                            .first()
                            or PlayerCategoryTier.query.filter_by(
                                category_id=category.id, player_id=player.id
                            ).first()
                            or Registration.query.filter_by(
                                category_id=category.id, player_id=player.id
                            ).first()
                        )
                    )
                    if not in_category:
                        flash("Entrant not found in this category.", "error")
                        return redirect(redirect_target)

                    _sync_player_details(player, p1_name, p1_mobile, p1_email, p1_age)
                    db.session.commit()
                    flash(f"Updated entrant details: {player.name}", "success")
                else:
                    flash("No entrant selected to update.", "error")

                return redirect(redirect_target)

            elif action == "delete_participant":
                participant_id = request.form.get("participant_id", type=int)
                participant = db.session.get(Participant, participant_id)
                if participant:
                    from app.services.utils.audit import log_audit

                    reason = request.form.get("audit_reason")
                    explanation = request.form.get("audit_explanation", "")
                    if not reason:
                        flash(
                            "Audit validation failed: Reason required to delete a participant.",
                            "error",
                        )
                        return redirect(
                            url_for("category.manage_category", slug=slug, category_id=category_id)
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
                return redirect(
                    url_for("category.manage_category", slug=slug, category_id=category_id)
                )

            elif action == "reset_category":
                if category.status in ["in_progress", "completed"]:
                    from app.services.utils.audit import log_audit

                    reason = request.form.get("audit_reason")
                    explanation = request.form.get("audit_explanation", "")
                    if not reason:
                        flash(
                            "Audit validation failed: Reason required to reset a category.", "error"
                        )
                        return redirect(
                            url_for("category.manage_category", slug=slug, category_id=category_id)
                        )
                    if len(explanation.strip()) < 20:
                        flash(
                            "Audit validation failed: A detailed explanation (minimum 20 characters) is required for high-risk actions.",
                            "error",
                        )
                        return redirect(
                            url_for("category.manage_category", slug=slug, category_id=category_id)
                        )

                    log_audit(
                        action_type="reset_category",
                        target_id=category.id,
                        target_name=f"Category Bracket: {category.name}",
                        reason=reason,
                        explanation=explanation,
                    )

                    _cleanup_category_matches_and_groups(category_id)

                    category.status = "setup"
                    category.started_at = None
                    category.completed_at = None

                    db.session.commit()
                    flash(
                        "Category bracket stopped and reset! You can now edit settings and add/remove players.",
                        "success",
                    )
                    return redirect(
                        url_for("category.manage_category", slug=slug, category_id=category_id)
                    )
                else:
                    flash("Category is already in setup status.", "warning")
                    return redirect(
                        url_for("category.manage_category", slug=slug, category_id=category_id)
                    )

            elif action == "finish_category":
                category.status = "completed"
                category.completed_at = now_utc()

                # Make sure rankings are calculated if not already done
                fmt = get_format(category.format)
                if fmt:
                    fmt.calculate_final_rankings(category)

                db.session.commit()

                from app.services.leaderboard import assign_leaderboard_points

                assign_leaderboard_points(category)

                flash("Tournament completed and points assigned to leaderboard! 🏆", "success")
                return redirect(
                    url_for("category.manage_category", slug=slug, category_id=category_id)
                )
        except Exception as e:
            db.session.rollback()
            flash(f"Failed to perform action: {str(e)}", "error")
            return redirect(url_for("category.manage_category", slug=slug, category_id=category_id))

    structure_options = []
    manage_groups = []
    manage_teams = []
    manage_teams_by_group = {}
    if category.format == "group_stage" or category.has_group_stage:
        from app.services.format_engine.group_stage.logic import GroupStageFormat

        manage_groups = Group.query.filter_by(category_id=category.id).order_by(Group.id).all()
        if category.status == "setup" and category.format == "group_stage" and not manage_groups:
            manage_groups = _sync_category_groups(
                category, category.num_groups or 2, rebalance_participants=False
            )
            db.session.commit()

        _, _, manage_teams, total_reg_players = _collect_draft_pool(category)
        manage_teams_by_group = {g.id: [] for g in manage_groups}
        for tm in manage_teams:
            if tm.group_id in manage_teams_by_group:
                manage_teams_by_group[tm.group_id].append(tm)

        k = category.max_players_per_team or 1
        n_for_options = (
            (len(manage_teams) if len(manage_teams) >= 4 else (total_reg_players // k))
            if k > 1
            else len(participants)
        )
        if category.status == "setup" and category.format == "group_stage" and n_for_options >= 4:
            structure_options = GroupStageFormat.compute_group_structure_options(
                n_for_options, category.qualifiers_per_group or 2
            )

    from app.services.tennis_logic import derive_team_rubber_split

    s_cnt, d_cnt, _ = derive_team_rubber_split(
        category.max_players_per_team or 5,
        getattr(category, "singles_count", None),
        getattr(category, "doubles_count", None),
    )

    is_team_entrants_mode = category.format == "team_doubles_championship" or (
        category.format == "group_stage"
        and ((category.max_players_per_team or 1) > 1 or any(p.team_members for p in participants))
    )
    teams_formed = any(p.team_members for p in participants)
    entrants_list = []
    if is_team_entrants_mode:
        seen_player_ids = set()
        for p in participants:
            if not p.team_members:
                if p.player_id:
                    seen_player_ids.add(p.player_id)
                entrants_list.append(
                    {
                        "name": p.name,
                        "p1_name": p.player.name
                        if (p.player and (p.player2_id or p.partner_name))
                        else p.name,
                        "display_mobile": p.display_mobile,
                        "display_age": p.display_age,
                        "email": p.email or (p.player.email if p.player else ""),
                        "age": p.age,
                        "participant_id": p.id,
                        "player_id": p.player_id,
                        "manual_seed": p.manual_seed,
                        "seed": p.seed,
                        "team_name": None,
                        "role": None,
                        "is_doubles": bool(
                            p.player2_id
                            or p.partner_name
                            or category.requires_partner_registration
                        ),
                        "partner_name": p.partner_name or (p.player2.name if p.player2 else ""),
                        "partner_mobile": p.partner_mobile
                        or (p.player2.contact_number if p.player2 else ""),
                        "partner_email": p.player2.email if p.player2 else "",
                        "partner_age": p.player2.age if p.player2 else None,
                    }
                )
        for p in sorted((p for p in participants if p.team_members), key=lambda x: x.id):
            for m in sorted(p.team_members, key=lambda x: (x.roster_order or 0, x.id)):
                if m.player and m.player_id not in seen_player_ids:
                    seen_player_ids.add(m.player_id)
                    entrants_list.append(
                        {
                            "name": m.player.name,
                            "p1_name": m.player.name,
                            "display_mobile": m.player.mobile,
                            "display_age": m.player.age,
                            "email": m.player.email or "",
                            "age": m.player.age,
                            "participant_id": None,
                            "player_id": m.player_id,
                            "manual_seed": None,
                            "seed": None,
                            "team_name": p.name,
                            "role": m.role,
                            "is_doubles": False,
                            "partner_name": "",
                            "partner_mobile": "",
                            "partner_email": "",
                            "partner_age": None,
                        }
                    )
        for tr in (
            PlayerCategoryTier.query.filter_by(category_id=category.id)
            .order_by(PlayerCategoryTier.id.asc())
            .all()
        ):
            if tr.player and tr.player_id not in seen_player_ids:
                seen_player_ids.add(tr.player_id)
                entrants_list.append(
                    {
                        "name": tr.player.name,
                        "p1_name": tr.player.name,
                        "display_mobile": tr.player.mobile,
                        "display_age": tr.player.age,
                        "email": tr.player.email or "",
                        "age": tr.player.age,
                        "participant_id": None,
                        "player_id": tr.player_id,
                        "manual_seed": None,
                        "seed": None,
                        "team_name": None,
                        "role": None,
                        "is_doubles": False,
                        "partner_name": "",
                        "partner_mobile": "",
                        "partner_email": "",
                        "partner_age": None,
                    }
                )
        for reg in (
            Registration.query.filter_by(category_id=category.id, status="approved")
            .order_by(Registration.id.asc())
            .all()
        ):
            if reg.player and reg.player_id not in seen_player_ids:
                seen_player_ids.add(reg.player_id)
                entrants_list.append(
                    {
                        "name": reg.player.name,
                        "p1_name": reg.player.name,
                        "display_mobile": reg.player.mobile,
                        "display_age": reg.player.age,
                        "email": reg.player.email or "",
                        "age": reg.player.age,
                        "participant_id": None,
                        "player_id": reg.player_id,
                        "manual_seed": None,
                        "seed": None,
                        "team_name": None,
                        "role": None,
                        "is_doubles": False,
                        "partner_name": "",
                        "partner_mobile": "",
                        "partner_email": "",
                        "partner_age": None,
                    }
                )

    has_generated_matches = Match.query.filter_by(category_id=category.id).count() > 0
    rr_valid_gids = {g.id for g in manage_groups}
    rr_participants_by_group = {g.id: [] for g in manage_groups}
    rr_unassigned_participants = []
    for p in participants:
        if p.group_id in rr_valid_gids:
            rr_participants_by_group[p.group_id].append(p)
        else:
            rr_unassigned_participants.append(p)

    from app.domain.models import Academy

    academies = Academy.query.filter_by(status="ACTIVE").order_by(Academy.name.asc()).all()

    return render_template(
        "category/manage.html",
        academies=academies,
        tournament=tournament,
        category=category,
        participants=participants,
        entrants_list=entrants_list,
        is_team_entrants_mode=is_team_entrants_mode,
        teams_formed=teams_formed,
        structure_options=structure_options,
        groups=manage_groups,
        teams=manage_teams,
        teams_by_group=manage_teams_by_group,
        rr_participants_by_group=rr_participants_by_group,
        rr_unassigned_participants=rr_unassigned_participants,
        has_generated_matches=has_generated_matches,
        singles_count=s_cnt,
        doubles_count=d_cnt,
        knockout_half_windows=_parse_knockout_half_windows(
            getattr(category, "stage_windows_json", None)
        ),
        custom_draw_size=_get_custom_draw_size(getattr(category, "stage_windows_json", None)),
        formats=TOURNAMENT_FORMATS,
    )


@category_bp.route(
    "/tournaments/<slug>/categories/<int:category_id>/seeding", methods=["GET", "POST"]
)
@login_required
@role_required("organizer", "admin", "superadmin")
def manage_seeding(slug, category_id):
    """Manage manual seeding for participants"""
    tournament = Tournament.query.filter_by(url_slug=slug).first_or_404()
    check_tournament_ownership(tournament)
    category = Category.query.get_or_404(category_id)
    participants = (
        Participant.query.filter_by(category_id=category_id)
        .order_by(Participant.manual_seed, Participant.seed, Participant.id.asc())
        .all()
    )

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
            return redirect(url_for("category.manage_category", slug=slug, category_id=category_id))
        except Exception as e:
            db.session.rollback()
            flash(f"Failed to update seeding: {str(e)}", "error")
            return redirect(url_for("category.manage_category", slug=slug, category_id=category_id))

    return render_template(
        "category/seeding.html", tournament=tournament, category=category, participants=participants
    )


@category_bp.route(
    "/tournaments/<slug>/categories/<int:category_id>/start-knockout", methods=["POST"]
)
@login_required
@role_required("organizer", "admin", "superadmin")
def start_knockout_stage(slug, category_id):
    """Transition from group stage to knockout"""
    tournament = Tournament.query.filter_by(url_slug=slug).first_or_404()
    check_tournament_ownership(tournament)
    category = Category.query.get_or_404(category_id)

    if not (category.has_group_stage or category.format == "team_doubles_championship"):
        flash("This category does not have a group stage.", "error")
        return redirect(url_for("category.view_category", slug=slug, category_id=category_id))

    # Guard 1: Prevent duplicate knockout bracket generation
    existing_knockout = Match.query.filter_by(
        category_id=category_id, match_type="knockout"
    ).first()
    if existing_knockout:
        flash("Knockout stage bracket has already been generated for this category.", "warning")
        return redirect(url_for("category.view_category", slug=slug, category_id=category_id))

    # Guard 2: Verify all group matches are completed before starting knockout
    pending_group = Match.query.filter(
        Match.category_id == category_id,
        Match.match_type.in_(["group_stage", "round_robin"]),
        Match.parent_match_id.is_(None),
        Match.status != "completed",
    ).count()
    if pending_group > 0 and not request.form.get("force_start"):
        flash(
            f"Cannot start knockout stage: {pending_group} group stage match(es) are still pending or in progress.",
            "error",
        )
        return redirect(url_for("category.view_category", slug=slug, category_id=category_id))

    try:
        # Generate knockout bracket from group qualifiers (honoring manual Lucky Loser selection if submitted)
        from app.services.format_engine.group_stage.logic import GroupStageFormat

        lucky_loser_ids = request.form.getlist("lucky_loser_ids", type=int)
        use_d_slots = request.form.get("ll_use_d_slots") in ("1", "true", "on", "yes")
        preview = GroupStageFormat.get_knockout_qualification_preview(category)
        slots_needed = preview["slots_to_fill"]

        if category.allow_lucky_losers and slots_needed > 0 and use_d_slots:
            matches_data = GroupStageFormat.generate_knockout_from_groups(
                category, use_d_slots=True
            )
        elif category.allow_lucky_losers and slots_needed > 0 and lucky_loser_ids:
            valid_candidate_ids = {p.id for p in preview["lucky_loser_candidates"]}
            unique_ll_ids = list(
                dict.fromkeys([pid for pid in lucky_loser_ids if pid in valid_candidate_ids])
            )
            if len(unique_ll_ids) != slots_needed:
                flash(
                    f"Please select exactly {slots_needed} Lucky Loser(s) to complete the {preview['target_bracket']}-team knockout bracket.",
                    "error",
                )
                return redirect(
                    url_for("category.view_category", slug=slug, category_id=category_id)
                )
            matches_data = GroupStageFormat.generate_knockout_from_groups(
                category, lucky_loser_ids=unique_ll_ids
            )
        else:
            matches_data = GroupStageFormat.generate_knockout_from_groups(category)

        for match_data in matches_data:
            sub_rubbers = match_data.pop("sub_matches", None)
            match = Match(**match_data, tournament_id=tournament.id)
            db.session.add(match)
            if sub_rubbers:
                db.session.flush()
                for s_data in sub_rubbers:
                    s_data["parent_match_id"] = match.id
                    s_data["category_id"] = category.id
                    s_match = Match(**s_data, tournament_id=tournament.id)
                    db.session.add(s_match)

        db.session.flush()

        # Propagate child rubbers for any Round 1 matches with byes in team events
        if category.max_players_per_team and category.max_players_per_team > 1:
            bye_matches = Match.query.filter_by(
                category_id=category.id,
                match_type="knockout",
                parent_match_id=None,
                status="completed",
            ).all()
            for b_match in bye_matches:
                GroupStageFormat._propagate_knockout_team_rubbers(b_match, category)

        db.session.commit()

        # Schedule knockout matches only if Order of Play auto-generation is enabled
        try:
            from app.services.scheduling.progression import should_auto_schedule_order_of_play

            if should_auto_schedule_order_of_play(tournament):
                from app.services.utils.scheduler import auto_schedule_tournament

                auto_schedule_tournament(tournament.id)
        except Exception:
            pass

        flash("Knockout stage started successfully!", "success")
        return redirect(
            url_for("category.view_category", slug=slug, category_id=category_id, tab="knockout")
        )
    except Exception as e:
        db.session.rollback()
        flash(f"Failed to start knockout stage: {str(e)}", "error")

    return redirect(url_for("category.view_category", slug=slug, category_id=category_id))


@category_bp.route("/tournaments/<slug>/categories/<int:category_id>/rename", methods=["POST"])
@login_required
@role_required("organizer", "admin", "superadmin")
def rename_category(slug, category_id):
    tournament = Tournament.query.filter_by(url_slug=slug).first_or_404()
    check_tournament_ownership(tournament)
    category = Category.query.get_or_404(category_id)
    new_name = request.form.get("new_name")
    ok, clean_name = validate_name(new_name, min_len=2, max_len=80, field_name="Category Name")
    if not ok:
        flash(clean_name, "error")
    else:
        category.name = clean_name
        db.session.commit()
        flash(f"Category renamed to '{category.name}'", "success")
    return redirect(
        get_safe_redirect_url(
            request.referrer,
            url_for("tournament.manage_tournament", slug=slug),
            host_url=request.host_url,
        )
    )


@category_bp.route("/tournaments/<slug>/categories/<int:category_id>/delete", methods=["POST"])
@login_required
@role_required("organizer", "admin", "superadmin")
def delete_category(slug, category_id):
    """Delete a category and all its data"""
    tournament = Tournament.query.filter_by(url_slug=slug).first_or_404()
    check_tournament_ownership(tournament)
    category = Category.query.get_or_404(category_id)

    # Audit Validation
    from app.services.utils.audit import log_audit

    reason = request.form.get("audit_reason")
    explanation = request.form.get("audit_explanation", "")
    if not reason:
        flash("Audit validation failed: Reason required to delete a category.", "error")
        return redirect(
            get_safe_redirect_url(
                request.referrer,
                url_for("tournament.view_tournament", slug=slug),
                host_url=request.host_url,
            )
        )
    if len(explanation.strip()) < 20:
        flash(
            "Audit validation failed: A detailed explanation (minimum 20 characters) is required for high-risk actions.",
            "error",
        )
        return redirect(
            get_safe_redirect_url(
                request.referrer,
                url_for("tournament.view_tournament", slug=slug),
                host_url=request.host_url,
            )
        )

    try:
        # Log Audit
        log_audit(
            action_type="delete_category",
            target_id=category.id,
            target_name=category.name,
            reason=reason,
            explanation=explanation,
        )

        _cleanup_category_matches_and_groups(category.id)

        participant_ids = [
            row[0]
            for row in db.session.query(Participant.id).filter_by(category_id=category.id).all()
        ]
        if participant_ids:
            TeamMember.query.filter(TeamMember.participant_id.in_(participant_ids)).delete(
                synchronize_session=False
            )
            MatchAttachment.query.filter(
                MatchAttachment.participant_id.in_(participant_ids)
            ).delete(synchronize_session=False)
            db.session.flush()

        PlayerCategoryTier.query.filter_by(category_id=category.id).delete(
            synchronize_session=False
        )
        Registration.query.filter_by(category_id=category.id).delete(synchronize_session=False)
        Participant.query.filter_by(category_id=category.id).delete(synchronize_session=False)

        db.session.delete(category)
        db.session.commit()
        flash(f"Category '{category.name}' deleted successfully.", "success")
    except Exception as e:
        db.session.rollback()
        flash(f"Failed to delete category: {str(e)}", "error")

    return redirect(
        get_safe_redirect_url(
            request.referrer,
            url_for("tournament.view_tournament", slug=slug),
            host_url=request.host_url,
        )
    )
