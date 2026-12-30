from app.domain.models import (
    Academy,
    AcademyMember,
    Category,
    Match,
    Participant,
    Player,
    PlayerTournamentRecord,
    db,
)


def _draw_size_multiplier(draw_size: int) -> float:
    """Scale points by effective draw size so small draws do not inflate rankings."""
    if draw_size <= 8:
        return 0.40
    if draw_size <= 16:
        return 0.65
    if draw_size <= 32:
        return 0.85
    return 1.00


def _is_placeholder_participant(participant: Participant) -> bool:
    if not participant:
        return True
    if getattr(participant, "is_bye", False):
        return True
    name_l = (participant.name or "").strip().lower()
    if name_l in ("tbd", "bye", "") or name_l.startswith("dummy") or name_l.startswith("tbd"):
        return True
    if participant.player and getattr(participant.player, "is_dummy", False):
        return True
    return False


def _knockout_stage_from_rank(rank: int | None, has_third_place: bool) -> tuple[str, int]:
    if rank == 1:
        return "Winner", 650
    if rank == 2:
        return "Runner-Up", 400
    if rank == 3:
        return ("3rd Place", 275) if has_third_place else ("Semi-Final", 250)
    if rank == 4:
        return "Semi-Final", 250
    if rank and rank <= 8:
        return "Quarter-Final", 160
    if rank and rank <= 16:
        return "Round of 16", 100
    if rank and rank <= 32:
        return "Round of 32", 60
    if rank and rank <= 64:
        return "Round of 64", 30
    return "Round 1", 40


def _knockout_stage_from_round_diff(diff: int) -> tuple[str, int]:
    if diff <= 0:
        return "Runner-Up", 400
    if diff == 1:
        return "Semi-Final", 250
    if diff == 2:
        return "Quarter-Final", 160
    if diff == 3:
        return "Round of 16", 100
    if diff == 4:
        return "Round of 32", 60
    if diff == 5:
        return "Round of 64", 30
    return "Round 1", 40


def assign_leaderboard_points(category, commit: bool = True):
    """
    Assign draw-size-scaled, format-aware leaderboard points for a completed category.
    Supports Singles, Doubles, Team Doubles Championship, and Group Stage / Round Robin,
    and updates existing auto-assigned records idempotently without touching manual points.
    """
    all_participants = Participant.query.filter_by(category_id=category.id).all()
    active_participants = [p for p in all_participants if not _is_placeholder_participant(p)]
    draw_size = max(1, len(active_participants))
    draw_mult = _draw_size_multiplier(draw_size)

    top_matches = Match.query.filter_by(category_id=category.id, parent_match_id=None).all()
    group_matches = [m for m in top_matches if m.match_type in ("group_stage", "round_robin")]
    ko_matches = [m for m in top_matches if m.match_type not in ("group_stage", "round_robin")]

    real_wins_by_pid: dict[int, int] = {}
    group_wins_by_pid: dict[int, int] = {}
    for m in top_matches:
        if m.status != "completed" or getattr(m, "is_bye", False) or not m.winner_id:
            continue
        real_wins_by_pid[m.winner_id] = real_wins_by_pid.get(m.winner_id, 0) + 1
        if m.match_type in ("group_stage", "round_robin"):
            group_wins_by_pid[m.winner_id] = group_wins_by_pid.get(m.winner_id, 0) + 1

    has_third_place = any(
        m.status == "completed"
        and (m.match_type == "third_place" or getattr(m, "bracket_type", None) == "third_place")
        for m in ko_matches
    )
    ko_participant_ids = {
        pid
        for m in ko_matches
        for pid in (m.participant1_id, m.participant2_id)
        if pid is not None
    }
    main_ko_rounds = [
        m.round or 1
        for m in ko_matches
        if m.match_type != "third_place" and getattr(m, "bracket_type", None) != "third_place"
    ]
    max_ko_round = max(main_ko_rounds) if main_ko_rounds else 1

    highest_ko_round_by_pid: dict[int, int] = {}
    for m in ko_matches:
        if m.match_type == "third_place" or getattr(m, "bracket_type", None) == "third_place":
            continue
        r_num = m.round or 1
        for pid in (m.participant1_id, m.participant2_id):
            if pid and r_num > highest_ko_round_by_pid.get(pid, 0):
                highest_ko_round_by_pid[pid] = r_num

    # Active players who played in at least one completed team rubber
    completed_rubbers = (
        Match.query.filter(
            Match.category_id == category.id,
            Match.parent_match_id.isnot(None),
            Match.status == "completed",
        ).all()
    )
    active_rubber_player_ids: set[int] = set()
    for rb in completed_rubbers:
        for attr in ("p1_player1_id", "p1_player2_id", "p2_player1_id", "p2_player2_id"):
            val = getattr(rb, attr, None)
            if val:
                active_rubber_player_ids.add(val)

    is_multi_stage = category.format in (
        "round_robin",
        "group_stage",
        "team_doubles_championship",
    )

    for participant in active_participants:
        rank = participant.final_rank
        g_wins = min(group_wins_by_pid.get(participant.id, 0), 3)
        win_bonus = int(g_wins * 15 * draw_mult + 0.5) if (group_matches and g_wins > 0) else 0

        if is_multi_stage and ko_matches:
            if participant.id not in ko_participant_ids:
                round_reached = f"Group Stage ({g_wins}W)" if g_wins > 0 else "Group Stage"
                base_pts = 40
            elif rank:
                round_reached, base_pts = _knockout_stage_from_rank(rank, has_third_place)
            else:
                highest_r = highest_ko_round_by_pid.get(participant.id, 1)
                round_reached, base_pts = _knockout_stage_from_round_diff(
                    max_ko_round - highest_r
                )
        elif category.format in ("round_robin", "doubles_round_robin"):
            from app.services.format_engine.round_robin.logic import is_single_group_round_robin

            single_group_rr = is_single_group_round_robin(category)
            if rank == 1:
                round_reached, base_pts = "Winner", 650
            elif rank == 2:
                round_reached, base_pts = "Runner-Up", 400
            elif rank == 3 or (rank == 4 and not single_group_rr):
                round_reached, base_pts = "Semi-Final", 250
            else:
                round_reached = f"Group Stage ({g_wins}W)" if g_wins > 0 else "Group Stage"
                base_pts = 40
        else:
            if rank == 1:
                round_reached, base_pts = "Winner", 650
            elif real_wins_by_pid.get(participant.id, 0) == 0:
                round_reached, base_pts = "Round 1", 40
            else:
                round_reached, base_pts = _knockout_stage_from_rank(rank, has_third_place)

        full_points = int(base_pts * draw_mult + 0.5) + win_bonus

        # Resolve player shares: team_members first, else singles/doubles
        team_members = list(getattr(participant, "team_members", []) or [])
        player_shares: list[tuple[int, float]] = []
        if team_members:
            tm_player_ids = [tm.player_id for tm in team_members if tm.player_id]
            active_in_team = [pid for pid in tm_player_ids if pid in active_rubber_player_ids]
            for pid in tm_player_ids:
                share = 1.0 if (not active_in_team or pid in active_in_team) else 0.5
                player_shares.append((pid, share))
        else:
            if participant.player_id:
                player_shares.append((participant.player_id, 1.0))
            if participant.player2_id and participant.player2_id != participant.player_id:
                player_shares.append((participant.player2_id, 1.0))

        for p_id, share in player_shares:
            player = db.session.get(Player, p_id)
            if not player or getattr(player, "is_dummy", False):
                continue

            earned_pts = round(full_points * share)
            tournament_display_name = f"{category.tournament.name} - {category.name}"

            if category.format == "doubles_elimination" and participant.player2_id:
                partner_id = (
                    participant.player2_id
                    if p_id == participant.player_id
                    else participant.player_id
                )
                partner = db.session.get(Player, partner_id)
                if partner:
                    tournament_display_name += f" (Partner: {partner.name})"

            existing = PlayerTournamentRecord.query.filter_by(
                player_id=player.id,
                tournament_name=tournament_display_name,
                is_manual=False,
            ).first()

            if existing:
                old_pts = existing.points_earned or 0
                existing.round_reached = round_reached
                existing.points_earned = earned_pts
                player.total_points = max(0, (player.total_points or 0) + (earned_pts - old_pts))
            else:
                record = PlayerTournamentRecord(
                    player_id=player.id,
                    tournament_name=tournament_display_name,
                    level="Regular",
                    round_reached=round_reached,
                    points_earned=earned_pts,
                    is_manual=False,
                )
                player.total_points = (player.total_points or 0) + earned_pts
                db.session.add(record)

    if commit:
        db.session.commit()


def recalculate_all_leaderboard_points() -> dict[str, int]:
    """
    Re-evaluate all completed categories with the draw-scaled, format-aware points engine
    and reconcile every player's total_points from their PlayerTournamentRecord rows
    (preserving all manual adjustments where is_manual=True).
    """
    completed_categories = (
        Category.query.filter_by(status="completed").order_by(Category.id.asc()).all()
    )
    for cat in completed_categories:
        if cat.tournament:
            assign_leaderboard_points(cat, commit=False)

    db.session.flush()

    totals_by_player = dict(
        db.session.query(
            PlayerTournamentRecord.player_id,
            db.func.coalesce(db.func.sum(PlayerTournamentRecord.points_earned), 0),
        )
        .group_by(PlayerTournamentRecord.player_id)
        .all()
    )

    updated_players = 0
    for player in Player.query.all():
        new_total = round(totals_by_player.get(player.id, 0) or 0)
        if (player.total_points or 0) != new_total:
            player.total_points = new_total
            updated_players += 1

    db.session.commit()
    return {
        "categories_recalculated": len(completed_categories),
        "players_updated": updated_players,
    }


def _adjust_live_player_stats(match, delta: int, commit: bool = True) -> None:
    """Apply +1 (complete) or -1 (reverse) to players' matches_played / won / lost."""
    if not match or not match.winner_id:
        return
    for participant_id in (match.participant1_id, match.participant2_id):
        if not participant_id:
            continue
        participant = db.session.get(Participant, participant_id)
        if not participant:
            continue
        player_ids = [pid for pid in (participant.player_id, participant.player2_id) if pid]
        for p_id in player_ids:
            player = db.session.get(Player, p_id)
            if not player:
                continue
            player.matches_played = max(0, (player.matches_played or 0) + delta)
            if participant.id == match.winner_id:
                player.matches_won = max(0, (player.matches_won or 0) + delta)
            else:
                player.matches_lost = max(0, (player.matches_lost or 0) + delta)
            db.session.add(player)
    if commit:
        db.session.commit()


def update_live_player_stats(match, commit: bool = True):
    """
    Called when a match completes to instantly update the global player's
    matches won/lost stats.
    """
    _adjust_live_player_stats(match, delta=1, commit=commit)


def reverse_live_player_stats(match, commit: bool = False):
    """Reverse live player stats when a completed match is reset or wiped."""
    _adjust_live_player_stats(match, delta=-1, commit=commit)


def calculate_combined_round_robin_standings(category_id):
    """
    For Round Robin categories that do NOT have a knockout stage,
    the final rankings are determined by taking all participants from all groups,
    and sorting them by matches won (Priority 1), H2H, mini-league set/game difference,
    points, and seed. This sets final_rank on the Participant objects.
    """
    from app.domain.models import Category
    from app.services.format_engine.round_robin.logic import RoundRobinFormat

    category = db.session.get(Category, category_id)
    if category:
        RoundRobinFormat.calculate_final_rankings(category)
        return (
            Participant.query.filter_by(category_id=category_id)
            .order_by(Participant.final_rank)
            .all()
        )

    participants = Participant.query.filter_by(category_id=category_id).all()
    sorted_participants = sorted(
        participants,
        key=lambda p: (p.group_wins or 0, p.group_points or 0, -(p.manual_seed or 9999)),
        reverse=True,
    )

    for i, p in enumerate(sorted_participants):
        p.final_rank = i + 1

    db.session.commit()
    return sorted_participants


def recalculate_all_group_stats(category_id):
    """
    Recalculates group_wins, group_losses, and group_points for all participants in a category
    by tallying up all completed group_stage and round_robin matches.
    If match scores are numeric (e.g. 11, 5), they are added to group_points.
    Otherwise (e.g. tennis sets), winner gets 3 points.
    """
    participants = Participant.query.filter_by(category_id=category_id).all()

    # Reset stats
    for p in participants:
        p.group_wins = 0
        p.group_losses = 0
        p.group_points = 0
        p.group_points_conceded = 0
        p.group_point_diff = 0

    matches = Match.query.filter(
        Match.category_id == category_id,
        Match.match_type.in_(["group_stage", "round_robin"]),
        Match.parent_match_id.is_(None),
        Match.status == "completed",
    ).all()

    for match in matches:
        if not match.winner_id:
            continue

        p1 = next((p for p in participants if p.id == match.participant1_id), None)
        p2 = next((p for p in participants if p.id == match.participant2_id), None)

        if not p1 or not p2:
            continue
        if getattr(p1, "withdrawal_status", None) or getattr(p2, "withdrawal_status", None):
            continue

        winner = p1 if match.winner_id == p1.id else p2
        loser = p2 if match.winner_id == p1.id else p1

        winner.group_wins += 1
        loser.group_losses += 1

        # Try to parse scores as integers to accumulate points
        try:
            s1 = int(match.score1) if match.score1 is not None else 0
            s2 = int(match.score2) if match.score2 is not None else 0

            if winner.id == p1.id:
                winner.group_points += s1
                winner.group_points_conceded += s2
                loser.group_points += s2
                loser.group_points_conceded += s1
            else:
                winner.group_points += s2
                winner.group_points_conceded += s1
                loser.group_points += s1
                loser.group_points_conceded += s2
        except (ValueError, TypeError):
            # Fallback for standard tennis sets: 3 points for win
            winner.group_points += 3

        winner.group_point_diff = (winner.group_points or 0) - (winner.group_points_conceded or 0)
        loser.group_point_diff = (loser.group_points or 0) - (loser.group_points_conceded or 0)

    db.session.commit()


def get_qualified_leaderboard_query(category_filter=None, gender_filter=None, academy_filter=None):
    """
    Unified query helper for SSR and REST API leaderboard.
    A player is qualified if they have earned ranking points (> 0)
    or have actively registered/participated in a tournament.
    Excludes dummy/placeholder players and unqualified zero-history accounts.
    """
    from sqlalchemy import desc

    registered_p1 = db.session.query(Participant.player_id).filter(
        Participant.player_id.isnot(None)
    )
    registered_p2 = db.session.query(Participant.player2_id).filter(
        Participant.player2_id.isnot(None)
    )

    qualification_filter = db.or_(
        Player.total_points > 0,
        Player.matches_played > 0,
        Player.id.in_(registered_p1),
        Player.id.in_(registered_p2),
    )

    query = Player.query.filter(
        qualification_filter, ~Player.name.ilike("Dummy%"), ~Player.name.ilike("TBD%")
    )

    if category_filter and category_filter != "All":
        query = query.filter_by(age_category=category_filter)
    if gender_filter and gender_filter != "All":
        query = query.filter_by(gender=gender_filter)
    if academy_filter and academy_filter != "All":
        clean_acad = academy_filter.strip()
        member_user_ids = (
            db.session.query(AcademyMember.user_id)
            .join(Academy, AcademyMember.academy_id == Academy.id)
            .filter(
                AcademyMember.membership_status == "ACTIVE",
                db.func.lower(Academy.name) == clean_acad.lower(),
            )
        )
        query = query.filter(
            db.or_(
                db.func.lower(Player.academy) == clean_acad.lower(),
                Player.user_id.in_(member_user_ids),
            )
        )

    return query.order_by(desc(Player.total_points), desc(Player.matches_won), Player.name)
