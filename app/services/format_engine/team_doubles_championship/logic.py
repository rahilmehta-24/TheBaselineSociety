import json
import math
from datetime import datetime, timezone

from app.domain.models import (
    AuditLog,
    Group,
    Match,
    Participant,
    Player,
    PlayerCategoryTier,
    TeamMember,
    db,
)
from app.services.format_engine.base import TournamentFormat
from app.services.format_engine.group_stage.logic import GroupStageFormat

DEFAULT_STAGE_SCORING = {
    "group": {"mode": "points", "target": 21, "margin": 2, "cap": 25},
    "semifinal": {"mode": "points", "target": 21, "margin": 2, "cap": 25},
    "final": {"mode": "points", "target": 21, "margin": 2, "cap": 25},
}


class TeamDoublesChampionshipFormat(TournamentFormat):
    name = "Team Doubles Championship (3-Player Squad)"
    description = (
        "3-player squad championship with Admin-only Buckets (A/B/C), automatic Dummy slot for "
        "2-player teams, Chit/OUT lineup selection, Points-based 21/+2/Cap 25 scoring, and match suspension/resume."
    )
    icon = "🤝"
    min_participants = 4

    @staticmethod
    def get_stage_scoring(category) -> dict:
        raw = getattr(category, "stage_scoring_config", None)
        base = {k: dict(v) for k, v in DEFAULT_STAGE_SCORING.items()}
        if raw:
            try:
                parsed = json.loads(raw) if isinstance(raw, str) else raw
                if isinstance(parsed, dict):
                    for k in ("group", "semifinal", "final"):
                        if isinstance(parsed.get(k), dict):
                            base[k].update(parsed[k])
            except Exception:
                pass
        return base

    @staticmethod
    def update_stage_scoring(
        category, stage_key: str, mode: str, target: int, margin: int, cap: int
    ) -> dict:
        if stage_key not in ("group", "semifinal", "final"):
            raise ValueError(f"Unsupported stage '{stage_key}'.")

        stage_match_types = {
            "group": ["group_stage", "round_robin"],
            "semifinal": ["knockout"],
            "final": ["knockout"],
        }
        started = Match.query.filter(
            Match.category_id == category.id,
            Match.match_type.in_(stage_match_types[stage_key]),
            Match.status.in_(["in_progress", "completed", "suspended"]),
        ).first()
        if started:
            raise ValueError(
                f"Cannot change {stage_key} scoring after a match in that stage has started."
            )

        cfg = TeamDoublesChampionshipFormat.get_stage_scoring(category)
        cfg[stage_key] = {
            "mode": mode if mode in ("points", "games") else "points",
            "target": int(target),
            "margin": int(margin),
            "cap": int(cap),
        }
        category.stage_scoring_config = json.dumps(cfg)
        db.session.commit()
        return cfg

    @staticmethod
    def serialize_buckets_for_role(category_id: int, is_admin: bool) -> list[dict]:
        """Bucket labels (A, B, C) are visible ONLY to Admin; excluded for all other roles."""
        rows = (
            PlayerCategoryTier.query.filter_by(category_id=category_id)
            .order_by(PlayerCategoryTier.tier, PlayerCategoryTier.id)
            .all()
        )
        result = []
        for r in rows:
            if r.player and getattr(r.player, "is_dummy", False):
                continue
            item = {
                "id": r.id,
                "player_id": r.player_id,
                "player_name": r.player.name if r.player else "Player",
            }
            if is_admin:
                item["bucket"] = r.tier
            result.append(item)
        return result

    @staticmethod
    def create_dummy_player(team_name: str) -> Player:
        dummy = Player(
            name=f"{team_name} – Dummy",
            gender="Open",
            age_category="Open",
            is_dummy=True,
        )
        db.session.add(dummy)
        db.session.flush()
        return dummy

    @staticmethod
    def ensure_three_slot_roster(team: Participant) -> None:
        """Ensure every team roster has 3 slots; if only 2 real players, Slot 3 is Dummy."""
        members = sorted(team.team_members or [], key=lambda m: (m.roster_order or 99, m.id))
        real_members = [m for m in members if m.player and not getattr(m.player, "is_dummy", False)]
        dummy_members = [m for m in members if m.player and getattr(m.player, "is_dummy", False)]

        if len(real_members) >= 3:
            for dm in dummy_members:
                db.session.delete(dm)
            team.dummy_active = False
        elif len(real_members) == 2 and not dummy_members:
            dummy = TeamDoublesChampionshipFormat.create_dummy_player(team.name)
            db.session.add(
                TeamMember(
                    participant_id=team.id,
                    player_id=dummy.id,
                    role="dummy",
                    tier=None,
                    roster_order=3,
                )
            )
            team.dummy_active = True
        else:
            team.dummy_active = len(dummy_members) > 0
        db.session.flush()

    @staticmethod
    def has_team_first_match_started(team_id: int, category_id: int) -> bool:
        return bool(
            Match.query.filter(
                Match.category_id == category_id,
                db.or_(Match.participant1_id == team_id, Match.participant2_id == team_id),
                Match.status.in_(["in_progress", "completed", "suspended"]),
            ).first()
        )

    @staticmethod
    def replace_dummy_with_real_player(
        team: Participant,
        category_id: int,
        new_player: Player,
        actor_user_id: int,
        reason: str,
        admin_override: bool = False,
    ) -> None:
        started = TeamDoublesChampionshipFormat.has_team_first_match_started(team.id, category_id)
        if started and (not admin_override or not (reason or "").strip()):
            raise ValueError(
                "Dummy replacement is locked after the team's first match begins; Admin override with a logged reason is required."
            )

        dummy_tm = next(
            (
                m
                for m in (team.team_members or [])
                if m.player and getattr(m.player, "is_dummy", False)
            ),
            None,
        )
        if not dummy_tm:
            raise ValueError("No Dummy player found on this team's roster.")

        old_dummy_name = dummy_tm.player.name
        dummy_tm.player_id = new_player.id
        dummy_tm.role = "member"
        team.dummy_active = False
        db.session.add(
            AuditLog(
                user_id=actor_user_id,
                action_type="TEAM_DOUBLES_DUMMY_REPLACED",
                target_id=team.id,
                target_name=team.name,
                reason=(reason or "Pre-match Dummy replacement").strip(),
                details=json.dumps(
                    {
                        "category_id": category_id,
                        "team_id": team.id,
                        "old_dummy": old_dummy_name,
                        "new_player_id": new_player.id,
                        "new_player_name": new_player.name,
                        "admin_override": bool(admin_override and started),
                        "timestamp": datetime.now(timezone.utc).isoformat(),
                    }
                ),
            )
        )
        db.session.commit()

    @staticmethod
    def form_squads_from_buckets(category, tournament, num_groups: int = 2) -> list[Participant]:
        """Form 3-player squads from Admin Buckets (A, B, C), adding Dummy slots after bucket draw if short."""
        tiers = (
            PlayerCategoryTier.query.filter_by(category_id=category.id)
            .order_by(PlayerCategoryTier.id)
            .all()
        )
        real_tiers = [t for t in tiers if t.player and not getattr(t.player, "is_dummy", False)]
        if len(real_tiers) < 4:
            raise ValueError(
                "At least 4 real players are required to form Team Doubles Championship squads."
            )

        b_a = [t for t in real_tiers if t.tier == "A"]
        b_b = [t for t in real_tiers if t.tier == "B"]
        b_c = [t for t in real_tiers if t.tier == "C"]
        num_teams = max(len(b_a), len(b_b), math.ceil(len(real_tiers) / 3), 2)

        # Clear existing groups/teams if forming fresh
        Match.query.filter_by(category_id=category.id).delete()
        Participant.query.filter_by(category_id=category.id).delete()
        Group.query.filter_by(category_id=category.id).delete()
        db.session.flush()

        groups = []
        for g_idx in range(max(1, num_groups)):
            g = Group(category_id=category.id, name=f"Group {chr(65 + g_idx)}")
            db.session.add(g)
            groups.append(g)
        db.session.flush()

        created_teams = []
        for idx in range(num_teams):
            grp = groups[idx % len(groups)]
            team = Participant(
                tournament_id=tournament.id,
                category_id=category.id,
                group_id=grp.id,
                name=f"Team {idx + 1}",
            )
            db.session.add(team)
            db.session.flush()

            assigned_slots = []
            for order_idx, pool in enumerate((b_a, b_b, b_c), 1):
                if idx < len(pool):
                    tr = pool[idx]
                    db.session.add(
                        TeamMember(
                            participant_id=team.id,
                            player_id=tr.player_id,
                            role="captain" if order_idx == 1 else "member",
                            tier=tr.tier,
                            roster_order=order_idx,
                        )
                    )
                    assigned_slots.append(tr.player_id)

            db.session.flush()
            db.session.refresh(team)
            TeamDoublesChampionshipFormat.ensure_three_slot_roster(team)
            created_teams.append(team)

        db.session.commit()
        return created_teams

    @staticmethod
    def resolve_lineup_for_team(
        team: Participant, selected_out_player_id: int | None = None
    ) -> dict:
        members = sorted(team.team_members or [], key=lambda m: (m.roster_order or 99, m.id))
        dummy_m = next(
            (m for m in members if m.player and getattr(m.player, "is_dummy", False)), None
        )
        absent_m = next(
            (m for m in members if m.player and not m.player.is_dummy and m.is_absent), None
        )
        fit_real = [
            m
            for m in members
            if m.player and not m.player.is_dummy and not m.is_absent and not m.is_unfit
        ]

        if len(fit_real) < 2:
            return {
                "walkover": True,
                "playing": [m.player_id for m in fit_real],
                "out_id": dummy_m.player_id
                if dummy_m
                else (absent_m.player_id if absent_m else None),
                "no_draw_reason": "DUMMY" if dummy_m else "ABSENT",
            }
        if dummy_m:
            return {
                "walkover": False,
                "playing": [fit_real[0].player_id, fit_real[1].player_id],
                "out_id": dummy_m.player_id,
                "no_draw_reason": "DUMMY",
            }
        if absent_m:
            return {
                "walkover": False,
                "playing": [fit_real[0].player_id, fit_real[1].player_id],
                "out_id": absent_m.player_id,
                "no_draw_reason": "ABSENT",
            }

        out_m = next((m for m in fit_real if m.player_id == selected_out_player_id), fit_real[-1])
        playing = [m.player_id for m in fit_real if m.player_id != out_m.player_id][:2]
        return {
            "walkover": False,
            "playing": playing,
            "out_id": out_m.player_id,
            "no_draw_reason": None,
        }

    @staticmethod
    def start_match_with_lineup(
        match: Match, selected_out_p1_id: int | None = None, selected_out_p2_id: int | None = None
    ) -> dict:
        t1 = db.session.get(Participant, match.participant1_id)
        t2 = db.session.get(Participant, match.participant2_id)
        r1 = TeamDoublesChampionshipFormat.resolve_lineup_for_team(t1, selected_out_p1_id)
        r2 = TeamDoublesChampionshipFormat.resolve_lineup_for_team(t2, selected_out_p2_id)

        if r1["walkover"] or r2["walkover"]:
            match.status = "completed"
            match.winner_id = t2.id if r1["walkover"] else t1.id
            match.score1 = "0" if r1["walkover"] else "21"
            match.score2 = "21" if r1["walkover"] else "0"
            match.no_draw_reason = r1["no_draw_reason"] if r1["walkover"] else r2["no_draw_reason"]
            match.completed_at = datetime.now(timezone.utc)
            db.session.commit()
            if match.group_id:
                GroupStageFormat.calculate_group_standings(match.group_id)
            return {"walkover": True, "winner_id": match.winner_id}

        match.p1_player1_id, match.p1_player2_id = r1["playing"][0], r1["playing"][1]
        match.p1_out_player_id = r1["out_id"]
        match.p2_player1_id, match.p2_player2_id = r2["playing"][0], r2["playing"][1]
        match.p2_out_player_id = r2["out_id"]
        match.no_draw_reason = r1["no_draw_reason"] or r2["no_draw_reason"]
        match.status = "in_progress"
        if match.score1 is None:
            match.score1 = "0"
        if match.score2 is None:
            match.score2 = "0"
        db.session.commit()
        return {"walkover": False, "no_draw_reason": match.no_draw_reason}

    @staticmethod
    def suspend_match(match: Match) -> None:
        if match.status != "in_progress":
            raise ValueError("Only an in-progress match can be suspended.")
        match.status = "suspended"
        db.session.commit()

    @staticmethod
    def resume_match(match: Match) -> None:
        if match.status != "suspended":
            raise ValueError("Only a suspended match can be resumed.")
        match.status = "in_progress"
        db.session.commit()

    @classmethod
    def generate(cls, category, participants):
        return GroupStageFormat.generate(category, participants)

    @classmethod
    def calculate_final_rankings(cls, category):
        return GroupStageFormat.calculate_final_rankings(category)

    @classmethod
    def advance_match(cls, match, category, winner_id=None):
        """Update parent tie points/status and advance knockout rounds when decided."""
        if match.parent_match_id:
            parent = db.session.get(Match, match.parent_match_id)
            if not parent:
                return
            rubbers = list(parent.sub_matches or [])
            p1_wins = sum(
                1
                for r in rubbers
                if r.status == "completed" and r.winner_id == parent.participant1_id
            )
            p2_wins = sum(
                1
                for r in rubbers
                if r.status == "completed" and r.winner_id == parent.participant2_id
            )

            def _int_score(val):
                try:
                    return int(str(val).strip()) if val is not None else 0
                except (ValueError, TypeError):
                    return 0

            p1_pts = sum(_int_score(r.score1) for r in rubbers)
            p2_pts = sum(_int_score(r.score2) for r in rubbers)
            parent.score1 = str(p1_pts)
            parent.score2 = str(p2_pts)

            majority = (len(rubbers) // 2) + 1 if rubbers else 1
            all_done = bool(rubbers) and all(r.status == "completed" for r in rubbers)
            if p1_wins >= majority or p2_wins >= majority or (all_done and (p1_wins != p2_wins or p1_pts != p2_pts)):
                parent.status = "completed"
                if p1_wins != p2_wins:
                    parent.winner_id = (
                        parent.participant1_id if p1_wins > p2_wins else parent.participant2_id
                    )
                else:
                    parent.winner_id = (
                        parent.participant1_id if p1_pts > p2_pts else parent.participant2_id
                    )
                parent.completed_at = datetime.now(timezone.utc)
                if parent.match_type == "knockout":
                    from app.services.format_engine.single_elimination.logic import (
                        SingleEliminationFormat,
                    )

                    SingleEliminationFormat.advance_match(parent, category, parent.winner_id)
                    GroupStageFormat._propagate_knockout_team_rubbers(parent, category)
            elif parent.status != "completed":
                parent.status = "in_progress"
                parent.winner_id = None
                parent.completed_at = None
        elif match.match_type == "knockout":
            from app.services.format_engine.single_elimination.logic import (
                SingleEliminationFormat,
            )

            SingleEliminationFormat.advance_match(match, category, winner_id or match.winner_id)

    @classmethod
    def sync_tie_points_totals(cls, category) -> None:
        """Backfill parent tie score1/score2 from rubber points totals if out of sync."""
        parents = Match.query.filter(
            Match.category_id == category.id,
            Match.parent_match_id.is_(None),
            Match.status.in_(["in_progress", "completed"]),
        ).all()
        changed = False

        def _int_score(val):
            try:
                return int(str(val).strip()) if val is not None else 0
            except (ValueError, TypeError):
                return 0

        for parent in parents:
            rubbers = list(parent.sub_matches or [])
            if not rubbers:
                continue
            has_any_score = any(
                r.score1 is not None or r.score2 is not None for r in rubbers
            )
            if not has_any_score:
                continue
            p1_pts = sum(_int_score(r.score1) for r in rubbers)
            p2_pts = sum(_int_score(r.score2) for r in rubbers)
            if str(parent.score1 or "") != str(p1_pts) or str(parent.score2 or "") != str(p2_pts):
                parent.score1 = str(p1_pts)
                parent.score2 = str(p2_pts)
                changed = True

        if changed:
            from app.services.leaderboard import recalculate_all_group_stats

            db.session.flush()
            recalculate_all_group_stats(category.id)
            db.session.commit()
