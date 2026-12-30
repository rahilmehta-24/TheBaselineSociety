import math
import random
import uuid
from datetime import datetime, timezone

from app.domain.models import Match, Participant, db
from app.services.format_engine.base import TournamentFormat

SUPPORTED_DRAW_SIZES = (8, 16, 32, 64, 128)


class DrawValidationError(ValueError):
    """Raised when Single Elimination draw configuration or placement violates rules."""


def build_seed_position_groups(draw_size: int) -> list[dict]:
    """
    Deterministic standard seed-position groups for power-of-two draw sizes (8, 16, 32, 64, 128):
      - Seed 1 -> [1]
      - Seed 2 -> [draw_size]
      - Seeds 3-4 -> [draw_size/2, draw_size/2 + 1]
      - Seeds 5-8, 9-16, ... -> recursively derived from half-size bracket via (p, draw_size + 1 - p)
    """
    if draw_size < 2 or (draw_size & (draw_size - 1)) != 0:
        raise DrawValidationError(f"Invalid draw size {draw_size}: must be a power of two.")

    groups = [
        {"label": "Seed 1", "seeds": [1], "positions": [1]},
        {"label": "Seed 2", "seeds": [2], "positions": [draw_size]},
    ]
    if draw_size < 4:
        return groups

    if draw_size == 4:
        groups.append(
            {
                "label": "Seeds 3-4",
                "seeds": [3, 4],
                "positions": [3, 2],
            }
        )
        return groups

    if draw_size >= 8:
        groups.append(
            {
                "label": "Seeds 3-4",
                "seeds": [3, 4],
                "positions": [draw_size // 2, draw_size // 2 + 1],
            }
        )

    half_groups = build_seed_position_groups(draw_size // 2)
    group_start = 5
    group_size = 4
    step = draw_size // 4
    while step >= 4 and group_start <= draw_size // 2:
        prev_grp = next(g for g in half_groups if g["seeds"][0] == (group_start + 1) // 2)
        positions = []
        for p in prev_grp["positions"]:
            positions.extend([p, draw_size + 1 - p])
        seeds = list(range(group_start, group_start + group_size))
        groups.append(
            {
                "label": f"Seeds {group_start}-{group_start + group_size - 1}",
                "seeds": seeds,
                "positions": positions,
            }
        )
        group_start += group_size
        group_size *= 2
        step //= 2
    return groups


def resolve_draw_size(num_players: int, requested_draw_size: int | None = None) -> int:
    """Resolve and validate the Single Elimination draw size."""
    if num_players < 2:
        raise DrawValidationError("At least 2 eligible players are required to generate a draw.")
    if num_players > 128:
        raise DrawValidationError("Draw size exceeds maximum supported 128 positions.")

    if requested_draw_size is not None:
        if requested_draw_size not in SUPPORTED_DRAW_SIZES:
            raise DrawValidationError(
                f"Invalid draw size {requested_draw_size}. Supported sizes: {SUPPORTED_DRAW_SIZES}."
            )
        if requested_draw_size < num_players:
            raise DrawValidationError(
                f"Insufficient draw positions ({requested_draw_size}) for {num_players} registered players."
            )
        return requested_draw_size

    if num_players <= 4:
        return 2 ** math.ceil(math.log2(num_players))
    for size in SUPPORTED_DRAW_SIZES:
        if num_players <= size:
            return size
    raise DrawValidationError("Unable to determine valid draw size.")


def _opponent_position(pos: int) -> int:
    return pos + 1 if pos % 2 == 1 else pos - 1


def allocate_byes(
    draw_size: int,
    num_players: int,
    occupied_positions: set[int],
    seed_to_position: dict[int, int],
) -> list[int]:
    """
    Independently testable Section 5 BYE allocator:
    1. Calculate total BYEs = draw_size - num_players.
    2. Award BYEs to highest seeds first (Seed 1, Seed 2, Seed 3, ...).
    3. Distribute remaining BYEs evenly across unoccupied match pairs without BYE vs BYE.
    """
    total_byes = draw_size - num_players
    if total_byes < 0:
        raise DrawValidationError(
            f"Insufficient positions: {num_players} players cannot fit in {draw_size}-position draw."
        )
    if total_byes == 0:
        return []

    bye_positions: list[int] = []
    bye_set: set[int] = set()

    # 1. Highest seeds first
    for seed_num in sorted(seed_to_position.keys()):
        if len(bye_positions) >= total_byes:
            break
        opp = _opponent_position(seed_to_position[seed_num])
        if opp not in occupied_positions and opp not in bye_set:
            bye_positions.append(opp)
            bye_set.add(opp)

    # 2. Evenly distribute remaining BYEs across remaining first-round matches
    remaining = total_byes - len(bye_positions)
    if remaining > 0:
        candidate_slots: list[int] = []
        for m in range(1, (draw_size // 2) + 1):
            p1, p2 = 2 * m - 1, 2 * m
            p1_taken = p1 in occupied_positions or p1 in bye_set
            p2_taken = p2 in occupied_positions or p2 in bye_set
            if p1_taken and p2_taken:
                continue
            if not p1_taken and not p2_taken:
                candidate_slots.append(p2)
            elif not p1_taken:
                candidate_slots.append(p1)
            else:
                candidate_slots.append(p2)

        if len(candidate_slots) < remaining:
            raise DrawValidationError(
                f"Cannot allocate {total_byes} BYEs fairly without creating BYE vs BYE matches."
            )

        step = len(candidate_slots) / remaining
        for k in range(remaining):
            idx = min(len(candidate_slots) - 1, int(k * step))
            pos = candidate_slots[idx]
            while pos in bye_set and idx + 1 < len(candidate_slots):
                idx += 1
                pos = candidate_slots[idx]
            if pos in bye_set or pos in occupied_positions:
                raise DrawValidationError("Incorrect BYE allocation: target slot already occupied.")
            bye_positions.append(pos)
            bye_set.add(pos)

    return bye_positions


def validate_draw_plan(
    participants: list[Participant],
    draw_size: int,
    seed_count: int,
    slots: dict[int, Participant | None],
    seed_to_position: dict[int, int],
    bye_positions: list[int],
    matches: list[dict],
) -> list[str]:
    """
    Section 7 comprehensive validation returning a list of error strings (empty if valid).
    """
    errors: list[str] = []
    if draw_size not in SUPPORTED_DRAW_SIZES and not (
        len(participants) <= 4 and draw_size in (2, 4)
    ):
        errors.append(f"Invalid draw size: {draw_size}.")

    if len(participants) > draw_size:
        errors.append(f"Insufficient positions ({draw_size}) for {len(participants)} players.")

    expected_ids = [p.id for p in participants]
    if len(set(expected_ids)) != len(expected_ids):
        errors.append("Duplicate player IDs found in registered participants.")

    # Validate seed assignments
    groups = build_seed_position_groups(draw_size)
    if len(set(seed_to_position.values())) != len(seed_to_position):
        errors.append("Duplicate seed positions detected.")

    for seed_num, pos in seed_to_position.items():
        if seed_num < 1 or seed_num > seed_count:
            errors.append(f"Seed number {seed_num} exceeds configured seed count ({seed_count}).")
        allowed_grp = next((g for g in groups if seed_num in g["seeds"]), None)
        if not allowed_grp:
            errors.append(f"Seed #{seed_num} placed at invalid position {pos}.")
        else:
            expected_pos = allowed_grp["positions"][allowed_grp["seeds"].index(seed_num)]
            if pos != expected_pos:
                errors.append(
                    f"Seed #{seed_num} placed at invalid position {pos} (expected {expected_pos})."
                )

    # Validate slots 1..draw_size
    placed_ids: list[int] = []
    for pos in range(1, draw_size + 1):
        if pos not in slots:
            errors.append(f"Draw position {pos} is missing.")
            continue
        p = slots[pos]
        if p is not None:
            placed_ids.append(p.id)
        elif pos not in bye_positions:
            errors.append(f"Empty draw position {pos} is not recorded as a BYE.")

    if len(placed_ids) != len(set(placed_ids)):
        errors.append("Duplicate player placed in multiple draw positions.")
    if set(placed_ids) != set(expected_ids):
        errors.append("Missing or mismatched registered players in draw.")

    # Validate BYE allocation (no BYE vs BYE, exact count)
    expected_byes = draw_size - len(participants)
    if len(bye_positions) != expected_byes or len(set(bye_positions)) != len(bye_positions):
        errors.append(f"Incorrect BYE count: expected {expected_byes}, got {len(bye_positions)}.")
    for bp in bye_positions:
        opp = _opponent_position(bp)
        if slots.get(opp) is None:
            errors.append(
                f"Invalid BYE allocation at position {bp}: opponent position {opp} is also BYE."
            )

    # Validate Round 1 pairing & round progression
    r1_matches = [m for m in matches if m["round"] == 1]
    if len(r1_matches) != draw_size // 2:
        errors.append(
            f"Invalid Round 1 match count: expected {draw_size // 2}, got {len(r1_matches)}."
        )
    r1_player_ids: list[int] = []
    for m in r1_matches:
        if m["participant1_id"] is not None:
            r1_player_ids.append(m["participant1_id"])
        if m["participant2_id"] is not None:
            r1_player_ids.append(m["participant2_id"])
    if len(r1_player_ids) != len(set(r1_player_ids)):
        errors.append("Player placed in multiple first-round matches.")

    num_rounds = int(math.log2(draw_size))
    for r in range(2, num_rounds + 1):
        r_matches = [m for m in matches if m["round"] == r]
        if len(r_matches) != draw_size // (2**r):
            errors.append(f"Invalid round progression in Round {r}.")

    return errors


def generate_draw_plan(
    participants: list[Participant],
    draw_size: int | None = None,
    seed_count: int | None = None,
    rng_seed: str | None = None,
    use_manual_seeding: bool = True,
) -> dict:
    """
    Generate a validated Single Elimination draw plan following Baseline Society Seed Placement Rules.
    """
    n_players = len(participants)
    resolved_size = resolve_draw_size(n_players, requested_draw_size=draw_size)
    groups = build_seed_position_groups(resolved_size)
    max_supported_seeds = sum(len(g["seeds"]) for g in groups)

    # Identify seeded participants (preserving manual_seed / seed)
    seeded_candidates: list[tuple[int, Participant]] = []
    unseeded_players: list[Participant] = []

    for p in participants:
        raw_seed = (p.manual_seed if use_manual_seeding and p.manual_seed else None) or p.seed
        if raw_seed is not None:
            seeded_candidates.append((int(raw_seed), p))
        else:
            unseeded_players.append(p)

    # Validate duplicate seed numbers among participants
    seen_seed_nums = [s for s, _ in seeded_candidates]
    if len(seen_seed_nums) != len(set(seen_seed_nums)):
        raise DrawValidationError("Duplicate seed numbers assigned to participants.")

    if seed_count is not None:
        if seed_count > max_supported_seeds:
            raise DrawValidationError(
                f"Configured seed count ({seed_count}) exceeds max supported ({max_supported_seeds}) for {resolved_size}-draw."
            )
        effective_seed_count = seed_count
        for s, _ in seeded_candidates:
            if s < 1 or s > effective_seed_count:
                raise DrawValidationError(
                    f"Seed number {s} exceeds configured seed count ({effective_seed_count})."
                )
    else:
        effective_seed_count = min(len(seeded_candidates), max_supported_seeds)
        # Treat legacy seeds beyond max_supported_seeds as unseeded when seed_count is not explicitly set
        filtered_seeded: list[tuple[int, Participant]] = []
        for s, p in seeded_candidates:
            if 1 <= s <= effective_seed_count:
                filtered_seeded.append((s, p))
            else:
                unseeded_players.append(p)
        seeded_candidates = filtered_seeded

    seeded_by_num = dict(seeded_candidates)
    stored_rng_seed = rng_seed or f"BS-{uuid.uuid4().hex[:8].upper()}"
    rng = random.Random(stored_rng_seed)

    slots: dict[int, Participant | None] = {}
    seed_to_position: dict[int, int] = {}
    seed_assignments: list[dict] = []

    # 1. Place seeded players deterministically at their exact designated positions
    for grp in groups:
        active_seeds = [s for s in grp["seeds"] if s in seeded_by_num]
        if not active_seeds:
            continue
        for s_num in active_seeds:
            pos = grp["positions"][grp["seeds"].index(s_num)]
            if pos in slots:
                raise DrawValidationError(f"Duplicate seed position {pos}.")
            p = seeded_by_num[s_num]
            slots[pos] = p
            seed_to_position[s_num] = pos
            seed_assignments.append(
                {
                    "participant_id": p.id,
                    "player_name": p.name,
                    "seed": s_num,
                    "position": pos,
                    "group": grp["label"],
                }
            )

    # 2. Allocate BYEs (highest seeds first, then evenly across remaining matches)
    bye_positions = allocate_byes(resolved_size, n_players, set(slots.keys()), seed_to_position)
    for bp in bye_positions:
        slots[bp] = None

    # 3. Randomly distribute unseeded players into remaining vacant positions
    vacant_positions = [pos for pos in range(1, resolved_size + 1) if pos not in slots]
    if len(vacant_positions) != len(unseeded_players):
        raise DrawValidationError(
            f"Position mismatch: {len(vacant_positions)} vacant slots for {len(unseeded_players)} unseeded players."
        )
    unseeded_shuffled = list(unseeded_players)
    rng.shuffle(unseeded_shuffled)
    for pos, p in zip(vacant_positions, unseeded_shuffled):
        slots[pos] = p

    # 4. Build Round 1..Final matches with standard pairing (1v2, 3v4, ...) & BYE advancement
    num_rounds = int(math.log2(resolved_size))
    matches: list[dict] = []
    for match_num in range(1, (resolved_size // 2) + 1):
        p1 = slots[2 * match_num - 1]
        p2 = slots[2 * match_num]
        matches.append(
            {
                "round": 1,
                "match_number": match_num,
                "participant1_id": p1.id if p1 else None,
                "participant2_id": p2.id if p2 else None,
                "bracket_type": "main",
                "match_type": "knockout",
                "is_bye": (p1 is None) != (p2 is None),
            }
        )

    for round_num in range(2, num_rounds + 1):
        round_matches_count = resolved_size // (2**round_num)
        for match_num in range(1, round_matches_count + 1):
            matches.append(
                {
                    "round": round_num,
                    "match_number": match_num,
                    "participant1_id": None,
                    "participant2_id": None,
                    "bracket_type": "main",
                    "match_type": "knockout",
                    "is_bye": False,
                }
            )

    # Auto-advance BYE winners into Round 2 (never create a match between player and BYE)
    for m in matches:
        if m["round"] == 1 and m["is_bye"]:
            bye_winner_id = m["participant1_id"] or m["participant2_id"]
            next_match_num = (m["match_number"] + 1) // 2
            for nm in matches:
                if nm["round"] == 2 and nm["match_number"] == next_match_num:
                    if m["match_number"] % 2 == 1:
                        nm["participant1_id"] = bye_winner_id
                    else:
                        nm["participant2_id"] = bye_winner_id
                    m["winner_id"] = bye_winner_id
                    m["status"] = "completed"
                    m["score1"] = "Bye" if m["participant2_id"] is None else ""
                    m["score2"] = "Bye" if m["participant1_id"] is None else ""
                    break

    # 5. Validate entire draw plan before returning
    errors = validate_draw_plan(
        participants=participants,
        draw_size=resolved_size,
        seed_count=effective_seed_count,
        slots=slots,
        seed_to_position=seed_to_position,
        bye_positions=bye_positions,
        matches=matches,
    )
    if errors:
        raise DrawValidationError(" ".join(errors))

    return {
        "draw_size": resolved_size,
        "seed_count": effective_seed_count,
        "rng_seed": stored_rng_seed,
        "slots": slots,
        "seed_assignments": seed_assignments,
        "bye_positions": bye_positions,
        "matches": matches,
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }


class SingleEliminationFormat(TournamentFormat):
    name = "Knockout (Single Elimination)"
    description = "Classic bracket tournament where losing a match eliminates the participant. Supports both Singles and Doubles formats."
    icon = "🏆"
    min_participants = 2

    @classmethod
    def generate(
        cls,
        category,
        participants,
        draw_size: int | None = None,
        seed_count: int | None = None,
        rng_seed: str | None = None,
    ):
        plan = generate_draw_plan(
            participants=participants,
            draw_size=draw_size,
            seed_count=seed_count,
            rng_seed=rng_seed,
            use_manual_seeding=True,
        )
        return plan["matches"]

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
                old_slot_id = next_match.participant1_id
            else:
                old_slot_id = next_match.participant2_id

            if old_slot_id and old_slot_id != winner_id and next_match.status in ("completed", "in_progress"):
                if next_match.status == "completed":
                    from app.services.leaderboard import reverse_live_player_stats

                    reverse_live_player_stats(next_match, commit=False)
                next_match.status = "pending"
                next_match.score1 = None
                next_match.score2 = None
                next_match.winner_id = None
                next_match.completed_at = None
                cls.advance_match(next_match, category=category, winner_id=None)

            if match.match_number % 2 == 1:
                next_match.participant1_id = winner_id
            else:
                next_match.participant2_id = winner_id

            db.session.flush()

    @classmethod
    def has_completed_downstream_matches(cls, match, category, new_winner_id) -> bool:
        """Return True if changing this match's winner would invalidate completed/in-progress downstream matches."""
        if not match or match.status != "completed" or match.winner_id == new_winner_id:
            return False
        cat_id = category.id if category else match.category_id
        next_round = (match.round or 1) + 1
        next_match_number = (match.match_number + 1) // 2
        target_bracket_type = "main" if match.bracket_type in (None, "main") else match.bracket_type
        query = Match.query.filter(
            Match.round == next_round,
            Match.match_number == next_match_number,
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
        return bool(next_match and next_match.status in ("completed", "in_progress"))

    @classmethod
    def calculate_final_rankings(cls, category):
        # Clear stale ranks before recomputing so post-completion edits stay accurate
        Participant.query.filter_by(category_id=category.id).update({"final_rank": None})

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
        plan = generate_draw_plan(
            participants=participants,
            use_manual_seeding=use_manual_seeding,
        )
        return plan["matches"]

    @staticmethod
    def _generate_seeding_order(bracket_size):
        if bracket_size == 2:
            return [1, 2]
        previous_round = SingleEliminationFormat._generate_seeding_order(bracket_size // 2)
        seeding = []
        half_idx = len(previous_round) // 2
        for seed in previous_round[:half_idx]:
            seeding.extend([seed, bracket_size + 1 - seed])
        for seed in previous_round[half_idx:]:
            seeding.extend([bracket_size + 1 - seed, seed])
        return seeding


def place_late_entrant_in_bye_slot(category_id: int, participant: Participant):
    """
    Place a late entrant into an eligible Round 1 BYE match when a knockout draw already exists.
    Unseeded BYEs are filled first (randomly); seeded BYEs are filled in descending seed order
    so top seeds (Seed 1, Seed 2, ...) keep their BYEs until last.
    Returns (True, match) if placed, (False, "no_bye") if draw exists with no eligible BYEs,
    or (False, None) if no knockout draw exists yet.
    """
    ko_matches = Match.query.filter_by(
        category_id=category_id, match_type="knockout", bracket_type="main"
    ).all()
    if not ko_matches:
        return False, None

    r2_by_num = {m.match_number: m for m in ko_matches if (m.round or 1) == 2}
    eligible: list[tuple[Match, int | None]] = []

    for m in ko_matches:
        if (m.round or 1) != 1 or not m.is_bye:
            continue
        p1_id, p2_id = m.participant1_id, m.participant2_id
        if (p1_id is None) == (p2_id is None):
            continue
        r2 = r2_by_num.get((m.match_number + 1) // 2)
        if r2 is not None and r2.status != "pending":
            continue
        existing_id = p1_id or p2_id
        existing_p = db.session.get(Participant, existing_id) if existing_id else None
        seed_val = None
        if existing_p is not None:
            raw_s = existing_p.manual_seed or existing_p.seed
            if raw_s is not None:
                seed_val = int(raw_s)
        eligible.append((m, seed_val))

    if not eligible:
        return False, "no_bye"

    unseeded_byes = [m for m, s in eligible if s is None]
    if unseeded_byes:
        chosen = random.choice(unseeded_byes)
        chosen._filled_slot_label = "D."
    else:
        max_seed = max(s for _, s in eligible if s is not None)
        lowest_seed_byes = [m for m, s in eligible if s == max_seed]
        chosen = random.choice(lowest_seed_byes)
        chosen._filled_slot_label = "BYE"

    if chosen.participant1_id is None:
        chosen.participant1_id = participant.id
    else:
        chosen.participant2_id = participant.id

    chosen.is_bye = False
    chosen.winner_id = None
    chosen.status = "pending"
    chosen.score1 = None
    chosen.score2 = None

    r2 = r2_by_num.get((chosen.match_number + 1) // 2)
    if r2 is not None:
        if chosen.match_number % 2 == 1:
            r2.participant1_id = None
        else:
            r2.participant2_id = None

    return True, chosen
