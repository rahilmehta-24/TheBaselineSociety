import math
from app.services.format_engine.base import TournamentFormat
from app.domain.models import db, Match, Participant


class SingleEliminationFormat(TournamentFormat):
    name = "Knockout (Single Elimination)"
    description = "Classic bracket tournament where losing a match eliminates the participant. Supports both Singles and Doubles formats."
    icon = "🏆"
    min_participants = 2

    @classmethod
    def generate(cls, category, participants):
        return cls._generate_single_elimination(participants, use_manual_seeding=True)

    @classmethod
    def advance_match(cls, match, category=None, winner_id=None):
        next_round = match.round + 1
        next_match_number = (match.match_number + 1) // 2

        cat_id = category.id if category else match.category_id
        target_bracket_type = match.bracket_type or "main"

        query = Match.query.filter(
            Match.round == next_round,
            Match.match_number == next_match_number,
            Match.parent_match_id.is_(None),
        )
        if cat_id:
            query = query.filter(Match.category_id == cat_id)
        elif match.tournament_id:
            query = query.filter(Match.tournament_id == match.tournament_id)

        next_match = query.filter(
            db.or_(
                Match.bracket_type == match.bracket_type,
                Match.bracket_type == target_bracket_type,
                Match.bracket_type.is_(None),
            )
        ).first()

        if next_match:
            if match.match_number % 2 == 1:
                next_match.participant1_id = winner_id
            else:
                next_match.participant2_id = winner_id
            db.session.flush()

    @classmethod
    def calculate_final_rankings(cls, category):
        final_match = (
            Match.query.filter_by(category_id=category.id, match_type="knockout")
            .order_by(Match.round.desc())
            .first()
        )

        if not final_match or not final_match.winner_id:
            return

        winner = db.session.get(Participant, final_match.winner_id)
        if final_match.participant1_id == final_match.winner_id:
            runner_up_id = final_match.participant2_id
        else:
            runner_up_id = final_match.participant1_id
        runner_up = db.session.get(Participant, runner_up_id) if runner_up_id else None

        if winner:
            winner.final_rank = 1
        if runner_up:
            runner_up.final_rank = 2

        # Assign extended ranking bands to losers of each previous round down to round 1
        # Round (final_round - 1): Semi-Final losers -> rank 3 (3-4 band)
        # Round (final_round - 2): Quarter-Final losers -> rank 5 (5-8 band)
        # Round (final_round - 3): Round of 16 losers -> rank 9 (9-16 band), etc.
        for r in range(final_match.round - 1, 0, -1):
            round_matches = Match.query.filter_by(
                category_id=category.id, round=r, match_type="knockout"
            ).all()

            assigned_rank = (2 ** (final_match.round - r)) + 1
            for match in round_matches:
                if match.winner_id:
                    loser_id = (
                        match.participant2_id
                        if match.participant1_id == match.winner_id
                        else match.participant1_id
                    )
                    if (
                        loser_id
                        and loser_id != (runner_up.id if runner_up else None)
                        and loser_id != (winner.id if winner else None)
                    ):
                        loser = db.session.get(Participant, loser_id)
                        if loser and not loser.final_rank:
                            loser.final_rank = assigned_rank

    @staticmethod
    def _generate_single_elimination(participants, use_manual_seeding=True):
        num_participants = len(participants)

        if num_participants < 2:
            return []

        num_rounds = math.ceil(math.log2(num_participants))
        bracket_size = 2**num_rounds
        num_byes = bracket_size - num_participants

        if use_manual_seeding:
            participants_sorted = sorted(
                participants,
                key=lambda p: p.manual_seed if p.manual_seed else (p.seed if p.seed else 999),
            )
        else:
            participants_sorted = sorted(participants, key=lambda p: p.seed if p.seed else 999)

        for i, p in enumerate(participants_sorted):
            if not p.seed:
                p.seed = i + 1

        seeding_order = SingleEliminationFormat._generate_seeding_order(bracket_size)

        participant_slots = [None] * bracket_size

        for participant in participants_sorted:
            seed = participant.manual_seed if participant.manual_seed else participant.seed
            try:
                slot_index = seeding_order.index(seed)
                participant_slots[slot_index] = participant
            except ValueError:
                continue

        matches = []
        r1_matches_count = bracket_size // 2

        for match_num in range(1, r1_matches_count + 1):
            i = (match_num - 1) * 2
            p1 = participant_slots[i]
            p2 = participant_slots[i + 1]

            match = {
                "round": 1,
                "match_number": match_num,
                "participant1_id": p1.id if p1 else None,
                "participant2_id": p2.id if p2 else None,
                "bracket_type": "main",
                "match_type": "knockout",
            }
            matches.append(match)

        # Subsequent rounds strictly follow binary tree progression down to 1 Final match
        for round_num in range(2, num_rounds + 1):
            round_matches_count = bracket_size // (2**round_num)

            for match_num in range(1, round_matches_count + 1):
                match = {
                    "round": round_num,
                    "match_number": match_num,
                    "participant1_id": None,
                    "participant2_id": None,
                    "bracket_type": "main",
                    "match_type": "knockout",
                }
                matches.append(match)

        for match in matches:
            if match["round"] == 1:
                has_bye = (match["participant1_id"] is None) != (match["participant2_id"] is None)

                if has_bye:
                    bye_winner_id = (
                        match["participant1_id"]
                        if match["participant1_id"]
                        else match["participant2_id"]
                    )
                    next_round = 2
                    next_match_number = (match["match_number"] + 1) // 2

                    for next_match in matches:
                        if (
                            next_match["round"] == next_round
                            and next_match["match_number"] == next_match_number
                        ):
                            if match["match_number"] % 2 == 1:
                                next_match["participant1_id"] = bye_winner_id
                            else:
                                next_match["participant2_id"] = bye_winner_id

                            match["winner_id"] = bye_winner_id
                            match["status"] = "completed"
                            match["score1"] = "Bye" if match["participant2_id"] is None else ""
                            match["score2"] = "Bye" if match["participant1_id"] is None else ""
                            break

        return matches

    @staticmethod
    def _generate_seeding_order(bracket_size):
        if bracket_size == 2:
            return [1, 2]

        previous_round = SingleEliminationFormat._generate_seeding_order(bracket_size // 2)
        seeding = []

        half_idx = len(previous_round) // 2
        top_half = previous_round[:half_idx]
        bottom_half = previous_round[half_idx:]

        for seed in top_half:
            seeding.append(seed)
            seeding.append(bracket_size + 1 - seed)

        for seed in bottom_half:
            seeding.append(bracket_size + 1 - seed)
            seeding.append(seed)

        return seeding
