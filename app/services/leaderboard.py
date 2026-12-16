from app.domain.models import db, Player, PlayerTournamentRecord, Match, Participant, Academy, AcademyMember


def assign_leaderboard_points(category):
    # Find all participants with a player_id
    participants = (
        Participant.query.filter_by(category_id=category.id)
        .filter(Participant.player_id.isnot(None))
        .all()
    )

    for participant in participants:
        player_ids = [participant.player_id]
        if participant.player2_id:
            player_ids.append(participant.player2_id)

        for p_id in player_ids:
            player = db.session.get(Player, p_id)
            if not player:
                continue

            rank = participant.final_rank
            points = 0
            round_reached = "Participant"

            if rank == 1:
                points = 650
                round_reached = "Winner"
            elif rank == 2:
                points = 400
                round_reached = "Runner-Up"
            elif rank in [3, 4]:
                points = 250
                round_reached = "Semi-Final"
            elif rank and rank <= 8:
                points = 160
                round_reached = "Quarter-Final"
            elif rank and rank <= 16:
                points = 100
                round_reached = "Round 4"
            elif rank and rank <= 32:
                points = 60
                round_reached = "Round 3"
            elif rank and rank <= 64:
                points = 30
                round_reached = "Round 2"
            else:
                points = 10
                round_reached = "Round 1"

            tournament_display_name = category.tournament.name + " - " + category.name

            if category.format == "doubles_elimination" and participant.player2_id:
                partner_id = (
                    participant.player2_id
                    if p_id == participant.player_id
                    else participant.player_id
                )
                partner = db.session.get(Player, partner_id)
                if partner:
                    tournament_display_name += f" (Partner: {partner.name})"

            record = PlayerTournamentRecord(
                player_id=player.id,
                tournament_name=tournament_display_name,
                level="Regular",
                round_reached=round_reached,
                points_earned=points,
                is_manual=False,
            )

            player.total_points += points
            # Live stats now handle matches_won/lost/played dynamically

            db.session.add(record)

    db.session.commit()


def update_live_player_stats(match):
    """
    Called when a match completes to instantly update the global player's
    matches won/lost stats and award points for the win.
    """
    for participant_id in [match.participant1_id, match.participant2_id]:
        if not participant_id:
            continue

        participant = db.session.get(Participant, participant_id)
        if participant:
            player_ids = []
            if participant.player_id:
                player_ids.append(participant.player_id)
            if participant.player2_id:
                player_ids.append(participant.player2_id)

            for p_id in player_ids:
                player = db.session.get(Player, p_id)
                if player:
                    player.matches_played += 1
                    if participant.id == match.winner_id:
                        player.matches_won += 1
                    else:
                        player.matches_lost += 1

                    db.session.add(player)

    db.session.commit()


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
