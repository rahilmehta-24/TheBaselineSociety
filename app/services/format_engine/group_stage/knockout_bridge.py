"""Group Stage to Knockout bracket transition and rematch avoidance."""

from app.domain.models import Participant, db


class GroupStageKnockoutMixin:
    @staticmethod
    def _avoid_same_group_r1_rematches(matches, participant_map):
        """
        Swap Round 1 opponents when two teams from the same group meet in Round 1
        (e.g., Group Winner vs Lucky Loser from the same group). Preserves Seed 1
        and Seed 2 anchor slots whenever an alternative swap resolves the clash.
        """
        r1_matches = [
            m
            for m in matches
            if m.get("round") == 1 and m.get("participant1_id") and m.get("participant2_id")
        ]
        if len(r1_matches) < 2:
            return

        anchor_p1_id = r1_matches[0].get("participant1_id")
        anchor_p2_id = r1_matches[-1].get("participant2_id")

        def group_of(pid):
            p = participant_map.get(pid)
            return p.group_id if p else None

        def seed_of(pid):
            p = participant_map.get(pid)
            return p.seed if p and p.seed else 999

        def is_same_group(m):
            g1 = group_of(m.get("participant1_id"))
            g2 = group_of(m.get("participant2_id"))
            return g1 is not None and g1 == g2

        def is_top_seed_anchor(m_obj, slot_name, pid):
            if seed_of(pid) in (1, 2, 3, 4):
                return True
            if m_obj is r1_matches[0] and slot_name == "participant1_id" and pid == anchor_p1_id:
                return True
            if m_obj is r1_matches[-1] and slot_name == "participant2_id" and pid == anchor_p2_id:
                return True
            return False

        # Try resolving each colliding R1 match using lowest-cost valid swaps
        for m in r1_matches:
            if not is_same_group(m):
                continue

            best_swap = None
            best_cost = None

            # Prefer moving the lower-seeded team in `m`, then either team in partner `other`
            m_slots = ["participant2_id", "participant1_id"]
            if seed_of(m["participant1_id"]) > seed_of(m["participant2_id"]):
                m_slots = ["participant1_id", "participant2_id"]

            for slot_a in m_slots:
                pid_a = m[slot_a]
                is_anchor_a = is_top_seed_anchor(m, slot_a, pid_a)

                for other in r1_matches:
                    if other is m:
                        continue
                    other_slots = ["participant2_id", "participant1_id"]
                    if seed_of(other["participant1_id"]) > seed_of(other["participant2_id"]):
                        other_slots = ["participant1_id", "participant2_id"]

                    for slot_b in other_slots:
                        pid_b = other[slot_b]
                        is_anchor_b = is_top_seed_anchor(other, slot_b, pid_b)

                        # Test swap
                        m[slot_a], other[slot_b] = pid_b, pid_a
                        valid = not is_same_group(m) and not is_same_group(other)
                        m[slot_a], other[slot_b] = pid_a, pid_b

                        if not valid:
                            continue

                        anchor_penalty = (1000 if is_anchor_a else 0) + (1000 if is_anchor_b else 0)
                        seed_delta = abs(seed_of(pid_a) - seed_of(pid_b))
                        # Strongly prefer swapping two lower-half/slot-2 positions cleanly
                        slot_penalty = (
                            0
                            if (slot_a == "participant2_id" and slot_b == "participant2_id")
                            else 10
                        )
                        cost = anchor_penalty + slot_penalty + seed_delta
                        if best_cost is None or cost < best_cost:
                            best_cost = cost
                            best_swap = (other, slot_a, slot_b)

            if best_swap is not None:
                other, slot_a, slot_b = best_swap
                m[slot_a], other[slot_b] = other[slot_b], m[slot_a]

    @classmethod
    def generate_knockout_from_groups(cls, category, lucky_loser_ids=None, use_d_slots=False):
        """
        Transition from Group Stage to Knockout:
        1. Qualify top `qualifiers_per_group` teams from each group.
        2. Fill remaining spots up to next power-of-2 bracket when Lucky Losers enabled:
           - Uses organizer-selected `lucky_loser_ids` (from manual Chit Draw) if provided,
           - Otherwise selects top normalized Lucky Loser candidates across uneven/even groups.
        3. Compile ALL qualifiers into a unified leaderboard (per-tie normalized if groups are uneven).
        4. Seed bracket strictly and swap Round 1 pairings if needed to avoid same-group rematches.
        """
        from app.services.format_engine.single_elimination.logic import SingleEliminationFormat

        is_team_event = bool(category.max_players_per_team and category.max_players_per_team > 1)
        preview = cls.get_knockout_qualification_preview(category)

        qualified = list(preview["direct_qualifiers"])
        slots_to_fill = preview["slots_to_fill"]
        is_uneven = preview["is_uneven_groups"]

        if category.allow_lucky_losers and slots_to_fill > 0 and not use_d_slots:
            candidates_by_id = {p.id: p for p in preview["lucky_loser_candidates"]}
            selected_lls = []
            if lucky_loser_ids is not None:
                seen_ids = set()
                for ll_id in lucky_loser_ids:
                    if ll_id in candidates_by_id and ll_id not in seen_ids:
                        selected_lls.append(candidates_by_id[ll_id])
                        seen_ids.add(ll_id)
                    if len(selected_lls) == slots_to_fill:
                        break
            if not selected_lls:
                selected_lls = preview["lucky_loser_candidates"][:slots_to_fill]

            for ll in selected_lls:
                ll._is_lucky_loser = True
            qualified.extend(selected_lls)

        # Unified Leaderboard Seeding across ALL qualifiers
        prioritize_pts = bool(
            category
            and category.format
            in ("team_doubles_championship", "round_robin", "doubles_round_robin")
        )
        unified_ranked = sorted(
            qualified,
            key=lambda p: cls._cross_group_sort_key(
                p,
                is_uneven_groups=is_uneven,
                include_group_rank=False,
                prioritize_points=prioritize_pts,
            ),
            reverse=True,
        )

        participant_map = {}
        for i, participant in enumerate(unified_ranked):
            participant.seed = i + 1
            participant_map[participant.id] = participant

        db.session.commit()

        num_groups = len(preview["groups"])
        qual_per_grp = category.qualifiers_per_group or 2

        # Deterministic Cross-Pairing for 2-group Top-2 (A1 vs B2, B1 vs A2) and standard groups without lucky losers
        if slots_to_fill == 0 and (
            (num_groups == 2 and qual_per_grp in (1, 2))
            or (not is_team_event and not category.allow_lucky_losers)
        ):
            if num_groups == 2 and qual_per_grp == 2:
                # 2 Groups, Top 2: Semifinals A1 vs B2, B1 vs A2 -> Final
                gA_standings = cls.calculate_group_standings(preview["groups"][0].id)
                gB_standings = cls.calculate_group_standings(preview["groups"][1].id)
                a1, a2 = gA_standings[0], gA_standings[1]
                b1, b2 = gB_standings[0], gB_standings[1]

                matches = [
                    {
                        "category_id": category.id,
                        "round": 1,
                        "match_number": 1,
                        "participant1_id": a1.id,
                        "participant2_id": b2.id,
                        "bracket_type": "main",
                        "match_type": "knockout",
                        "match_stage": "semifinal",
                        "status": "pending",
                    },
                    {
                        "category_id": category.id,
                        "round": 1,
                        "match_number": 2,
                        "participant1_id": a2.id if is_team_event else b1.id,
                        "participant2_id": b1.id if is_team_event else a2.id,
                        "bracket_type": "main",
                        "match_type": "knockout",
                        "match_stage": "semifinal",
                        "status": "pending",
                    },
                    {
                        "category_id": category.id,
                        "round": 2,
                        "match_number": 1,
                        "participant1_id": None,
                        "participant2_id": None,
                        "bracket_type": "main",
                        "match_type": "knockout",
                        "match_stage": "final",
                        "status": "pending",
                    },
                ]
                if category.has_third_place_match:
                    matches.append(
                        {
                            "category_id": category.id,
                            "round": 2,
                            "match_number": 2,
                            "participant1_id": None,
                            "participant2_id": None,
                            "bracket_type": "third_place",
                            "match_type": "knockout",
                            "match_stage": "third_place",
                            "status": "pending",
                        }
                    )
            elif num_groups == 2 and qual_per_grp == 1:
                # 2 Groups, Top 1: Final A1 vs B1
                gA_standings = cls.calculate_group_standings(preview["groups"][0].id)
                gB_standings = cls.calculate_group_standings(preview["groups"][1].id)
                a1 = gA_standings[0]
                b1 = gB_standings[0]

                matches = [
                    {
                        "category_id": category.id,
                        "round": 1,
                        "match_number": 1,
                        "participant1_id": a1.id,
                        "participant2_id": b1.id,
                        "bracket_type": "main",
                        "match_type": "knockout",
                        "match_stage": "final",
                        "status": "pending",
                    }
                ]
            elif num_groups == 4 and qual_per_grp == 2:
                # 4 Groups, Top 2: QF A1 vs B2, C1 vs D2, B1 vs A2, D1 vs C2 -> SF -> Final
                gA = cls.calculate_group_standings(preview["groups"][0].id)
                gB = cls.calculate_group_standings(preview["groups"][1].id)
                gC = cls.calculate_group_standings(preview["groups"][2].id)
                gD = cls.calculate_group_standings(preview["groups"][3].id)

                matches = [
                    # QFs
                    {
                        "category_id": category.id,
                        "round": 1,
                        "match_number": 1,
                        "participant1_id": gA[0].id,
                        "participant2_id": gB[1].id,
                        "bracket_type": "main",
                        "match_type": "knockout",
                        "match_stage": "quarterfinal",
                        "status": "pending",
                    },
                    {
                        "category_id": category.id,
                        "round": 1,
                        "match_number": 2,
                        "participant1_id": gC[0].id,
                        "participant2_id": gD[1].id,
                        "bracket_type": "main",
                        "match_type": "knockout",
                        "match_stage": "quarterfinal",
                        "status": "pending",
                    },
                    {
                        "category_id": category.id,
                        "round": 1,
                        "match_number": 3,
                        "participant1_id": gB[0].id,
                        "participant2_id": gA[1].id,
                        "bracket_type": "main",
                        "match_type": "knockout",
                        "match_stage": "quarterfinal",
                        "status": "pending",
                    },
                    {
                        "category_id": category.id,
                        "round": 1,
                        "match_number": 4,
                        "participant1_id": gD[0].id,
                        "participant2_id": gC[1].id,
                        "bracket_type": "main",
                        "match_type": "knockout",
                        "match_stage": "quarterfinal",
                        "status": "pending",
                    },
                    # SFs
                    {
                        "category_id": category.id,
                        "round": 2,
                        "match_number": 1,
                        "participant1_id": None,
                        "participant2_id": None,
                        "bracket_type": "main",
                        "match_type": "knockout",
                        "match_stage": "semifinal",
                        "status": "pending",
                    },
                    {
                        "category_id": category.id,
                        "round": 2,
                        "match_number": 2,
                        "participant1_id": None,
                        "participant2_id": None,
                        "bracket_type": "main",
                        "match_type": "knockout",
                        "match_stage": "semifinal",
                        "status": "pending",
                    },
                    # Final
                    {
                        "category_id": category.id,
                        "round": 3,
                        "match_number": 1,
                        "participant1_id": None,
                        "participant2_id": None,
                        "bracket_type": "main",
                        "match_type": "knockout",
                        "match_stage": "final",
                        "status": "pending",
                    },
                ]
                if category.has_third_place_match:
                    matches.append(
                        {
                            "category_id": category.id,
                            "round": 3,
                            "match_number": 2,
                            "participant1_id": None,
                            "participant2_id": None,
                            "bracket_type": "third_place",
                            "match_type": "knockout",
                            "match_stage": "third_place",
                            "status": "pending",
                        }
                    )
            elif num_groups == 4 and qual_per_grp == 1:
                # 4 Groups, Top 1: SF A1 vs B1, C1 vs D1 -> Final
                gA = cls.calculate_group_standings(preview["groups"][0].id)
                gB = cls.calculate_group_standings(preview["groups"][1].id)
                gC = cls.calculate_group_standings(preview["groups"][2].id)
                gD = cls.calculate_group_standings(preview["groups"][3].id)

                matches = [
                    {
                        "category_id": category.id,
                        "round": 1,
                        "match_number": 1,
                        "participant1_id": gA[0].id,
                        "participant2_id": gB[0].id,
                        "bracket_type": "main",
                        "match_type": "knockout",
                        "match_stage": "semifinal",
                        "status": "pending",
                    },
                    {
                        "category_id": category.id,
                        "round": 1,
                        "match_number": 2,
                        "participant1_id": gC[0].id,
                        "participant2_id": gD[0].id,
                        "bracket_type": "main",
                        "match_type": "knockout",
                        "match_stage": "semifinal",
                        "status": "pending",
                    },
                    {
                        "category_id": category.id,
                        "round": 2,
                        "match_number": 1,
                        "participant1_id": None,
                        "participant2_id": None,
                        "bracket_type": "main",
                        "match_type": "knockout",
                        "match_stage": "final",
                        "status": "pending",
                    },
                ]
                if category.has_third_place_match:
                    matches.append(
                        {
                            "category_id": category.id,
                            "round": 2,
                            "match_number": 2,
                            "participant1_id": None,
                            "participant2_id": None,
                            "bracket_type": "third_place",
                            "match_type": "knockout",
                            "match_stage": "third_place",
                            "status": "pending",
                        }
                    )
            else:
                matches = SingleEliminationFormat._generate_single_elimination(
                    unified_ranked, use_manual_seeding=False
                )
                if len(preview["groups"]) >= 2:
                    cls._avoid_same_group_r1_rematches(matches, participant_map)
        else:
            # Bracket placement with Seed 1 top, Seed 2 bottom, Seed 3 lower, Seed 4 upper
            matches = SingleEliminationFormat._generate_single_elimination(
                unified_ranked, use_manual_seeding=False
            )

            # Avoid immediate Round-1 group-stage rematches when multiple groups exist
            if len(preview["groups"]) >= 2:
                cls._avoid_same_group_r1_rematches(matches, participant_map)

        # Apply Stage Targets, Caps, and Win-By Margins
        max_round = max(
            (m.get("round", 1) for m in matches if m.get("bracket_type") != "third_place"),
            default=1,
        )
        for match in matches:
            match["category_id"] = category.id
            r = match.get("round", 1)
            is_tp = match.get("bracket_type") == "third_place"

            if not match.get("match_stage"):
                if is_tp:
                    match["match_stage"] = "third_place"
                elif r == max_round:
                    match["match_stage"] = "final"
                elif r == max_round - 1 and max_round >= 2:
                    match["match_stage"] = "semifinal"
                elif r == max_round - 2 and max_round >= 3:
                    match["match_stage"] = "quarterfinal"
                else:
                    match["match_stage"] = "knockout"

            # Stage-specific scoring overrides
            ko_format = category.knockout_scoring_format
            if ko_format and ko_format in ("points", "games"):
                match["scoring_format"] = ko_format
            elif category.scoring_format:
                match["scoring_format"] = category.scoring_format

            is_pts = match.get("scoring_format") == "points"
            if match["match_stage"] == "semifinal" and category.semifinal_target:
                if is_pts:
                    match["points_to_win"] = category.semifinal_target
                else:
                    match["games_per_set"] = category.semifinal_target

            if match["match_stage"] == "final":
                if category.final_target:
                    if is_pts:
                        match["points_to_win"] = category.final_target
                    else:
                        match["games_per_set"] = category.final_target
                if category.final_num_sets:
                    match["num_sets"] = category.final_num_sets

            if category.win_by_margin:
                match["win_by_margin"] = category.win_by_margin
            if category.score_cap:
                match["score_cap"] = category.score_cap

        for match in matches:
            match["category_id"] = category.id
            if is_team_event and match.get("round") == 1:
                # Build rubbers for Round 1 fixtures AFTER rematch-avoidance finalizes pairings
                p1_obj = (
                    db.session.get(Participant, match["participant1_id"])
                    if match.get("participant1_id")
                    else None
                )
                p2_obj = (
                    db.session.get(Participant, match["participant2_id"])
                    if match.get("participant2_id")
                    else None
                )
                match["sub_matches"] = cls._build_team_rubbers(
                    category=category,
                    group_id=None,
                    round_num=1,
                    match_number=match["match_number"],
                    p1=p1_obj,
                    p2=p2_obj,
                    match_type="knockout",
                )

        if use_d_slots:
            for match in matches:
                if (match.get("round") or 1) == 1 and (
                    not match.get("participant1_id") or not match.get("participant2_id")
                ):
                    match["score1"] = "D."
                    match["score2"] = "D."

        return matches
