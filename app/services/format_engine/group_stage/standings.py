"""Group Stage standings, cross-group ranking, and knockout qualification preview."""

from functools import cmp_to_key

from app.domain.models import Group, Match, Participant, db


class GroupStageStandingsMixin:
    @classmethod
    def calculate_final_rankings(cls, category):
        from app.services.format_engine.single_elimination.logic import SingleEliminationFormat

        SingleEliminationFormat.calculate_final_rankings(category)

    @classmethod
    def calculate_group_standings(cls, group_id):
        """
        Calculate group standings compliant with tournament designer Section 3 rules:
        1. Fixtures won (group_wins)
        2. If 2 teams tied: Head-to-head match result
        3. If 3+ teams tied: Mini-table among tied teams (Differential -> Total Points/Games)
        4. Overall Differential (Points or Games)
        5. Total Points / Games Won (group_points)
        6. Seed / Coin toss / Playoff
        """
        from app.services.format_engine.round_robin.logic import RoundRobinFormat

        participants = Participant.query.filter_by(group_id=group_id).all()
        if not participants:
            return []

        group_obj = db.session.get(Group, group_id)
        category = group_obj.category if group_obj else None
        scoring_mode = getattr(category, "scoring_format", "games") or "games"
        is_team_event = bool(
            category and category.max_players_per_team and category.max_players_per_team > 1
        )

        participant_map = {p.id: p for p in participants}

        for p in participants:
            p.group_wins = 0
            p.group_losses = 0
            p.group_points = 0
            p.group_points_conceded = 0
            p.group_point_diff = 0
            p.group_sets_won = 0
            p.group_sets_lost = 0
            p._games_conceded = 0
            p._h2h = {}

        # Look at completed parent fixtures in this group
        matches = Match.query.filter(
            Match.group_id == group_id,
            Match.match_type.in_(["group_stage", "round_robin"]),
            Match.parent_match_id.is_(None),
        ).all()

        completed_matches = []
        resolved_winner_by_match = {}
        for match in matches:
            if match.status != "completed":
                continue
            winner_id = match.winner_id
            if not winner_id and match.score1 is not None and match.score2 is not None:
                try:
                    s1 = int(match.score1)
                    s2 = int(match.score2)
                    if s1 > s2:
                        winner_id = match.participant1_id
                    elif s2 > s1:
                        winner_id = match.participant2_id
                except (ValueError, TypeError):
                    pass

            # Also check sub_matches (rubbers) if match.score1 is not populated
            if not winner_id and match.sub_matches:
                p1_total = 0
                p2_total = 0
                all_have_scores = True
                for sm in match.sub_matches:
                    if sm.score1 is not None and sm.score2 is not None:
                        try:
                            # Parse single game score e.g. "6" or format like "6-1"
                            p1_games = int(str(sm.score1).split("-")[0]) if sm.score1 else 0
                            p2_games = int(str(sm.score2).split("-")[0]) if sm.score2 else 0
                            p1_total += p1_games
                            p2_total += p2_games
                        except (ValueError, TypeError):
                            all_have_scores = False
                    else:
                        all_have_scores = False
                if all_have_scores and (p1_total > 0 or p2_total > 0):
                    match.score1 = str(p1_total)
                    match.score2 = str(p2_total)
                    if p1_total > p2_total:
                        winner_id = match.participant1_id
                    elif p2_total > p1_total:
                        winner_id = match.participant2_id

            if winner_id:
                completed_matches.append(match)
                resolved_winner_by_match[match.id] = winner_id
                p1 = participant_map.get(match.participant1_id)
                p2 = participant_map.get(match.participant2_id)
                if p1 and p2:
                    p1._h2h[p2.id] = 1 if winner_id == p1.id else -1
                    p2._h2h[p1.id] = 1 if winner_id == p2.id else -1

        stats_list = []
        for p in participants:
            p_matches = [
                m
                for m in completed_matches
                if m.participant1_id == p.id or m.participant2_id == p.id
            ]

            wins = sum(1 for m in p_matches if resolved_winner_by_match.get(m.id) == p.id)
            losses = sum(1 for m in p_matches if resolved_winner_by_match.get(m.id) != p.id)

            pts_w, pts_l = 0, 0
            sets_w, sets_l = 0, 0
            games_w, games_l = 0, 0

            for m in p_matches:
                if is_team_event:
                    is_p1 = m.participant1_id == p.id
                    try:
                        s1 = int(m.score1) if m.score1 is not None else 0
                        s2 = int(m.score2) if m.score2 is not None else 0
                    except (ValueError, TypeError):
                        s1 = 3 if m.winner_id == m.participant1_id else 0
                        s2 = 3 if m.winner_id == m.participant2_id else 0
                    gw = s1 if is_p1 else s2
                    gl = s2 if is_p1 else s1
                    games_w += gw
                    games_l += gl
                    pts_w += gw
                    pts_l += gl
                    sets_w += 1 if resolved_winner_by_match.get(m.id) == p.id else 0
                    sets_l += 0 if resolved_winner_by_match.get(m.id) == p.id else 1
                else:
                    sw, sl, gw, gl, pw, pl, _ = RoundRobinFormat.parse_match_score(
                        m, p.id, category=category
                    )
                    sets_w += sw
                    sets_l += sl
                    games_w += gw
                    games_l += gl
                    pts_w += pw
                    pts_l += pl

            p.group_wins = wins
            p.group_losses = losses
            p.group_points = pts_w if scoring_mode == "points" else games_w
            p.group_points_conceded = pts_l if scoring_mode == "points" else games_l
            p.group_point_diff = (
                (pts_w - pts_l) if scoring_mode == "points" else (games_w - games_l)
            )
            p.group_sets_won = sets_w
            p.group_sets_lost = sets_l
            p._games_conceded = p.group_points_conceded
            p._game_diff = p.group_point_diff

            stats_list.append(
                {
                    "participant": p,
                    "played": len(p_matches),
                    "wins": wins,
                    "losses": losses,
                    "points": p.group_points,
                    "display_pts": wins * 3,
                    "points_won": pts_w,
                    "points_lost": pts_l,
                    "point_diff": pts_w - pts_l,
                    "sets_won": sets_w,
                    "sets_lost": sets_l,
                    "set_diff": sets_w - sets_l,
                    "games_won": games_w,
                    "games_lost": games_l,
                    "game_diff": games_w - games_l,
                    "tiebreak": "—",
                }
            )

        if is_team_event:
            is_tdc = bool(category and category.format == "team_doubles_championship")

            def compare_teams(a, b):
                if is_tdc:
                    if a.group_points != b.group_points:
                        return 1 if a.group_points > b.group_points else -1
                    h2h = getattr(a, "_h2h", {}).get(b.id)
                    if h2h is not None and h2h != 0:
                        return h2h
                    a_diff = a.group_points - getattr(a, "_games_conceded", 0)
                    b_diff = b.group_points - getattr(b, "_games_conceded", 0)
                    if a_diff != b_diff:
                        return 1 if a_diff > b_diff else -1
                    if a.group_wins != b.group_wins:
                        return 1 if a.group_wins > b.group_wins else -1
                    if a.group_losses != b.group_losses:
                        return 1 if a.group_losses < b.group_losses else -1
                    return 0

                if a.group_wins != b.group_wins:
                    return 1 if a.group_wins > b.group_wins else -1
                if a.group_points != b.group_points:
                    return 1 if a.group_points > b.group_points else -1
                h2h = getattr(a, "_h2h", {}).get(b.id)
                if h2h is not None and h2h != 0:
                    return h2h
                a_diff = a.group_points - getattr(a, "_games_conceded", 0)
                b_diff = b.group_points - getattr(b, "_games_conceded", 0)
                if a_diff != b_diff:
                    return 1 if a_diff > b_diff else -1
                if a.group_losses != b.group_losses:
                    return 1 if a.group_losses < b.group_losses else -1
                return 0

            final_ordered_participants = sorted(
                participants, key=cmp_to_key(compare_teams), reverse=True
            )
            final_ordered = [{"participant": p} for p in final_ordered_participants]
        else:
            # Standard Lawn Tennis Tournament Rules:
            # 1. Matches won
            # 2. H2H (2-way)
            # 3. Mini-table for 3-way
            # 4. Overall Diff
            # 5. Total Scored
            stats_list.sort(key=lambda s: -s["wins"])

            # Group tied participants by wins
            tied_groups = []
            cur_grp = []
            last_wins = None
            for s in stats_list:
                if last_wins is None or s["wins"] == last_wins:
                    cur_grp.append(s)
                else:
                    tied_groups.append(cur_grp)
                    cur_grp = [s]
                last_wins = s["wins"]
            if cur_grp:
                tied_groups.append(cur_grp)

            final_ordered = []
            for grp in tied_groups:
                if len(grp) == 1:
                    final_ordered.append(grp[0])
                else:
                    final_ordered.extend(
                        RoundRobinFormat.break_round_robin_tie(
                            grp, completed_matches, scoring_mode=scoring_mode, category=category
                        )
                    )

        group_label = group_obj.name if group_obj else f"Group {group_id}"
        group_size = len(participants)
        standings = []
        for rank_idx, s in enumerate(final_ordered, start=1):
            p = s["participant"]
            p._matches_played = s.get("played", (p.group_wins or 0) + (p.group_losses or 0))
            p._group_size = group_size
            p._group_rank = rank_idx
            p._group_name = group_label
            diff = p.group_point_diff or 0
            mp = p._matches_played
            p._win_rate = round((p.group_wins or 0) / mp, 4) if mp > 0 else 0.0
            p._avg_diff = round(diff / mp, 2) if mp > 0 else 0.0
            p._avg_points = round((p.group_points or 0) / mp, 2) if mp > 0 else 0.0
            p._game_diff = diff
            standings.append(p)

        db.session.commit()
        return standings

    @staticmethod
    def _cross_group_sort_key(
        participant,
        is_uneven_groups=False,
        include_group_rank=False,
        prioritize_points=False,
    ):
        """
        Return comparable sort key across groups.
        When group sizes differ (e.g., 4+4+3), normalizes win rate, differential, and points per tie played.
        When include_group_rank=True, prioritizes finishing rank inside the group (e.g., 3rd before 4th).
        """
        pts = participant.group_points or 0
        wins = participant.group_wins or 0
        losses = participant.group_losses or 0
        conceded = getattr(participant, "_games_conceded", 0)
        diff = pts - conceded
        mp = getattr(participant, "_matches_played", wins + losses)

        if is_uneven_groups and mp > 0:
            if prioritize_points:
                metrics = (
                    round(pts / mp, 6),
                    round(diff / mp, 6),
                    round(wins / mp, 6),
                    pts,
                    diff,
                    wins,
                    -losses,
                )
            else:
                metrics = (
                    round(wins / mp, 6),
                    round(diff / mp, 6),
                    round(pts / mp, 6),
                    pts,
                    wins,
                    -losses,
                )
        elif is_uneven_groups:
            metrics = (0.0, 0.0, 0.0, pts, wins, -losses)
        else:
            metrics = (pts, diff, wins, -losses)

        if include_group_rank:
            rank_score = -getattr(participant, "_group_rank", 999)
            return (rank_score, *metrics)
        return metrics

    @classmethod
    def get_knockout_qualification_preview(cls, category):
        """
        Inspect finalized/current group standings and compute direct qualifiers,
        knockout target bracket size, Lucky Loser slots, and sorted LL candidates.
        """
        qualifiers_per_group = category.qualifiers_per_group or 2
        groups = Group.query.filter_by(category_id=category.id).order_by(Group.id).all()

        direct_qualifiers = []
        non_qualifiers = []
        group_sizes = []

        for group in groups:
            standings = cls.calculate_group_standings(group.id)
            group_sizes.append(len(standings))
            direct_qualifiers.extend(standings[:qualifiers_per_group])
            non_qualifiers.extend(standings[qualifiers_per_group:])

        is_uneven = len(set(group_sizes)) > 1
        direct_count = len(direct_qualifiers)
        target_bracket = cls.compute_target_bracket_size(direct_count)
        extra_needed = max(0, target_bracket - direct_count)

        is_tdc = bool(category and category.format == "team_doubles_championship")
        candidates_sorted = sorted(
            non_qualifiers,
            key=lambda p: cls._cross_group_sort_key(
                p,
                is_uneven_groups=is_uneven,
                include_group_rank=True,
                prioritize_points=is_tdc,
            ),
            reverse=True,
        )

        if category.allow_lucky_losers and extra_needed > 0 and candidates_sorted:
            slots_to_fill = min(len(candidates_sorted), extra_needed)
            byes_count = max(0, extra_needed - slots_to_fill)
        else:
            slots_to_fill = 0
            byes_count = extra_needed

        recommended_ll_ids = [p.id for p in candidates_sorted[:slots_to_fill]]

        return {
            "groups": groups,
            "group_sizes": group_sizes,
            "is_uneven_groups": is_uneven,
            "qualifiers_per_group": qualifiers_per_group,
            "direct_qualifiers": direct_qualifiers,
            "lucky_loser_candidates": candidates_sorted,
            "recommended_ll_ids": recommended_ll_ids,
            "target_bracket": target_bracket,
            "slots_to_fill": slots_to_fill,
            "byes_count": byes_count,
        }
