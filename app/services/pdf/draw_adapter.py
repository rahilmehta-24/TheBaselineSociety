"""Draw Export Adapter for TourneyPro.

Converts saved Single Elimination and Knockout tournament matches into a
normalized, read-only presentation structure suitable for static HTML/PDF rendering.
STRICT DATA INTEGRITY:
Never generates, reseeds, shuffles, mutates, advances, or recalculates tournament data.
"""

import re
from typing import Any, Dict, List, Optional
from app.domain.models import db, Tournament, Category, Group, Match, Participant, Player
from app.services.utils.scheduler import extract_participant_players


class DrawExportAdapter:
    """Read-only presentation adapter for saved tournament draws."""

    @staticmethod
    def get_round_name(round_num: int, total_rounds: int) -> str:
        """Return conventional round title based on proximity to the Final."""
        diff = total_rounds - round_num
        if diff == 0:
            return "Final"
        elif diff == 1:
            return "Semi-Finals"
        elif diff == 2:
            return "Quarter-Finals"
        elif diff == 3:
            return "Round of 16"
        elif diff == 4:
            return "Round of 32"
        elif diff == 5:
            return "Round of 64"
        elif diff == 6:
            return "Round of 128"
        return f"Round {round_num}"

    @staticmethod
    def format_participant_name(
        participant: Optional[Participant], player_cache: Optional[Dict[str, Any]] = None
    ) -> str:
        """Format singles player or doubles pair name cleanly without redundant DB queries."""
        if not participant:
            return "TBD"
        if player_cache is None:
            player_cache = {}
        players = extract_participant_players(participant, player_cache=player_cache)
        names = [
            pl["name"] for pl in players if pl.get("name") and pl["name"] not in ("TBD", "Bye")
        ]
        if names:
            return " / ".join(names)
        return participant.name or "TBD"

    @staticmethod
    def format_participant_slot(
        participant: Optional[Participant],
        match: Match,
        is_p1: bool,
        player_cache: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Build normalized display structure for a participant slot in a match."""
        is_bye = False
        p_name = ""
        seed = None

        if participant:
            p_name = DrawExportAdapter.format_participant_name(
                participant, player_cache=player_cache
            )
            seed = participant.manual_seed or participant.seed
        else:
            other_p = match.participant2 if is_p1 else match.participant1
            # Check if this slot represents a Bye or D. slot
            is_explicit_d_slot = (match.score1 == "D." or match.score2 == "D.")
            is_bye_match = (
                is_explicit_d_slot
                or (match.score1 == "Bye" or match.score2 == "Bye")
                or (match.round == 1 and other_p is not None and match.status == "completed")
            )
            if is_bye_match:
                if is_explicit_d_slot:
                    p_name = "D."
                else:
                    is_seeded_bye = bool(
                        other_p
                        and (getattr(other_p, "manual_seed", None) or getattr(other_p, "seed", None))
                    )
                    p_name = "Bye" if is_seeded_bye else "D."
                is_bye = True
            else:
                p_name = "TBD"

        is_winner = False
        if match.winner_id and participant and match.winner_id == participant.id:
            is_winner = True

        raw_score = match.score1 if is_p1 else match.score2
        score_display = ""
        if raw_score and str(raw_score).strip().lower() != "bye":
            score_display = str(raw_score).strip()

        return {
            "id": participant.id if participant else None,
            "name": p_name,
            "seed": seed,
            "is_winner": is_winner,
            "is_bye": is_bye,
            "score": score_display,
        }

    @staticmethod
    def format_match_score(match: Match, p1_data: Dict[str, Any], p2_data: Dict[str, Any]) -> str:
        """Return a single winner-perspective match score string with full tiebreak points."""
        if p2_data.get("is_winner") and p2_data.get("score"):
            raw_score = p2_data["score"]
        else:
            raw_score = p1_data.get("score") or p2_data.get("score") or ""
        if not raw_score or raw_score.lower() == "bye":
            return ""

        cat = getattr(match, "category", None)
        scoring_format = getattr(match, "scoring_format", None) or (
            getattr(cat, "scoring_format", None) if cat else None
        )
        num_sets = (
            getattr(match, "num_sets", None)
            or (getattr(cat, "num_sets", None) if cat else None)
            or 1
        )

        formatted_sets = []
        for idx, set_str in enumerate(raw_score.split(", "), start=1):
            tb_match = re.match(r"^(\d+)-(\d+)\((\d+)\)$", set_str.strip())
            if tb_match:
                g1 = int(tb_match.group(1))
                g2 = int(tb_match.group(2))
                tb_loser = int(tb_match.group(3))
                is_super_tb = (g1 == 1 and g2 == 0) or (g1 == 0 and g2 == 1)
                is_final_10pt = (
                    scoring_format == "traditional_sets" and num_sets >= 3 and idx == num_sets
                ) or is_super_tb
                tb_target = 10 if is_final_10pt else 7
                tb_winner = max(tb_target, tb_loser + 2)
                if g1 >= g2:
                    formatted_sets.append(f"{g1}-{g2}({tb_winner}-{tb_loser})")
                else:
                    formatted_sets.append(f"{g1}-{g2}({tb_loser}-{tb_winner})")
            else:
                formatted_sets.append(set_str.strip())
        return ", ".join(formatted_sets)

    @staticmethod
    def format_match_card(
        match: Match,
        round_num: int,
        total_rounds: int,
        player_cache: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Convert a database Match record into a normalized match card structure."""
        p1_data = DrawExportAdapter.format_participant_slot(
            match.participant1, match, is_p1=True, player_cache=player_cache
        )
        p2_data = DrawExportAdapter.format_participant_slot(
            match.participant2, match, is_p1=False, player_cache=player_cache
        )

        time_str = ""
        if match.scheduled_time:
            from app.services.utils.time_utils import format_datetime_ist

            time_str = f"{format_datetime_ist(match.scheduled_time, '%d %b %H:%M')} IST"

        return {
            "id": match.id,
            "match_number": match.match_number,
            "round": match.round,
            "round_name": DrawExportAdapter.get_round_name(round_num, total_rounds),
            "status": match.status or "pending",
            "court_name": match.court_name or "",
            "scheduled_time": time_str,
            "p1": p1_data,
            "p2": p2_data,
            "match_score": DrawExportAdapter.format_match_score(match, p1_data, p2_data),
        }

    @staticmethod
    def _create_bye_match_card(match_num: int, round_num: int, total_rounds: int) -> Dict[str, Any]:
        """Create a lightweight bye placeholder match card for proper grid alignment."""
        return {
            "id": None,
            "match_number": match_num,
            "round": round_num,
            "round_name": DrawExportAdapter.get_round_name(round_num, total_rounds),
            "status": "completed",
            "court_name": "",
            "scheduled_time": "",
            "p1": {
                "id": None,
                "name": "Bye",
                "seed": None,
                "is_winner": True,
                "is_bye": True,
                "score": "",
            },
            "p2": {
                "id": None,
                "name": "Bye",
                "seed": None,
                "is_winner": False,
                "is_bye": True,
                "score": "",
            },
            "match_score": "",
        }

    @classmethod
    def _pad_round_matches(
        cls,
        matches_list: List[Dict[str, Any]],
        target_len: int,
        round_num: int,
        total_rounds: int,
    ) -> List[Dict[str, Any]]:
        """Pad round matches to target power-of-2 length so bracket rows align seamlessly."""
        padded = list(matches_list)
        while len(padded) < target_len:
            padded.append(cls._create_bye_match_card(len(padded) + 1, round_num, total_rounds))
        return padded

    @staticmethod
    def build_grid_cells(
        round_matches_list: List[List[Dict[str, Any]]], target_card: Optional[Dict[str, Any]] = None
    ) -> List[List[Dict[str, Any]]]:
        """
        Generate mathematical table-grid cells for pixel-perfect bracket trees and connectors.
        Guarantees that match boxes and connectors align seamlessly without client-side JS.
        """
        num_rounds = len(round_matches_list)
        if num_rounds == 0 or len(round_matches_list[0]) == 0:
            return []

        num_r1_matches = len(round_matches_list[0])
        total_rows = num_r1_matches * 2

        rows_cells: List[List[Dict[str, Any]]] = [[] for _ in range(total_rows)]

        for r in range(num_rounds):
            span = 2 ** (r + 1)
            matches_in_r = round_matches_list[r]

            for m_idx, match in enumerate(matches_in_r):
                start_row = m_idx * span
                if start_row < total_rows:
                    rows_cells[start_row].append(
                        {
                            "type": "match",
                            "data": match,
                            "rowspan": span,
                            "width": f"{max(12, int(72 / (num_rounds + (1 if target_card else 0))))}%",
                        }
                    )

            # Connectors between round r and round r+1
            if r < num_rounds - 1:
                half_sub = span // 2
                pairs_count = len(matches_in_r) // 2
                pair_span = 2 * span

                for p in range(pairs_count):
                    p_start = p * pair_span
                    if p_start + 3 * half_sub < total_rows:
                        # Sub-block 0: empty above top branch
                        rows_cells[p_start].append(
                            {"type": "conn", "rowspan": half_sub, "classes": "c-top-branch"}
                        )
                        rows_cells[p_start].append(
                            {"type": "conn_stem", "rowspan": half_sub, "classes": "c-empty"}
                        )

                        # Sub-block 1: top vertical bar
                        rows_cells[p_start + half_sub].append(
                            {"type": "conn", "rowspan": half_sub, "classes": "c-vert"}
                        )
                        rows_cells[p_start + half_sub].append(
                            {"type": "conn_stem", "rowspan": half_sub, "classes": "c-empty"}
                        )

                        # Sub-block 2: bottom vertical bar + stem to next round
                        rows_cells[p_start + 2 * half_sub].append(
                            {"type": "conn", "rowspan": half_sub, "classes": "c-vert"}
                        )
                        rows_cells[p_start + 2 * half_sub].append(
                            {"type": "conn_stem", "rowspan": half_sub, "classes": "c-stem"}
                        )

                        # Sub-block 3: empty below bottom branch
                        rows_cells[p_start + 3 * half_sub].append(
                            {"type": "conn", "rowspan": half_sub, "classes": "c-bot-branch"}
                        )
                        rows_cells[p_start + 3 * half_sub].append(
                            {"type": "conn_stem", "rowspan": half_sub, "classes": "c-empty"}
                        )

        # Target card (Champion or Section Advancer)
        if target_card:
            stem_start = total_rows // 2
            rows_cells[0].append(
                {"type": "target_stem_top", "rowspan": stem_start, "classes": "c-empty"}
            )
            rows_cells[stem_start].append(
                {"type": "target_stem", "rowspan": total_rows - stem_start, "classes": "c-stem"}
            )
            rows_cells[0].append(
                {"type": "target", "data": target_card, "rowspan": total_rows, "width": "16%"}
            )

        # Ensure no row is completely empty so xhtml2pdf / PmlTable never encounters 0-cell <tr>
        for r_idx in range(total_rows):
            if len(rows_cells[r_idx]) == 0:
                rows_cells[r_idx].append({"type": "conn", "rowspan": 1, "classes": "c-empty"})

        return rows_cells

    @classmethod
    def _build_pool_pages(
        cls,
        category: Category,
        pool_matches: List[Match],
        player_cache: Optional[Dict[str, Any]] = None,
        tournament: Optional[Tournament] = None,
    ) -> List[Dict[str, Any]]:
        """Build read-only PDF pages for Group Stage pools or Round Robin leagues."""
        groups = Group.query.filter_by(category_id=category.id).order_by(Group.id).all()
        all_participants = Participant.query.filter_by(category_id=category.id).all()
        is_team_league = bool(category.max_players_per_team and category.max_players_per_team > 1)
        is_round_robin = category.format in ("round_robin", "doubles_round_robin")

        if is_round_robin:
            s_date = category.start_date or (tournament.start_date if tournament else None)
            date_str = s_date.strftime("%d %b %Y") if s_date else ""
            matrix_blocks: List[Dict[str, Any]] = []
            if groups:
                for g in groups:
                    g_matches = [m for m in pool_matches if m.group_id == g.id]
                    g_parts = [p for p in all_participants if p.group_id == g.id]
                    raw_name = (g.name or "GROUP").strip()
                    if raw_name.lower().startswith("group "):
                        group_label = f"GROUP - {raw_name[6:].strip().upper()}"
                    else:
                        group_label = raw_name.upper()
                    matrix_blocks.append(
                        cls._format_round_robin_matrix_block(
                            group_label=group_label,
                            date_str=date_str,
                            time_str=getattr(g, "start_time", None) or category.start_time or "",
                            participants=g_parts,
                            matches=g_matches,
                            player_cache=player_cache,
                        )
                    )
            else:
                matrix_blocks.append(
                    cls._format_round_robin_matrix_block(
                        group_label=(category.name or "POOL").upper(),
                        date_str=date_str,
                        time_str=category.start_time or "",
                        participants=all_participants,
                        matches=pool_matches,
                        player_cache=player_cache,
                    )
                )

            chunk_size = 2 if groups else 1
            pages: List[Dict[str, Any]] = []
            chunks = [
                matrix_blocks[i : i + chunk_size]
                for i in range(0, len(matrix_blocks), chunk_size)
            ]
            for idx, chunk in enumerate(chunks):
                pages.append(
                    {
                        "layout": "round_robin_matrix",
                        "page_num": idx + 1,
                        "total_pages": len(chunks),
                        "section_badge": "Round Robin Draw",
                        "section_title": (
                            f"Groups {idx * chunk_size + 1}–{idx * chunk_size + len(chunk)} of {len(matrix_blocks)}"
                            if groups
                            else "Official Round Robin Matrix"
                        ),
                        "section_subtitle": "Cross-Table Match Sheet & Standings",
                        "matrix_blocks": chunk,
                        "is_final_page": idx == len(chunks) - 1,
                    }
                )
            return pages

        # Bucket matches and standings by group (or single pool for group_stage)
        group_blocks: List[Dict[str, Any]] = []
        if groups:
            for g in groups:
                g_matches = [m for m in pool_matches if m.group_id == g.id]
                g_parts = [p for p in all_participants if p.group_id == g.id]
                group_blocks.append(
                    cls._format_single_group_block(
                        title=g.name,
                        start_time=getattr(g, "start_time", None),
                        assigned_courts=getattr(g, "assigned_courts", None),
                        participants=g_parts,
                        matches=g_matches,
                        is_team_league=is_team_league,
                        player_cache=player_cache,
                    )
                )
        else:
            group_blocks.append(
                cls._format_single_group_block(
                    title=f"{category.name} — Pool Standings & Fixtures",
                    start_time=category.start_time,
                    assigned_courts=category.court_names,
                    participants=all_participants,
                    matches=pool_matches,
                    is_team_league=is_team_league,
                    player_cache=player_cache,
                )
            )

        # 3 groups per page for Group Stage (teams-per-group sheet); 1 pool per page for Round Robin
        chunk_size = 3 if groups else 1
        layout_name = "groups_teams_only" if groups else "groups"
        pages: List[Dict[str, Any]] = []
        chunks = [group_blocks[i : i + chunk_size] for i in range(0, len(group_blocks), chunk_size)]
        for idx, chunk in enumerate(chunks):
            pages.append(
                {
                    "layout": layout_name,
                    "page_num": idx + 1,
                    "total_pages": len(chunks),
                    "section_badge": "Group Stage Draw" if groups else "Round Robin Draw",
                    "section_title": (
                        f"Groups {idx * chunk_size + 1}–{idx * chunk_size + len(chunk)} of {len(group_blocks)} (Teams per Group)"
                        if groups
                        else "Official Pool Table & Fixtures"
                    ),
                    "section_subtitle": (
                        "Official Teams Assigned per Group"
                        if groups
                        else "Official Standings & Scheduled Ties"
                    ),
                    "group_blocks": chunk,
                    "is_final_page": idx == len(chunks) - 1,
                }
            )
        return pages

    @classmethod
    def _format_round_robin_matrix_block(
        cls,
        group_label: str,
        date_str: str,
        time_str: str,
        participants: List[Participant],
        matches: List[Match],
        player_cache: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Serialize one Round Robin group into a cross-table matrix structure."""
        ordered_parts = sorted(
            participants,
            key=lambda p: (p.seed if p.seed is not None else 9999, p.id),
        )

        match_lookup: Dict[tuple, Match] = {}
        wins: Dict[int, int] = {p.id: 0 for p in ordered_parts}
        losses: Dict[int, int] = {p.id: 0 for p in ordered_parts}
        for m in matches:
            if m.participant1_id and m.participant2_id:
                match_lookup[(m.participant1_id, m.participant2_id)] = m
                match_lookup[(m.participant2_id, m.participant1_id)] = m
                if m.status == "completed" and m.winner_id:
                    if m.winner_id == m.participant1_id:
                        wins[m.participant1_id] = wins.get(m.participant1_id, 0) + 1
                        losses[m.participant2_id] = losses.get(m.participant2_id, 0) + 1
                    elif m.winner_id == m.participant2_id:
                        wins[m.participant2_id] = wins.get(m.participant2_id, 0) + 1
                        losses[m.participant1_id] = losses.get(m.participant1_id, 0) + 1

        # Fallback to persisted group_wins / group_losses if match records lack winner_id
        for p in ordered_parts:
            if wins[p.id] == 0 and losses[p.id] == 0 and ((p.group_wins or 0) or (p.group_losses or 0)):
                wins[p.id] = p.group_wins or 0
                losses[p.id] = p.group_losses or 0

        # Rank participants with at least 1 played match
        ranked_parts = sorted(
            ordered_parts,
            key=lambda p: (
                -wins.get(p.id, 0),
                losses.get(p.id, 0),
                -((p.group_points or 0) - (getattr(p, "group_points_conceded", 0) or 0)),
                -(p.group_points or 0),
                p.seed if p.seed is not None else 9999,
                p.id,
            ),
        )
        pos_by_id: Dict[int, int] = {p.id: idx for idx, p in enumerate(ranked_parts, start=1)}

        rows: List[Dict[str, Any]] = []
        for p_row in ordered_parts:
            p_name = cls.format_participant_name(p_row, player_cache=player_cache).upper()
            row_cells: List[Dict[str, Any]] = []
            for p_col in ordered_parts:
                if p_row.id == p_col.id:
                    row_cells.append({"is_diagonal": True, "score": "", "is_winner": False})
                    continue
                m = match_lookup.get((p_row.id, p_col.id))
                if m and m.status == "completed":
                    raw_score = m.score1 if m.participant1_id == p_row.id else m.score2
                    score_str = (
                        str(raw_score).strip()
                        if raw_score and str(raw_score).strip().lower() != "bye"
                        else ""
                    )
                    if not score_str:
                        p1_d = cls.format_participant_slot(
                            m.participant1, m, True, player_cache=player_cache
                        )
                        p2_d = cls.format_participant_slot(
                            m.participant2, m, False, player_cache=player_cache
                        )
                        score_str = cls.format_match_score(m, p1_d, p2_d)
                    row_cells.append(
                        {
                            "is_diagonal": False,
                            "score": score_str,
                            "is_winner": bool(m.winner_id and m.winner_id == p_row.id),
                        }
                    )
                else:
                    row_cells.append({"is_diagonal": False, "score": "", "is_winner": False})

            w_val = wins.get(p_row.id, 0)
            l_val = losses.get(p_row.id, 0)
            played = (w_val + l_val) > 0
            rows.append(
                {
                    "name": p_name,
                    "cells": row_cells,
                    "w": str(w_val) if played else "",
                    "l": str(l_val) if played else "",
                    "pos": str(pos_by_id[p_row.id]) if played else "",
                }
            )

        num_players = len(ordered_parts)
        return {
            "group_label": group_label,
            "date_str": date_str,
            "time_str": time_str,
            "num_players": num_players,
            "total_cols": num_players + 4,
            "rows": rows,
        }

    @classmethod
    def _format_single_group_block(
        cls,
        title: str,
        start_time: Optional[str],
        assigned_courts: Optional[str],
        participants: List[Participant],
        matches: List[Match],
        is_team_league: bool,
        player_cache: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Serialize one group's standings table and fixtures for read-only PDF display."""
        sorted_parts = sorted(
            participants,
            key=lambda p: (
                -(p.group_wins or 0),
                -((p.group_points or 0) - (getattr(p, "group_points_conceded", 0) or 0)),
                -(p.group_points or 0),
                (p.group_losses or 0),
                p.seed if p.seed is not None else 9999,
                p.id,
            ),
        )
        standings_rows = []
        roster_by_participant_id: Dict[int, List[str]] = {}
        for idx, p in enumerate(sorted_parts, start=1):
            roster_names = []
            if is_team_league and getattr(p, "team_members", None):
                for tm in sorted(p.team_members, key=lambda x: x.roster_order or 99):
                    if tm.player:
                        suffix = " (C)" if tm.role == "captain" else ""
                        roster_names.append(f"{tm.player.name}{suffix}")
            roster_by_participant_id[p.id] = roster_names
            pts_for = p.group_points or 0
            pts_against = getattr(p, "group_points_conceded", 0) or 0
            standings_rows.append(
                {
                    "rank": idx,
                    "name": cls.format_participant_name(p, player_cache=player_cache)
                    if not is_team_league
                    else (p.display_name_with_captain or p.name or "TBD"),
                    "roster": ", ".join(roster_names),
                    "players": roster_names,
                    "wins": p.group_wins or 0,
                    "losses": p.group_losses or 0,
                    "points": pts_for,
                    "diff": pts_for - pts_against,
                }
            )

        # Build spreadsheet-style Team -> Player grid bands (ordered by seed, id)
        draw_ordered_parts = sorted(
            participants,
            key=lambda p: (p.seed if p.seed is not None else 9999, p.id),
        )
        team_columns = []
        for p in draw_ordered_parts:
            display_name = (
                (p.display_name_with_captain or p.name or "TBD")
                if is_team_league
                else cls.format_participant_name(p, player_cache=player_cache)
            )
            players = list(roster_by_participant_id.get(p.id, []))
            if not players and not is_team_league and " / " in display_name:
                players = [part.strip() for part in display_name.split(" / ") if part.strip()]
            team_columns.append({"name": display_name, "players": players})

        num_teams = len(team_columns)
        if num_teams == 0:
            col_count = 1
            team_bands = []
        else:
            num_bands = (num_teams + 5) // 6 if num_teams > 6 else 1
            col_count = (num_teams + num_bands - 1) // num_bands
            col_width_pct = f"{100.0 / col_count:.2f}%"
            team_bands = []
            for start in range(0, num_teams, col_count):
                band_cols = team_columns[start : start + col_count]
                while len(band_cols) < col_count:
                    band_cols.append({"name": "", "players": []})
                max_players = max((len(c["players"]) for c in band_cols), default=0)
                player_rows = [
                    [c["players"][r_idx] if r_idx < len(c["players"]) else "" for c in band_cols]
                    for r_idx in range(max_players)
                ]
                team_bands.append(
                    {
                        "teams": [c["name"] for c in band_cols],
                        "col_width_pct": col_width_pct,
                        "rows": player_rows,
                    }
                )

        fixture_rows = []
        for m in sorted(matches, key=lambda x: (x.round or 0, x.match_number or 0, x.id)):
            p1_name = (
                (m.participant1.display_name_with_captain or m.participant1.name or "TBD")
                if is_team_league and m.participant1
                else cls.format_participant_name(m.participant1, player_cache=player_cache)
            )
            p2_name = (
                (m.participant2.display_name_with_captain or m.participant2.name or "TBD")
                if is_team_league and m.participant2
                else cls.format_participant_name(m.participant2, player_cache=player_cache)
            )
            if m.score1 and m.score2:
                score_text = f"{m.score1} – {m.score2}"
            elif m.score1:
                score_text = m.score1
            else:
                score_text = "—"
            time_parts = []
            if m.scheduled_time:
                from app.services.utils.time_utils import format_datetime_ist

                time_parts.append(f"{format_datetime_ist(m.scheduled_time, '%d %b %H:%M')} IST")
            if m.court_name:
                time_parts.append(m.court_name)
            fixture_rows.append(
                {
                    "match_number": m.match_number or m.id,
                    "round": m.round or 1,
                    "p1_name": p1_name,
                    "p2_name": p2_name,
                    "winner_side": 1
                    if m.winner_id and m.winner_id == m.participant1_id
                    else (2 if m.winner_id and m.winner_id == m.participant2_id else 0),
                    "score": score_text,
                    "status": (m.status or "scheduled").replace("_", " ").title(),
                    "schedule": " • ".join(time_parts) if time_parts else "TBD",
                }
            )

        meta_parts = []
        if start_time:
            meta_parts.append(f"Start: {start_time}")
        if assigned_courts:
            meta_parts.append(f"Courts: {assigned_courts}")
        return {
            "title": title,
            "meta": " | ".join(meta_parts),
            "is_team_league": is_team_league,
            "col_count": col_count,
            "team_bands": team_bands,
            "standings": standings_rows,
            "fixtures": fixture_rows,
        }

    @classmethod
    def adapt(cls, tournament: Tournament, category: Category) -> Dict[str, Any]:
        """
        Load authoritative persisted draw and adapt it into presentation pages.
        Supports Knockout brackets, Group Stage pools, Round Robin leagues, or combined stages.
        Does NOT alter or regenerate any records.
        """
        all_top_matches = (
            Match.query.options(
                db.joinedload(Match.participant1),
                db.joinedload(Match.participant2),
                db.joinedload(Match.winner),
            )
            .filter(
                Match.category_id == category.id,
                Match.parent_match_id.is_(None),
            )
            .order_by(Match.round, Match.match_number)
            .all()
        )

        knockout_matches = [m for m in all_top_matches if m.match_type == "knockout"]
        pool_matches = [
            m
            for m in all_top_matches
            if m.match_type in ("group_stage", "round_robin", "doubles_round_robin")
        ]
        # Fallback if a format stored top-level matches with another match_type
        if not knockout_matches and not pool_matches and all_top_matches:
            knockout_matches = all_top_matches

        if not knockout_matches and not pool_matches:
            raise ValueError(
                f"No saved draw exists for category '{category.name}' (ID {category.id}). "
                "Draw must be generated through the application workflow first."
            )

        matches = knockout_matches
        rounds_dict: Dict[int, List[Match]] = {}
        for m in matches:
            rounds_dict.setdefault(m.round, []).append(m)

        for r in rounds_dict:
            rounds_dict[r].sort(key=lambda x: x.match_number)

        total_rounds = max(rounds_dict.keys()) if rounds_dict else 0
        r1_matches = rounds_dict.get(1, [])
        num_r1_matches = len(r1_matches)
        bracket_size = num_r1_matches * 2 if num_r1_matches else len(category.participants or [])

        # Tournament metadata
        venue = None
        if tournament.academy and tournament.academy.name:
            venue = tournament.academy.name
        elif tournament.game_info:
            venue = tournament.game_info

        dates_str = None
        s_date = category.start_date or tournament.start_date
        e_date = category.end_date or tournament.end_date
        if s_date:
            dates_str = s_date.strftime("%d %b %Y")
            if e_date and e_date != s_date:
                dates_str += f" – {e_date.strftime('%d %b %Y')}"

        scoring_summary = None
        if category.format in ("group_stage", "round_robin", "doubles_round_robin"):
            if category.scoring_format == "points":
                scoring_summary = f"Group: {category.points_to_win or 21} Pts"
            else:
                scoring_summary = f"Group: {category.total_games or 7} Games"
            if category.knockout_scoring_format and category.knockout_scoring_format != "same":
                scoring_summary += f" | KO: {category.knockout_scoring_format.capitalize()}"
            if category.semifinal_target:
                scoring_summary += f" | SF: {category.semifinal_target}"
            if category.final_target:
                scoring_summary += f" | F: {category.final_target}"
        elif category.scoring_format == "points":
            scoring_summary = f"First to {category.points_to_win or 11} Points"
            if category.score_cap:
                scoring_summary += f" (Cap: {category.score_cap})"
        elif category.num_sets:
            scoring_summary = f"{category.num_sets} Sets ({category.games_per_set or 6} Games)"

        # In-memory player name lookup cache to eliminate N+1 DB queries across matches
        all_candidate_names: set = set()
        for m in matches:
            for p in (m.participant1, m.participant2):
                if p and p.name and p.name not in ("TBD", "Bye", ""):
                    for sep in (" / ", "/", " & "):
                        if sep in p.name:
                            all_candidate_names.update(
                                part.strip() for part in p.name.split(sep, 1)
                            )
                            break
                    else:
                        all_candidate_names.add(p.name.strip())
                    if getattr(p, "partner_name", None):
                        all_candidate_names.add(p.partner_name.strip())

        player_cache: Dict[str, Any] = {name: None for name in all_candidate_names}
        if all_candidate_names:
            # Batch-fetch matching player records in a single query
            for pid, name in (
                db.session.query(Player.id, Player.name)
                .filter(Player.name.in_(all_candidate_names))
                .all()
            ):
                player_cache[name] = pid

        # Champion determination (strictly from persisted final match)
        champion_name: Optional[str] = None
        champion_seed: Optional[int] = None
        final_match_obj = (
            rounds_dict[total_rounds][0]
            if total_rounds in rounds_dict and rounds_dict[total_rounds]
            else None
        )
        if final_match_obj and final_match_obj.status == "completed" and final_match_obj.winner:
            champion_name = cls.format_participant_name(
                final_match_obj.winner, player_cache=player_cache
            )
            champion_seed = final_match_obj.winner.manual_seed or final_match_obj.winner.seed

        # Convert matches to formatted card structures
        formatted_rounds: Dict[int, List[Dict[str, Any]]] = {}
        for r_num, m_list in rounds_dict.items():
            formatted_rounds[r_num] = [
                cls.format_match_card(m, r_num, total_rounds, player_cache=player_cache)
                for m in m_list
            ]

        pages: List[Dict[str, Any]] = []
        if pool_matches:
            pages.extend(
                cls._build_pool_pages(
                    category, pool_matches, player_cache=player_cache, tournament=tournament
                )
            )

        # Group Stage PDF shows teams per group (3 groups per page) without fixture/KO clutter
        include_knockout_pages = bool(knockout_matches) and category.format != "group_stage"

        if include_knockout_pages and num_r1_matches <= 16:
            # CASE 1: 8, 16, or 32 participants -> Single Comprehensive Bracket Page
            round_matches_list = [formatted_rounds[r] for r in range(1, total_rounds + 1)]
            champ_target = {
                "type": "champion",
                "title": "CHAMPION",
                "name": champion_name,
                "seed": champion_seed,
            }
            grid_cells = cls.build_grid_cells(round_matches_list, champ_target)
            round_headers = [
                cls.get_round_name(r, total_rounds) for r in range(1, total_rounds + 1)
            ]

            pages.append(
                {
                    "page_num": 1,
                    "total_pages": 1,
                    "section_badge": "Official Championship Draw",
                    "section_title": f"{bracket_size}-Player Draw",
                    "section_subtitle": "Complete Bracket Progression",
                    "round_headers": round_headers,
                    "grid_cells": grid_cells,
                    "is_final_page": True,
                }
            )

        elif include_knockout_pages and num_r1_matches <= 32 and total_rounds >= 6:
            # CASE 2: 64 participants with 6 rounds -> 5 Pages (4 Quarters + Finals Stage)
            total_pages = 5
            # Quarters 1 to 4
            for q in range(4):
                q_r1 = cls._pad_round_matches(
                    formatted_rounds.get(1, [])[q * 8 : (q + 1) * 8], 8, 1, total_rounds
                )
                q_r2 = cls._pad_round_matches(
                    formatted_rounds.get(2, [])[q * 4 : (q + 1) * 4], 4, 2, total_rounds
                )
                q_r3 = cls._pad_round_matches(
                    formatted_rounds.get(3, [])[q * 2 : (q + 1) * 2], 2, 3, total_rounds
                )
                q_r4_matches = formatted_rounds.get(4, [])
                q_r4 = (
                    [q_r4_matches[q]]
                    if q < len(q_r4_matches)
                    else [cls._create_bye_match_card(q + 1, 4, total_rounds)]
                )

                advances_to_sf = f"Semifinal {q // 2 + 1} (Page 5)"
                target = {
                    "type": "qualifier",
                    "title": "ADVANCES TO",
                    "name": advances_to_sf,
                    "seed": None,
                }
                q_list = [q_r1, q_r2, q_r3, q_r4]
                grid_cells = cls.build_grid_cells(q_list, target)
                round_headers = [
                    cls.get_round_name(1, total_rounds),
                    cls.get_round_name(2, total_rounds),
                    cls.get_round_name(3, total_rounds),
                    "Quarter-Final",
                ]

                pages.append(
                    {
                        "page_num": q + 1,
                        "total_pages": total_pages,
                        "section_badge": f"Quarter {q + 1} of 4",
                        "section_title": f"Seeds {q * 16 + 1}–{(q + 1) * 16}",
                        "section_subtitle": f"Winner advances to {advances_to_sf}",
                        "round_headers": round_headers,
                        "grid_cells": grid_cells,
                        "is_final_page": False,
                    }
                )

            # Page 5: Championship Stage (Quarterfinals to Final)
            qf_matches = cls._pad_round_matches(formatted_rounds.get(4, []), 4, 4, total_rounds)
            sf_matches = cls._pad_round_matches(formatted_rounds.get(5, []), 2, 5, total_rounds)
            f_matches = cls._pad_round_matches(formatted_rounds.get(6, []), 1, 6, total_rounds)

            champ_target = {
                "type": "champion",
                "title": "CHAMPION",
                "name": champion_name,
                "seed": champion_seed,
            }
            champ_list = [qf_matches, sf_matches, f_matches]
            champ_grid = cls.build_grid_cells(champ_list, champ_target)
            round_headers = ["Quarter-Finals", "Semi-Finals", "Final"]

            pages.append(
                {
                    "page_num": 5,
                    "total_pages": total_pages,
                    "section_badge": "Championship Finals Stage",
                    "section_title": "Quarterfinals • Semifinals • Championship Final",
                    "section_subtitle": "Official Tournament Climax & Podium",
                    "round_headers": round_headers,
                    "grid_cells": champ_grid,
                    "is_final_page": True,
                }
            )

        elif include_knockout_pages and num_r1_matches <= 32 and total_rounds == 5:
            # CASE 3: 58-64 participants with 5 rounds -> 3 Pages (Top Half, Bottom Half, Finals Stage)
            total_pages = 3
            # Top Half: R1 1..16, R2 1..8, R3 1..4, R4 1..2
            top_r1 = cls._pad_round_matches(formatted_rounds.get(1, [])[:16], 16, 1, total_rounds)
            top_r2 = cls._pad_round_matches(formatted_rounds.get(2, [])[:8], 8, 2, total_rounds)
            top_r3 = cls._pad_round_matches(formatted_rounds.get(3, [])[:4], 4, 3, total_rounds)
            top_r4 = cls._pad_round_matches(formatted_rounds.get(4, [])[:2], 2, 4, total_rounds)

            advances_to_f = "Championship Final (Page 3)"
            target1 = {
                "type": "qualifier",
                "title": "ADVANCES TO",
                "name": advances_to_f,
                "seed": None,
            }
            grid1 = cls.build_grid_cells([top_r1, top_r2, top_r3, top_r4], target1)
            round_headers_halves = [
                cls.get_round_name(1, total_rounds),
                cls.get_round_name(2, total_rounds),
                cls.get_round_name(3, total_rounds),
                cls.get_round_name(4, total_rounds),
            ]

            pages.append(
                {
                    "page_num": 1,
                    "total_pages": total_pages,
                    "section_badge": "Top Half Bracket",
                    "section_title": "Seeds 1–32",
                    "section_subtitle": f"Winner advances to {advances_to_f}",
                    "round_headers": round_headers_halves,
                    "grid_cells": grid1,
                    "is_final_page": False,
                }
            )

            # Bottom Half: R1 17..32, R2 9..16, R3 5..8, R4 3..4
            bot_r1 = cls._pad_round_matches(formatted_rounds.get(1, [])[16:], 16, 1, total_rounds)
            bot_r2 = cls._pad_round_matches(formatted_rounds.get(2, [])[8:], 8, 2, total_rounds)
            bot_r3 = cls._pad_round_matches(formatted_rounds.get(3, [])[4:], 4, 3, total_rounds)
            bot_r4 = cls._pad_round_matches(formatted_rounds.get(4, [])[2:], 2, 4, total_rounds)

            target2 = {
                "type": "qualifier",
                "title": "ADVANCES TO",
                "name": advances_to_f,
                "seed": None,
            }
            grid2 = cls.build_grid_cells([bot_r1, bot_r2, bot_r3, bot_r4], target2)

            pages.append(
                {
                    "page_num": 2,
                    "total_pages": total_pages,
                    "section_badge": "Bottom Half Bracket",
                    "section_title": "Seeds 33–64",
                    "section_subtitle": f"Winner advances to {advances_to_f}",
                    "round_headers": round_headers_halves,
                    "grid_cells": grid2,
                    "is_final_page": False,
                }
            )

            # Page 3: Championship Final
            sf_matches = cls._pad_round_matches(formatted_rounds.get(4, []), 2, 4, total_rounds)
            f_matches = formatted_rounds.get(5, [])
            champ_target = {
                "type": "champion",
                "title": "CHAMPION",
                "name": champion_name,
                "seed": champion_seed,
            }
            champ_grid = cls.build_grid_cells([sf_matches, f_matches], champ_target)
            round_headers_final = ["Semi-Finals", "Final"]

            pages.append(
                {
                    "page_num": 3,
                    "total_pages": total_pages,
                    "section_badge": "Championship Finals Stage",
                    "section_title": "Semifinals • Championship Final",
                    "section_subtitle": "Official Tournament Climax & Podium",
                    "round_headers": round_headers_final,
                    "grid_cells": champ_grid,
                    "is_final_page": True,
                }
            )

        elif include_knockout_pages and num_r1_matches == 64:
            # CASE 4: 128 participants -> 9 Pages (8 Sections + Finals Stage)
            total_pages = 9
            for s in range(8):
                s_r1 = formatted_rounds[1][s * 8 : (s + 1) * 8]
                s_r2 = formatted_rounds[2][s * 4 : (s + 1) * 4]
                s_r3 = formatted_rounds[3][s * 2 : (s + 1) * 2]
                s_r4 = [formatted_rounds[4][s]]

                advances_to_qf = f"Quarterfinal {s // 2 + 1} (Page 9)"
                target = {
                    "type": "qualifier",
                    "title": "ADVANCES TO",
                    "name": advances_to_qf,
                    "seed": None,
                }
                s_list = [s_r1, s_r2, s_r3, s_r4]
                grid_cells = cls.build_grid_cells(s_list, target)
                round_headers = [
                    cls.get_round_name(1, total_rounds),
                    cls.get_round_name(2, total_rounds),
                    cls.get_round_name(3, total_rounds),
                    cls.get_round_name(4, total_rounds),
                ]

                pages.append(
                    {
                        "page_num": s + 1,
                        "total_pages": total_pages,
                        "section_badge": f"Section {s + 1} of 8",
                        "section_title": f"Seeds {s * 16 + 1}–{(s + 1) * 16}",
                        "section_subtitle": f"Winner advances to {advances_to_qf}",
                        "round_headers": round_headers,
                        "grid_cells": grid_cells,
                        "is_final_page": False,
                    }
                )

            # Page 9: Championship Stage
            qf_matches = formatted_rounds[5]
            sf_matches = formatted_rounds[6]
            f_matches = formatted_rounds[7]

            champ_target = {
                "type": "champion",
                "title": "CHAMPION",
                "name": champion_name,
                "seed": champion_seed,
            }
            champ_list = [qf_matches, sf_matches, f_matches]
            champ_grid = cls.build_grid_cells(champ_list, champ_target)
            round_headers = ["Quarter-Finals", "Semi-Finals", "Final"]

            pages.append(
                {
                    "page_num": 9,
                    "total_pages": total_pages,
                    "section_badge": "Championship Finals Stage",
                    "section_title": "Quarterfinals • Semifinals • Championship Final",
                    "section_subtitle": "Official Tournament Climax & Podium",
                    "round_headers": round_headers,
                    "grid_cells": champ_grid,
                    "is_final_page": True,
                }
            )

        else:
            if include_knockout_pages:
                # Fallback for arbitrary size: render all rounds on single scalable page
                round_matches_list = [formatted_rounds[r] for r in range(1, total_rounds + 1)]
                champ_target = {
                    "type": "champion",
                    "title": "CHAMPION",
                    "name": champion_name,
                    "seed": champion_seed,
                }
                grid_cells = cls.build_grid_cells(round_matches_list, champ_target)
                round_headers = [
                    cls.get_round_name(r, total_rounds) for r in range(1, total_rounds + 1)
                ]

                pages.append(
                    {
                        "page_num": 1,
                        "total_pages": 1,
                        "section_badge": "Official Championship Draw",
                        "section_title": f"{bracket_size}-Player Draw",
                        "section_subtitle": "Complete Bracket Progression",
                        "round_headers": round_headers,
                        "grid_cells": grid_cells,
                        "is_final_page": True,
                    }
                )

        total_out_pages = len(pages)
        for p_idx, page_dict in enumerate(pages, start=1):
            page_dict.setdefault("layout", "bracket")
            page_dict["page_num"] = p_idx
            page_dict["total_pages"] = total_out_pages
            page_dict["is_final_page"] = p_idx == total_out_pages

        return {
            "tournament_name": tournament.name,
            "category_name": category.name,
            "format_name": "Single Elimination"
            if category.format in ("single_elimination", "doubles_elimination")
            else category.format.replace("_", " ").title(),
            "gender": category.gender,
            "age_category": category.age_category,
            "total_participants": len(category.participants)
            if category.participants
            else bracket_size,
            "bracket_size": bracket_size,
            "dates": dates_str,
            "venue": venue,
            "status": category.status,
            "scoring_summary": scoring_summary,
            "champion_name": champion_name,
            "champion_seed": champion_seed,
            "pages": pages,
        }
