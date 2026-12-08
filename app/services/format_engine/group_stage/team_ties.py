"""Group Stage team rubber generation, match advancement, and knockout tie propagation."""

from app.services.utils.time_utils import now_ist

from app.domain.models import Match, Participant, db
from app.services.tennis_logic import calculate_team_fixture_status, derive_team_rubber_split


class GroupStageTeamTieMixin:
    @classmethod
    def _build_team_rubbers(
        cls,
        category,
        group_id,
        round_num,
        match_number,
        p1,
        p2,
        match_type="group_stage",
        auto_allot=False,
    ):
        """
        Build rubbers dynamically from Category's Singles (S) and Doubles (D) split
        (defaults to S=1 Singles + D=2 Doubles for 5-player teams).

        Fair Play Guarantee:
        By default (auto_allot=False), player IDs are left unassigned (None), awaiting
        captains' submitted nomination slips entered by Admin.
        """
        s_count, d_count, k = derive_team_rubber_split(
            category.max_players_per_team,
            getattr(category, "singles_count", None),
            getattr(category, "doubles_count", None),
        )

        p1_m = (
            sorted(p1.team_members, key=lambda m: m.roster_order or 99)
            if auto_allot and p1 and hasattr(p1, "team_members")
            else []
        )
        p2_m = (
            sorted(p2.team_members, key=lambda m: m.roster_order or 99)
            if auto_allot and p2 and hasattr(p2, "team_members")
            else []
        )

        rubbers = []
        cursor = 0
        rubber_num = 1

        for s_idx in range(1, s_count + 1):
            r_type = "singles" if s_count == 1 else f"singles_{s_idx}"
            p1_1 = None
            p2_1 = None
            if auto_allot:
                p1_1 = (
                    p1_m[cursor].player_id
                    if len(p1_m) > cursor
                    else (p1.player_id if p1 and s_idx == 1 else None)
                )
                p2_1 = (
                    p2_m[cursor].player_id
                    if len(p2_m) > cursor
                    else (p2.player_id if p2 and s_idx == 1 else None)
                )
            rubbers.append(
                {
                    "category_id": category.id,
                    "group_id": group_id,
                    "round": round_num,
                    "match_number": match_number,
                    "participant1_id": p1.id if p1 else None,
                    "participant2_id": p2.id if p2 else None,
                    "match_type": match_type,
                    "rubber_type": r_type,
                    "rubber_number": rubber_num,
                    "p1_player1_id": p1_1,
                    "p2_player1_id": p2_1,
                    "status": "pending",
                }
            )
            cursor += 1
            rubber_num += 1

        for d_idx in range(1, d_count + 1):
            r_type = f"doubles_{d_idx}"
            p1_1 = p1_2 = p2_1 = p2_2 = None
            if auto_allot:
                p1_1 = p1_m[cursor].player_id if len(p1_m) > cursor else None
                p1_2 = p1_m[cursor + 1].player_id if len(p1_m) > cursor + 1 else None
                p2_1 = p2_m[cursor].player_id if len(p2_m) > cursor else None
                p2_2 = p2_m[cursor + 1].player_id if len(p2_m) > cursor + 1 else None
            rubbers.append(
                {
                    "category_id": category.id,
                    "group_id": group_id,
                    "round": round_num,
                    "match_number": match_number,
                    "participant1_id": p1.id if p1 else None,
                    "participant2_id": p2.id if p2 else None,
                    "match_type": match_type,
                    "rubber_type": r_type,
                    "rubber_number": rubber_num,
                    "p1_player1_id": p1_1,
                    "p1_player2_id": p1_2,
                    "p2_player1_id": p2_1,
                    "p2_player2_id": p2_2,
                    "status": "pending",
                }
            )
            cursor += 2
            rubber_num += 1

        return rubbers

    @classmethod
    def advance_match(cls, match, category, winner_id=None):
        """
        Handle match and rubber completion:
        - If sub-rubber completed: recalculate parent fixture score and advance parent if decided.
        - If knockout parent completed: advance to next round in knockout bracket.
        - If group match completed: recalculate group standings.
        """
        if match.parent_match_id:
            parent = db.session.get(Match, match.parent_match_id)
            if parent:
                rubbers = parent.sub_matches
                status_res = calculate_team_fixture_status(
                    rubbers, total_games=category.total_games or 7
                )
                parent.score1 = status_res["summary_score1"]
                parent.score2 = status_res["summary_score2"]

                if status_res["is_decided"]:
                    parent.status = "completed"
                    parent.winner_id = (
                        parent.participant1_id
                        if status_res["winner_indicator"] == 1
                        else parent.participant2_id
                    )
                    parent.completed_at = now_ist()

                    if parent.match_type == "knockout":
                        from app.services.format_engine.single_elimination.logic import (
                            SingleEliminationFormat,
                        )

                        SingleEliminationFormat.advance_match(parent, category, parent.winner_id)
                        cls._propagate_knockout_team_rubbers(parent, category)

                        if (
                            getattr(category, "has_third_place_match", False)
                            and getattr(parent, "match_stage", None) == "semifinal"
                        ):
                            tp_match = Match.query.filter_by(
                                category_id=category.id,
                                bracket_type="third_place",
                            ).first()
                            if tp_match:
                                loser_id = (
                                    parent.participant2_id
                                    if parent.winner_id == parent.participant1_id
                                    else parent.participant1_id
                                )
                                if parent.match_number % 2 == 1:
                                    tp_match.participant1_id = loser_id
                                else:
                                    tp_match.participant2_id = loser_id
                    elif parent.match_type in ["group_stage", "round_robin"]:
                        cls.calculate_group_standings(parent.group_id)
                else:
                    parent.status = "in_progress"

                db.session.commit()
                return

        if match.match_type == "knockout":
            from app.services.format_engine.single_elimination.logic import SingleEliminationFormat

            SingleEliminationFormat.advance_match(match, category, winner_id)
            cls._propagate_knockout_team_rubbers(match, category)

            if (
                getattr(category, "has_third_place_match", False)
                and getattr(match, "match_stage", None) == "semifinal"
            ):
                tp_match = Match.query.filter_by(
                    category_id=category.id,
                    bracket_type="third_place",
                ).first()
                if tp_match:
                    loser_id = (
                        match.participant2_id
                        if winner_id == match.participant1_id
                        else match.participant1_id
                    )
                    if match.match_number % 2 == 1:
                        tp_match.participant1_id = loser_id
                    else:
                        tp_match.participant2_id = loser_id
                db.session.commit()
        elif match.match_type in ["group_stage", "round_robin"] and match.group_id:
            cls.calculate_group_standings(match.group_id)

    @classmethod
    def _propagate_knockout_team_rubbers(cls, parent_match, category):
        """
        When a parent knockout match advances a winner into next_match,
        populate participant and roster IDs on the next_match's rubbers.
        """
        is_team_event = bool(category.max_players_per_team and category.max_players_per_team > 1)
        if not is_team_event or not parent_match.winner_id:
            return

        next_round = parent_match.round + 1
        next_match_number = (parent_match.match_number + 1) // 2

        next_match = Match.query.filter_by(
            category_id=category.id,
            round=next_round,
            match_number=next_match_number,
            bracket_type=parent_match.bracket_type,
            parent_match_id=None,
        ).first()

        if not next_match:
            return

        winner_participant = db.session.get(Participant, parent_match.winner_id)
        is_p1 = parent_match.match_number % 2 == 1

        # Check existing rubbers on next_match
        rubbers = next_match.sub_matches
        if not rubbers:
            # Create the 3 rubbers if not yet created
            sub_rubbers_data = cls._build_team_rubbers(
                category=category,
                group_id=None,
                round_num=next_round,
                match_number=next_match_number,
                p1=next_match.participant1,
                p2=next_match.participant2,
                match_type="knockout",
            )
            for s_data in sub_rubbers_data:
                s_data["parent_match_id"] = next_match.id
                sub_match = Match(**s_data, tournament_id=category.tournament_id)
                db.session.add(sub_match)
            db.session.flush()
        else:
            # Update winner participant and roster on existing rubbers
            w_members = (
                sorted(winner_participant.team_members, key=lambda m: m.roster_order or 99)
                if winner_participant
                else []
            )
            for r in rubbers:
                if is_p1:
                    r.participant1_id = parent_match.winner_id
                    if r.rubber_number == 1:
                        r.p1_player1_id = (
                            w_members[0].player_id
                            if len(w_members) >= 1
                            else winner_participant.player_id
                        )
                    elif r.rubber_number == 2:
                        r.p1_player1_id = w_members[1].player_id if len(w_members) >= 2 else None
                        r.p1_player2_id = w_members[2].player_id if len(w_members) >= 3 else None
                    elif r.rubber_number == 3:
                        r.p1_player1_id = w_members[3].player_id if len(w_members) >= 4 else None
                        r.p1_player2_id = w_members[4].player_id if len(w_members) >= 5 else None
                else:
                    r.participant2_id = parent_match.winner_id
                    if r.rubber_number == 1:
                        r.p2_player1_id = (
                            w_members[0].player_id
                            if len(w_members) >= 1
                            else winner_participant.player_id
                        )
                    elif r.rubber_number == 2:
                        r.p2_player1_id = w_members[1].player_id if len(w_members) >= 2 else None
                        r.p2_player2_id = w_members[2].player_id if len(w_members) >= 3 else None
                    elif r.rubber_number == 3:
                        r.p2_player1_id = w_members[3].player_id if len(w_members) >= 4 else None
                        r.p2_player2_id = w_members[4].player_id if len(w_members) >= 5 else None

        db.session.commit()
