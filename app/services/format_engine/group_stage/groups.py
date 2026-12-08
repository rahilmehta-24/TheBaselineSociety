"""Group Stage structure calculation, snake seeding, and team auto-creation."""

import random

from app.domain.models import Group, Participant, PlayerCategoryTier, TeamMember, db


class GroupStageStructureMixin:
    @staticmethod
    def compute_target_bracket_size(num_qualifiers):
        """Return the smallest power-of-2 knockout bracket size >= num_qualifiers (min 2)."""
        if num_qualifiers <= 1:
            return 2
        return 1 << (num_qualifiers - 1).bit_length()

    @classmethod
    def compute_group_structure_options(
        cls, num_teams, qualifiers_per_group=2, include_degenerate=False
    ):
        """
        Compute viable Group Stage + Knockout structure options for `num_teams` teams/entries.
        Surfaces direct uneven splits (e.g., 11 teams -> 2 groups [6, 5], 4 qualifiers, 0 LL)
        alongside balanced Lucky Loser splits (e.g., 11 teams -> 3 groups [4, 4, 3], 6 + 2 LL -> 8 QF).
        """
        if not num_teams or num_teams < 2:
            return []

        q = max(1, qualifiers_per_group or 2)
        max_groups = min(16, max(2, num_teams // q))
        raw_options = []

        for g in range(2, max_groups + 1):
            base, rem = divmod(num_teams, g)
            sizes = [base + (1 if idx < rem else 0) for idx in range(g)]
            min_size = min(sizes)
            max_size = max(sizes)
            if min_size < 2:
                continue

            is_degenerate = min_size <= q
            direct_qualifiers = g * q
            target_bracket = cls.compute_target_bracket_size(direct_qualifiers)
            extra_slots = max(0, target_bracket - direct_qualifiers)
            non_qualifiers = max(0, num_teams - direct_qualifiers)
            group_ties = sum(s * (s - 1) // 2 for s in sizes)
            knockout_ties = max(0, target_bracket - 1)
            sizes_label = " + ".join(str(s) for s in sizes)
            round_label = cls.ROUND_NAMES.get(target_bracket, f"{target_bracket}-Team Bracket")

            if extra_slots == 0:
                raw_options.append(
                    {
                        "option_id": f"g{g}_ll0",
                        "num_groups": g,
                        "group_sizes": sizes,
                        "sizes_label": sizes_label,
                        "is_uneven": len(set(sizes)) > 1,
                        "is_degenerate": is_degenerate,
                        "qualifiers_per_group": q,
                        "direct_qualifiers": direct_qualifiers,
                        "allow_lucky_losers": False,
                        "lucky_losers_needed": 0,
                        "byes_count": 0,
                        "target_bracket": target_bracket,
                        "knockout_label": round_label,
                        "group_ties": group_ties,
                        "knockout_ties": knockout_ties,
                        "total_ties": group_ties + knockout_ties,
                        "max_group_size": max_size,
                        "min_group_size": min_size,
                        "title": f"{g} Groups ({sizes_label}) — Direct Top {q}/Group",
                        "summary": f"{direct_qualifiers} qualifiers → {target_bracket}-Team {round_label} (No Lucky Losers)",
                        "badge": "Even Split • Direct"
                        if len(set(sizes)) == 1
                        else "Uneven Split • No Lucky Losers",
                        "is_recommended": False,
                    }
                )
            else:
                # Option with Lucky Losers when enough non-qualifiers exist across groups
                if non_qualifiers >= extra_slots and not is_degenerate:
                    raw_options.append(
                        {
                            "option_id": f"g{g}_ll{extra_slots}",
                            "num_groups": g,
                            "group_sizes": sizes,
                            "sizes_label": sizes_label,
                            "is_uneven": len(set(sizes)) > 1,
                            "is_degenerate": is_degenerate,
                            "qualifiers_per_group": q,
                            "direct_qualifiers": direct_qualifiers,
                            "allow_lucky_losers": True,
                            "lucky_losers_needed": extra_slots,
                            "byes_count": 0,
                            "target_bracket": target_bracket,
                            "knockout_label": round_label,
                            "group_ties": group_ties,
                            "knockout_ties": knockout_ties,
                            "total_ties": group_ties + knockout_ties,
                            "max_group_size": max_size,
                            "min_group_size": min_size,
                            "title": f"{g} Groups ({sizes_label}) + {extra_slots} Lucky Loser{'s' if extra_slots > 1 else ''}",
                            "summary": f"{direct_qualifiers} direct + {extra_slots} Lucky Loser{'s' if extra_slots > 1 else ''} → {target_bracket}-Team {round_label}",
                            "badge": "Recommended • Balanced + Lucky Losers",
                            "is_recommended": False,
                        }
                    )

                # Alternative without Lucky Losers (R1 Byes in knockout)
                raw_options.append(
                    {
                        "option_id": f"g{g}_bye{extra_slots}",
                        "num_groups": g,
                        "group_sizes": sizes,
                        "sizes_label": sizes_label,
                        "is_uneven": len(set(sizes)) > 1,
                        "is_degenerate": is_degenerate,
                        "qualifiers_per_group": q,
                        "direct_qualifiers": direct_qualifiers,
                        "allow_lucky_losers": False,
                        "lucky_losers_needed": 0,
                        "byes_count": extra_slots,
                        "target_bracket": target_bracket,
                        "knockout_label": round_label,
                        "group_ties": group_ties,
                        "knockout_ties": knockout_ties,
                        "total_ties": group_ties + knockout_ties,
                        "max_group_size": max_size,
                        "min_group_size": min_size,
                        "title": f"{g} Groups ({sizes_label}) + {extra_slots} Knockout Bye{'s' if extra_slots > 1 else ''}",
                        "summary": f"{direct_qualifiers} direct qualifiers + {extra_slots} R1 Bye{'s' if extra_slots > 1 else ''} → {target_bracket}-Team {round_label}",
                        "badge": "With Round-1 Byes",
                        "is_recommended": False,
                    }
                )

        non_degenerate = [opt for opt in raw_options if not opt["is_degenerate"]]
        options = non_degenerate if (non_degenerate and not include_degenerate) else raw_options

        # Mark recommendations: prefer exact balanced split with size <= 4, or balanced Lucky Loser split with fewest ties
        if options:
            exact_even = [
                o
                for o in options
                if not o["is_uneven"] and o["lucky_losers_needed"] == 0 and o["byes_count"] == 0
            ]
            ll_balanced = [
                o for o in options if o["allow_lucky_losers"] and o["max_group_size"] <= 5
            ]
            direct_any = [
                o for o in options if o["lucky_losers_needed"] == 0 and o["byes_count"] == 0
            ]

            if exact_even and exact_even[0]["max_group_size"] <= 4:
                exact_even[0]["is_recommended"] = True
                exact_even[0]["badge"] = "Recommended • Clean Even Split"
            elif ll_balanced:
                # Pick Lucky Loser split with max_group_size <= 4 or smallest tie count
                ll_balanced.sort(
                    key=lambda o: (o["max_group_size"], o["lucky_losers_needed"], o["total_ties"])
                )
                ll_balanced[0]["is_recommended"] = True
                if direct_any:
                    direct_any[0]["badge"] = "Direct Option • No Lucky Losers"
            elif direct_any:
                direct_any[0]["is_recommended"] = True
                direct_any[0]["badge"] = "Recommended • Direct Split"

        return options

    @staticmethod
    def _build_group_target_sizes(num_participants, num_groups, teams_per_group=None):
        """Return balanced group sizes summing to num_participants across num_groups."""
        if num_groups <= 0:
            return []
        base_size, remainder = divmod(num_participants, num_groups)
        target_sizes = []
        remaining = num_participants
        for idx in range(num_groups):
            if teams_per_group:
                taken = min(remaining, teams_per_group)
                target_sizes.append(taken)
                remaining -= taken
            else:
                size = base_size + (1 if idx < remainder else 0)
                target_sizes.append(size)
                remaining -= size
        return target_sizes

    @classmethod
    def _assign_groups_snake(cls, participants, groups, teams_per_group=None):
        """Distribute sorted participants across `groups` using balanced snake seeding."""
        num_groups = len(groups)
        if num_groups <= 0 or not participants:
            return

        participants_sorted = sorted(
            participants, key=lambda p: (p.manual_seed or p.seed or 999, p.id or 0)
        )
        num_participants = len(participants_sorted)
        target_sizes = cls._build_group_target_sizes(
            num_participants, num_groups, teams_per_group=teams_per_group
        )

        group_counts = [0] * num_groups
        snake_order = []
        for round_num in range(num_participants):
            if round_num % 2 == 0:
                snake_order.extend(range(num_groups))
            else:
                snake_order.extend(reversed(range(num_groups)))

        snake_idx = 0
        assigned_count = 0
        total_capacity = sum(target_sizes)

        for participant in participants_sorted:
            if assigned_count >= total_capacity:
                break
            while snake_idx < len(snake_order):
                candidate_group = snake_order[snake_idx]
                snake_idx += 1
                if group_counts[candidate_group] < target_sizes[candidate_group]:
                    participant.group_id = groups[candidate_group].id
                    group_counts[candidate_group] += 1
                    assigned_count += 1
                    break

    @classmethod
    def generate(cls, category, participants):
        """
        Generate round-robin fixtures and 3-rubber child matches (Singles + 2 Doubles)
        for team tournaments.
        """
        num_groups = category.num_groups or 2
        teams_per_group = category.teams_per_group
        matches_per_pair = category.matches_per_team_pair or 1
        is_team_event = bool(category.max_players_per_team and category.max_players_per_team > 1)

        # 1. Reuse existing groups if already configured with timings, or create new ones
        existing_groups = Group.query.filter_by(category_id=category.id).order_by(Group.id).all()
        groups = []
        for i in range(num_groups):
            g_name = f"Group {chr(65 + i)}"
            matched_g = next((g for g in existing_groups if g.name == g_name), None)
            if matched_g:
                groups.append(matched_g)
            else:
                new_g = Group(category_id=category.id, name=g_name)
                db.session.add(new_g)
                db.session.flush()
                groups.append(new_g)

        # Remove extra existing groups if num_groups decreased
        for eg in existing_groups:
            if eg not in groups:
                for p in participants:
                    if p.group_id == eg.id:
                        p.group_id = None
                db.session.delete(eg)
        db.session.flush()

        # Preserve organizer's explicit valid group assignments if everyone is already assigned;
        # otherwise distribute fairly via balanced snake seeding.
        valid_group_ids = {g.id for g in groups}
        all_preassigned = bool(participants) and all(
            p.group_id in valid_group_ids for p in participants
        )
        if not all_preassigned:
            cls._assign_groups_snake(participants, groups, teams_per_group=teams_per_group)

        db.session.commit()

        # Delete empty groups
        active_groups = []
        for group in groups:
            group_participants = [p for p in participants if p.group_id == group.id]
            if len(group_participants) == 0:
                db.session.delete(group)
            else:
                active_groups.append(group)
        db.session.commit()

        matches = []
        match_number = 1

        for group in active_groups:
            group_participants = [p for p in participants if p.group_id == group.id]
            n = len(group_participants)
            if n < 2:
                continue

            # Berger / Circle method setup
            items = list(group_participants)
            if n % 2 != 0:
                items.append(None)  # Dummy participant for Bye

            total_items = len(items)
            rounds_count = total_items - 1
            half = total_items // 2

            for match_iteration in range(matches_per_pair):
                current_items = list(items)
                round_offset = match_iteration * rounds_count

                for r in range(rounds_count):
                    round_num = round_offset + r + 1
                    is_final = r == rounds_count - 1 and match_iteration == matches_per_pair - 1

                    for idx in range(half):
                        p1 = current_items[idx]
                        p2 = current_items[total_items - 1 - idx]

                        if p1 is not None and p2 is not None:
                            parent_match = {
                                "category_id": category.id,
                                "group_id": group.id,
                                "round": round_num,
                                "match_number": match_number,
                                "participant1_id": p1.id,
                                "participant2_id": p2.id,
                                "match_type": "group_stage",
                                "match_stage": "group",
                                "is_final_group_round": is_final,
                                "status": "pending",
                            }
                            if category:
                                if category.scoring_format:
                                    parent_match["scoring_format"] = category.scoring_format
                                if category.points_to_win:
                                    parent_match["points_to_win"] = category.points_to_win
                                if category.games_per_set:
                                    parent_match["games_per_set"] = category.games_per_set
                                if category.win_by_margin:
                                    parent_match["win_by_margin"] = category.win_by_margin
                                if category.score_cap:
                                    parent_match["score_cap"] = category.score_cap

                            if is_team_event:
                                sub_rubbers = cls._build_team_rubbers(
                                    category=category,
                                    group_id=group.id,
                                    round_num=round_num,
                                    match_number=match_number,
                                    p1=p1,
                                    p2=p2,
                                    match_type="group_stage",
                                )
                                parent_match["sub_matches"] = sub_rubbers

                            matches.append(parent_match)
                            match_number += 1

                    # Rotate: items[0] stays, rest rotates clockwise
                    current_items = [current_items[0]] + [current_items[-1]] + current_items[1:-1]

        return matches

    @classmethod
    def auto_create_teams(cls, category_id, randomize_groups=False):
        """
        Mode B: Automatic 1-Click Team Creation.
        Draws 1 player per Skill Tier (A..L based on K) into each balanced squad
        and assigns teams to groups using balanced snake seeding (optionally shuffled first).
        """
        from app.domain.models import Category

        category = Category.query.get_or_404(category_id)
        tiers = PlayerCategoryTier.query.filter_by(category_id=category_id).all()

        if not tiers:
            raise ValueError("No player tiers found. Please create player tiers first.")

        k = max(2, min(12, category.max_players_per_team or 5))
        active_tiers = list("ABCDEFGHIJKL"[:k])
        tier_map = {letter: [] for letter in active_tiers}
        for t in tiers:
            if t.tier in tier_map:
                tier_map[t.tier].append(t)

        num_teams = len(tiers) // k
        if num_teams < 2:
            raise ValueError(
                f"Need at least {k * 2} players across tiers to form at least 2 teams."
            )

        for tier_letter in active_tiers:
            if len(tier_map[tier_letter]) < num_teams:
                raise ValueError(
                    f"Tier {tier_letter} has only {len(tier_map[tier_letter])} players, "
                    f"but {num_teams} are needed (1 per team)."
                )

        for tier_letter in tier_map:
            random.shuffle(tier_map[tier_letter])

        # Delete existing teams and team members in setup mode
        existing_teams = Participant.query.filter_by(category_id=category_id).all()
        for p in existing_teams:
            db.session.delete(p)
        db.session.flush()

        cat_groups = Group.query.filter_by(category_id=category_id).order_by(Group.id).all()
        if not cat_groups and (category.has_group_stage or category.format == "group_stage"):
            num_g = max(2, min(16, int(category.num_groups or 2)))
            for gi in range(num_g):
                g_obj = Group(category_id=category.id, name=f"Group {chr(65 + gi)}")
                db.session.add(g_obj)
            db.session.flush()
            cat_groups = Group.query.filter_by(category_id=category_id).order_by(Group.id).all()

        created_teams = []
        for i in range(num_teams):
            captain_tier = tier_map["A"][i]
            team_name = f"Team {i + 1}"
            team_p = Participant(
                tournament_id=category.tournament_id,
                category_id=category.id,
                name=team_name,
                player_id=captain_tier.player_id,
                group_id=None,
            )
            db.session.add(team_p)
            db.session.flush()

            for order, tier_letter in enumerate(active_tiers, start=1):
                t_item = tier_map[tier_letter][i]
                role = "captain" if order == 1 else ("vice_captain" if order == 2 else "member")
                tier_role = role if order <= 2 else "player"
                db.session.add(
                    TeamMember(
                        participant_id=team_p.id,
                        player_id=t_item.player_id,
                        role=role,
                        tier=tier_letter,
                        roster_order=order,
                    )
                )
                t_item.is_drafted = True
                t_item.role = tier_role

            created_teams.append(team_p)

        # Distribute newly created teams fairly using balanced snake seeding
        if cat_groups:
            target_order = list(created_teams)
            if randomize_groups:
                random.shuffle(target_order)
            cls._assign_groups_snake(
                target_order, cat_groups, teams_per_group=category.teams_per_group
            )

        db.session.commit()
        return created_teams
