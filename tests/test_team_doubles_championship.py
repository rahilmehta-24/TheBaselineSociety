"""Acceptance Test Suite for Team Doubles Championship (3-Player Squad: Update Pack 3)."""

import json
import os
import tempfile
import unittest
from datetime import date

from app import create_app
from app.domain.models import (
    AuditLog,
    Category,
    Group,
    Match,
    Participant,
    Player,
    PlayerCategoryTier,
    Tournament,
    User,
    db,
)
from app.services.format_engine import TOURNAMENT_FORMATS
from app.services.format_engine.team_doubles_championship.logic import (
    TeamDoublesChampionshipFormat,
)


class TeamDoublesChampionshipTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.db_fd, cls.db_path = tempfile.mkstemp(suffix=".db")
        os.close(cls.db_fd)

        class TestConfig:
            TESTING = True
            SECRET_KEY = "test-secret-key"
            JWT_SECRET_KEY = "jwt-test-secret"
            SQLALCHEMY_DATABASE_URI = f"sqlite:///{cls.db_path}"
            SQLALCHEMY_TRACK_MODIFICATIONS = False
            WTF_CSRF_ENABLED = False
            UPLOAD_FOLDER = tempfile.mkdtemp()

        cls.app = create_app(TestConfig)
        cls.app_context = cls.app.app_context()
        cls.app_context.push()
        db.create_all()

        cls.admin = User(username="tdc_admin", email="tdc_admin@test.com", role="admin")
        cls.admin.set_password("pass123")
        cls.player_user = User(username="tdc_player", email="tdc_player@test.com", role="user")
        cls.player_user.set_password("pass123")
        db.session.add_all([cls.admin, cls.player_user])
        db.session.commit()

    @classmethod
    def tearDownClass(cls):
        db.session.remove()
        db.drop_all()
        cls.app_context.pop()
        if os.path.exists(cls.db_path):
            os.remove(cls.db_path)

    def _setup_category(self, slug: str, num_a=2, num_b=2, num_c=1):
        t = Tournament(
            name=f"TDC {slug}",
            url_slug=slug,
            user_id=self.admin.id,
            start_date=date(2026, 9, 10),
            end_date=date(2026, 9, 12),
            num_courts=2,
            is_published=True,
        )
        db.session.add(t)
        db.session.flush()
        cat = Category(
            tournament_id=t.id,
            name="Team Doubles Championship",
            format="team_doubles_championship",
            scoring_format="points",
            points_to_win=21,
            win_by_margin=2,
            score_cap=25,
            max_players_per_team=3,
        )
        db.session.add(cat)
        db.session.flush()

        for bucket, cnt in (("A", num_a), ("B", num_b), ("C", num_c)):
            for i in range(1, cnt + 1):
                pl = Player(name=f"{slug}-{bucket}{i}", gender="Male", age_category="Open")
                db.session.add(pl)
                db.session.flush()
                db.session.add(PlayerCategoryTier(category_id=cat.id, player_id=pl.id, tier=bucket))
        db.session.commit()
        return t, cat

    def test_01_registered_in_tournament_formats_and_scoring_defaults(self):
        self.assertIn("team_doubles_championship", TOURNAMENT_FORMATS)
        _, cat = self._setup_category("tdc-t01")
        cfg = TeamDoublesChampionshipFormat.get_stage_scoring(cat)
        for st in ("group", "semifinal", "final"):
            self.assertEqual(cfg[st]["mode"], "points")
            self.assertEqual(cfg[st]["target"], 21)
            self.assertEqual(cfg[st]["margin"], 2)
            self.assertEqual(cfg[st]["cap"], 25)

    def test_02_bucket_labels_admin_only(self):
        t, cat = self._setup_category("tdc-t02")
        admin_buckets = TeamDoublesChampionshipFormat.serialize_buckets_for_role(
            cat.id, is_admin=True
        )
        public_buckets = TeamDoublesChampionshipFormat.serialize_buckets_for_role(
            cat.id, is_admin=False
        )
        self.assertTrue(all("bucket" in b for b in admin_buckets))
        self.assertTrue(all("bucket" not in b for b in public_buckets))

        with self.app.test_client() as client:
            pub_resp = client.get(f"/tournaments/{t.url_slug}/categories/{cat.id}")
            self.assertEqual(pub_resp.status_code, 200)
            self.assertNotIn("Admin-Only Buckets", pub_resp.get_data(as_text=True))

    def test_03_dummy_slot_created_for_2_real_players_and_always_out(self):
        t, cat = self._setup_category("tdc-t03", num_a=2, num_b=2, num_c=1)
        teams = TeamDoublesChampionshipFormat.form_squads_from_buckets(cat, t, num_groups=1)
        self.assertEqual(len(teams), 2)
        t1, t2 = teams[0], teams[1]
        self.assertEqual(t1.real_player_count, 3)
        self.assertFalse(t1.dummy_active)
        self.assertEqual(t2.real_player_count, 2)
        self.assertTrue(t2.dummy_active)
        self.assertEqual(len(t2.team_members), 3)

        grp = Group.query.filter_by(category_id=cat.id).first()
        m = Match(
            tournament_id=t.id,
            category_id=cat.id,
            group_id=grp.id,
            participant1_id=t1.id,
            participant2_id=t2.id,
            round=1,
            match_number=1,
            match_type="group_stage",
        )
        db.session.add(m)
        db.session.commit()

        res = TeamDoublesChampionshipFormat.start_match_with_lineup(m)
        self.assertFalse(res["walkover"])
        self.assertEqual(m.no_draw_reason, "DUMMY")
        out2 = db.session.get(Player, m.p2_out_player_id)
        self.assertTrue(out2.is_dummy)

    def test_04_dummy_replacement_window_and_admin_override(self):
        t, cat = self._setup_category("tdc-t04", num_a=2, num_b=2, num_c=0)
        teams = TeamDoublesChampionshipFormat.form_squads_from_buckets(cat, t, num_groups=1)
        t1, t2 = teams[0], teams[1]

        rep1 = Player(name="Replacement One", gender="Male", age_category="Open")
        rep2 = Player(name="Replacement Two", gender="Male", age_category="Open")
        db.session.add_all([rep1, rep2])
        db.session.commit()

        # Pre-match replacement allowed & logged
        TeamDoublesChampionshipFormat.replace_dummy_with_real_player(
            t1, cat.id, rep1, self.admin.id, "Pre-match addition"
        )
        self.assertFalse(t1.dummy_active)
        self.assertEqual(t1.real_player_count, 3)

        # Start t2's first match -> post-match replacement blocked without override
        m = Match(
            tournament_id=t.id,
            category_id=cat.id,
            participant1_id=t1.id,
            participant2_id=t2.id,
            round=1,
            match_number=1,
            match_type="group_stage",
            status="in_progress",
        )
        db.session.add(m)
        db.session.commit()

        with self.assertRaises(ValueError):
            TeamDoublesChampionshipFormat.replace_dummy_with_real_player(
                t2, cat.id, rep2, self.admin.id, "", admin_override=False
            )

        TeamDoublesChampionshipFormat.replace_dummy_with_real_player(
            t2, cat.id, rep2, self.admin.id, "Approved late replacement", admin_override=True
        )
        self.assertEqual(t2.real_player_count, 3)
        audit = AuditLog.query.filter_by(
            action_type="TEAM_DOUBLES_DUMMY_REPLACED", target_id=t2.id
        ).first()
        self.assertIsNotNone(audit)
        self.assertTrue(json.loads(audit.details)["admin_override"])

    def test_05_dummy_plus_unfit_triggers_walkover_d3(self):
        t, cat = self._setup_category("tdc-t05", num_a=2, num_b=2, num_c=1)
        teams = TeamDoublesChampionshipFormat.form_squads_from_buckets(cat, t, num_groups=1)
        t1, t2 = teams[0], teams[1]
        # t2 has 2 real + 1 dummy; mark 1 real unfit -> <2 fit real -> walkover to t1
        real_tm = next(m for m in t2.team_members if not m.player.is_dummy)
        real_tm.is_unfit = True
        grp = Group.query.filter_by(category_id=cat.id).first()
        m = Match(
            tournament_id=t.id,
            category_id=cat.id,
            group_id=grp.id,
            participant1_id=t1.id,
            participant2_id=t2.id,
            round=1,
            match_number=1,
            match_type="group_stage",
        )
        db.session.add(m)
        db.session.commit()
        res = TeamDoublesChampionshipFormat.start_match_with_lineup(m)
        self.assertTrue(res["walkover"])
        self.assertEqual(res["winner_id"], t1.id)
        self.assertEqual(m.status, "completed")

    def test_06_absent_real_player_treated_as_temp_dummy_d5(self):
        t, cat = self._setup_category("tdc-t06", num_a=2, num_b=2, num_c=2)
        teams = TeamDoublesChampionshipFormat.form_squads_from_buckets(cat, t, num_groups=1)
        t1, t2 = teams[0], teams[1]
        abs_tm = t1.team_members[0]
        abs_tm.is_absent = True
        m = Match(
            tournament_id=t.id,
            category_id=cat.id,
            participant1_id=t1.id,
            participant2_id=t2.id,
            round=1,
            match_number=1,
            match_type="group_stage",
        )
        db.session.add(m)
        db.session.commit()
        res = TeamDoublesChampionshipFormat.start_match_with_lineup(m)
        self.assertFalse(res["walkover"])
        self.assertEqual(m.no_draw_reason, "ABSENT")
        self.assertEqual(m.p1_out_player_id, abs_tm.player_id)

    def test_07_suspended_match_preserves_lineup_and_score_and_resumes(self):
        t, cat = self._setup_category("tdc-t07", num_a=2, num_b=2, num_c=2)
        teams = TeamDoublesChampionshipFormat.form_squads_from_buckets(cat, t, num_groups=1)
        t1, t2 = teams[0], teams[1]
        m = Match(
            tournament_id=t.id,
            category_id=cat.id,
            participant1_id=t1.id,
            participant2_id=t2.id,
            round=1,
            match_number=1,
            match_type="group_stage",
        )
        db.session.add(m)
        db.session.commit()
        TeamDoublesChampionshipFormat.start_match_with_lineup(m)
        m.score1 = "14"
        m.score2 = "12"
        db.session.commit()

        saved_p1 = (m.p1_player1_id, m.p1_player2_id, m.p1_out_player_id)
        TeamDoublesChampionshipFormat.suspend_match(m)
        self.assertEqual(m.status, "suspended")
        self.assertEqual((m.score1, m.score2), ("14", "12"))

        TeamDoublesChampionshipFormat.resume_match(m)
        self.assertEqual(m.status, "in_progress")
        self.assertEqual((m.score1, m.score2), ("14", "12"))
        self.assertEqual((m.p1_player1_id, m.p1_player2_id, m.p1_out_player_id), saved_p1)

    def test_08_draft_board_renders_three_stage_workflow_for_tdc(self):
        t, cat = self._setup_category("tdc-t08", num_a=2, num_b=2, num_c=1)
        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess["user_id"] = self.admin.id

        resp = client.get(f"/tournaments/{t.url_slug}/categories/{cat.id}/draft")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn("1. Tournament Setup", html)
        self.assertIn("2. Team Formation", html)
        self.assertIn("3. Schedule &amp; Launch", html)
        self.assertIn("Admin-Only Buckets (A, B, C)", html)
        self.assertIn("Auto-Form 3-Player Squads", html)
        self.assertIn("1 Dummy slot(s) auto-added", html)

    def test_09_tdc_actions_redirect_to_draft_board_when_requested(self):
        t, cat = self._setup_category("tdc-t09", num_a=2, num_b=2, num_c=1)
        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess["user_id"] = self.admin.id

        resp = client.post(
            f"/t/{t.url_slug}/categories/{cat.id}/team-doubles/action",
            data={
                "action": "form_squads",
                "num_groups": 1,
                "return_to": "draft",
                "next_stage": "teams",
            },
            follow_redirects=False,
        )
        self.assertEqual(resp.status_code, 302)
        self.assertIn(f"/tournaments/{t.url_slug}/categories/{cat.id}/draft#teams", resp.location)
        self.assertEqual(Participant.query.filter_by(category_id=cat.id).count(), 2)

    def test_10_tdc_lineup_ui_and_win_by_2_cap_scoring(self):
        from app.domain.models import Group
        from app.services.tennis_logic import validate_points_score

        # 1. Validate win-by-2 and cap-25 points scoring
        self.assertEqual(
            validate_points_score(1, 1, 2, "21", "19", points_to_win=21, win_by_margin=2, score_cap=25),
            ("21", "19", 1),
        )
        self.assertEqual(
            validate_points_score(1, 1, 2, "22", "20", points_to_win=21, win_by_margin=2, score_cap=25),
            ("22", "20", 1),
        )
        self.assertEqual(
            validate_points_score(2, 1, 2, "24", "25", points_to_win=21, win_by_margin=2, score_cap=25),
            ("24", "25", 2),
        )
        with self.assertRaises(ValueError):
            validate_points_score(1, 1, 2, "21", "20", points_to_win=21, win_by_margin=2, score_cap=25)

        # 2. Category view renders Allot Lineup & tdcLineupModal for admin
        t, cat = self._setup_category("tdc-t10", num_a=2, num_b=2, num_c=2)
        teams = TeamDoublesChampionshipFormat.form_squads_from_buckets(cat, t, num_groups=1)
        grp = Group.query.filter_by(category_id=cat.id).first()
        cat.status = "in_progress"
        m = Match(
            tournament_id=t.id,
            category_id=cat.id,
            group_id=grp.id,
            participant1_id=teams[0].id,
            participant2_id=teams[1].id,
            round=1,
            match_number=1,
            match_type="group_stage",
            status="pending",
        )
        db.session.add(m)
        db.session.commit()

        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess["user_id"] = self.admin.id
            sess["_fresh"] = True

        resp = client.get(f"/tournaments/{t.url_slug}/categories/{cat.id}")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn('id="tdcLineupModal"', html)
        self.assertIn("Allot Lineup", html)
        self.assertIn(f"openTdcLineupModal({m.id}", html)

    def test_11_manage_entrants_team_rename_and_deterministic_order(self):
        from app.web.controllers.category.helpers import _collect_draft_pool

        t, cat = self._setup_category("tdc-t11", num_a=2, num_b=2, num_c=2)
        teams = TeamDoublesChampionshipFormat.form_squads_from_buckets(cat, t, num_groups=1)
        self.assertEqual(len(teams), 2)

        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess["user_id"] = self.admin.id
            sess["_fresh"] = True

        # 1. Manage page shows individual entrants (6 players), not 2 team rows
        resp = client.get(f"/tournaments/{t.url_slug}/categories/{cat.id}/manage")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn("Entrants &amp; Seeds (6)", html)
        self.assertIn("Players (6)", html)
        self.assertIn("A1", html)
        self.assertIn("C2", html)
        self.assertIn("Teams formed (2)", html)

        # 2. Save draft progress updates both draft_progress and formed Participant.name
        save_resp = client.post(
            f"/tournaments/{t.url_slug}/categories/{cat.id}/teams/save-progress",
            json={
                "slots": [[], []],
                "team_names": ["Alpha Aces", "Bravo Blazers"],
                "formation_method": "chit",
            },
        )
        self.assertEqual(save_resp.status_code, 200)
        self.assertTrue(save_resp.get_json()["success"])

        draft_resp = client.get(f"/tournaments/{t.url_slug}/categories/{cat.id}/draft")
        self.assertEqual(draft_resp.status_code, 200)
        draft_html = draft_resp.get_data(as_text=True)
        self.assertIn("Alpha Aces", draft_html)
        self.assertIn("Bravo Blazers", draft_html)

        # 3. Inline rename_team updates Participant.name and syncs draft_progress
        rename_resp = client.post(
            f"/tournaments/{t.url_slug}/categories/{cat.id}/teams/{teams[0].id}/rename",
            data={"team_name": "Royal Strikers"},
            follow_redirects=True,
        )
        self.assertEqual(rename_resp.status_code, 200)
        self.assertEqual(db.session.get(Participant, teams[0].id).name, "Royal Strikers")

        # 4. _collect_draft_pool returns teams in deterministic ascending ID order
        _, _, collected_teams, _ = _collect_draft_pool(cat)
        self.assertEqual([tm.id for tm in collected_teams], sorted(tm.id for tm in teams))

    def test_12_tdc_rubber_points_modal_and_tie_progress(self):
        import json

        t, cat = self._setup_category("tdc-t12", num_a=2, num_b=2, num_c=2)
        cat.stage_scoring_config = json.dumps(
            {
                "group": {"target": 15, "margin": 1, "cap": 15},
                "semifinal": {"target": 15, "margin": 1, "cap": 15},
                "final": {"target": 21, "margin": 1, "cap": 21},
            }
        )
        db.session.commit()
        teams = TeamDoublesChampionshipFormat.form_squads_from_buckets(cat, t, num_groups=1)
        grp = Group.query.filter_by(category_id=cat.id).first()
        cat.status = "in_progress"
        fixture = Match(
            tournament_id=t.id,
            category_id=cat.id,
            group_id=grp.id,
            participant1_id=teams[0].id,
            participant2_id=teams[1].id,
            round=1,
            match_number=1,
            match_type="group_stage",
            match_stage="group",
            status="in_progress",
        )
        db.session.add(fixture)
        db.session.flush()
        rubber = Match(
            tournament_id=t.id,
            category_id=cat.id,
            group_id=grp.id,
            parent_match_id=fixture.id,
            round=1,
            match_number=1,
            rubber_number=1,
            rubber_type="doubles_1",
            participant1_id=teams[0].id,
            participant2_id=teams[1].id,
            match_type="group_stage",
            match_stage="group",
            scoring_format="points",
            points_to_win=15,
            status="pending",
        )
        db.session.add(rubber)
        db.session.commit()

        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess["user_id"] = self.admin.id
            sess["_fresh"] = True

        # 1. Category view opens Points modal ('points', 1, null, 15, ..., 'standard') and scopes TDC panel to Squads tab
        resp = client.get(f"/tournaments/{t.url_slug}/categories/{cat.id}?tab=lineups")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn("'points', 1, null, 15,", html)
        self.assertIn('title="Open scoring modal"', html)
        self.assertIn('id="tdc-squads-management-panel"', html)
        self.assertIn('id="publicGsTabBar"', html)
        self.assertIn("tdcSquadsPanel", html)
        self.assertIn(teams[0].display_name_with_captain, html)
        self.assertIn("Group Stage in Progress (1 of 1 match remaining)", html)
        self.assertNotIn("All Group Stage Matches Completed!", html)

        # 2. Inline tie progress accepts 14 - 15 points and updates parent fixture + leaderboard points
        prog_resp = client.post(
            f"/t/{t.url_slug}/categories/{cat.id}/ties/{fixture.id}/save-score-progress",
            json={"rubbers": [{"rubber_id": rubber.id, "score1": "14", "score2": "15"}]},
        )
        self.assertEqual(prog_resp.status_code, 200, prog_resp.get_data(as_text=True))
        self.assertTrue(prog_resp.get_json()["success"])
        updated_rubber = db.session.get(Match, rubber.id)
        updated_fixture = db.session.get(Match, fixture.id)
        self.assertEqual(updated_rubber.status, "completed")
        self.assertEqual(updated_rubber.score1, "14")
        self.assertEqual(updated_rubber.score2, "15")
        self.assertEqual(updated_rubber.winner_id, teams[1].id)
        self.assertEqual(updated_fixture.score1, "14")
        self.assertEqual(updated_fixture.score2, "15")
        self.assertEqual(updated_fixture.winner_id, teams[1].id)
        t2_after = db.session.get(Participant, teams[1].id)
        self.assertEqual(t2_after.group_points, 15)
        self.assertEqual(t2_after.group_points_conceded, 14)
        self.assertEqual(t2_after.group_point_diff, 1)

        # 3. Modal report endpoint also accepts points format and updates parent fixture + leaderboard points
        rep_resp = client.post(
            f"/tournaments/{t.url_slug}/categories/{cat.id}/match/{rubber.id}/report",
            data={"lock_version": 1, 
                "status": "completed",
                "scoring_format": "points",
                "points_to_win": "15",
                "points_p1": "15",
                "points_p2": "12",
                "winner_id": str(teams[0].id),
                "audit_reason": "Score Entry Mistake",
                "audit_explanation": "Verified score sheet",
            },
            follow_redirects=True,
        )
        self.assertEqual(rep_resp.status_code, 200)
        updated_rubber = db.session.get(Match, rubber.id)
        updated_fixture = db.session.get(Match, fixture.id)
        self.assertEqual(updated_rubber.score1, "15")
        self.assertEqual(updated_rubber.score2, "12")
        self.assertEqual(updated_rubber.winner_id, teams[0].id)
        self.assertEqual(updated_fixture.score1, "15")
        self.assertEqual(updated_fixture.score2, "12")
        t1_after = db.session.get(Participant, teams[0].id)
        self.assertEqual(t1_after.group_points, 15)
        self.assertEqual(t1_after.group_points_conceded, 12)
        self.assertEqual(t1_after.group_point_diff, 3)

        # 4. Stale parent tie scores (0-1) are auto-synced to rubber points totals on view_category load
        updated_fixture.score1 = "0"
        updated_fixture.score2 = "1"
        db.session.commit()
        sync_resp = client.get(f"/tournaments/{t.url_slug}/categories/{cat.id}?tab=lineups")
        self.assertEqual(sync_resp.status_code, 200)
        synced_fixture = db.session.get(Match, fixture.id)
        self.assertEqual(synced_fixture.score1, "15")
        self.assertEqual(synced_fixture.score2, "12")
        t1_resynced = db.session.get(Participant, teams[0].id)
        self.assertEqual(t1_resynced.group_points, 15)
        self.assertEqual(t1_resynced.group_points_conceded, 12)

    def test_13_tdc_standings_ranked_by_points_won_then_h2h(self):
        from app.services.format_engine.group_stage.logic import GroupStageFormat

        t, cat = self._setup_category("tdc-t13", num_a=3, num_b=3, num_c=3)
        teams = TeamDoublesChampionshipFormat.form_squads_from_buckets(cat, t, num_groups=1)
        grp = Group.query.filter_by(category_id=cat.id).first()
        t1, t2, t3 = teams[0], teams[1], teams[2]

        # t1: 2 wins, 48 pts; t2: 1 win, 49 pts; t3: 0 wins, 48 pts (lost to t1 H2H)
        m1 = Match(
            tournament_id=t.id,
            category_id=cat.id,
            group_id=grp.id,
            participant1_id=t1.id,
            participant2_id=t3.id,
            winner_id=t1.id,
            score1="24",
            score2="22",
            round=1,
            match_number=1,
            match_type="group_stage",
            status="completed",
        )
        m2 = Match(
            tournament_id=t.id,
            category_id=cat.id,
            group_id=grp.id,
            participant1_id=t1.id,
            participant2_id=t2.id,
            winner_id=t1.id,
            score1="24",
            score2="23",
            round=2,
            match_number=2,
            match_type="group_stage",
            status="completed",
        )
        m3 = Match(
            tournament_id=t.id,
            category_id=cat.id,
            group_id=grp.id,
            participant1_id=t2.id,
            participant2_id=t3.id,
            winner_id=t3.id,
            score1="26",
            score2="26",  # wait: keep distinct scores so t2=49 total, t3=48 total
            round=3,
            match_number=3,
            match_type="group_stage",
            status="completed",
        )
        # Adjust m3 so t2 gets 26 pts (total 23+26=49) and t3 gets 26? No: t3 had 22 in m1, so 26 -> 48!
        m3.winner_id = t2.id
        db.session.add_all([m1, m2, m3])
        db.session.commit()

        standings = GroupStageFormat.calculate_group_standings(grp.id)
        # Ranked by Points Won first: t2 (49 pts, 1W) -> t1 (48 pts, beat t3 H2H) -> t3 (48 pts)
        self.assertEqual([p.id for p in standings], [t2.id, t1.id, t3.id])

    def test_14_tdc_start_knockout_stage_works_with_has_group_stage_false(self):
        t, cat = self._setup_category("tdc-t14", num_a=4, num_b=4, num_c=4)
        cat.has_group_stage = False
        cat.qualifiers_per_group = 2
        teams = TeamDoublesChampionshipFormat.form_squads_from_buckets(cat, t, num_groups=2)
        groups = Group.query.filter_by(category_id=cat.id).order_by(Group.id.asc()).all()
        self.assertEqual(len(groups), 2)

        cat.status = "in_progress"
        # Add 1 completed group match per group
        for g in groups:
            g_teams = [tm for tm in teams if tm.group_id == g.id]
            m = Match(
                tournament_id=t.id,
                category_id=cat.id,
                group_id=g.id,
                participant1_id=g_teams[0].id,
                participant2_id=g_teams[1].id,
                winner_id=g_teams[0].id,
                score1="21",
                score2="15",
                round=1,
                match_number=1,
                match_type="group_stage",
                status="completed",
            )
            db.session.add(m)
        db.session.commit()

        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess["user_id"] = self.admin.id
            sess["_fresh"] = True

        resp = client.post(
            f"/tournaments/{t.url_slug}/categories/{cat.id}/start-knockout",
            follow_redirects=True,
        )
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertNotIn("This category does not have a group stage.", html)
        self.assertIn("export_standings_csv", html)
        self.assertIn("Direct Qualifier", html)
        ko_matches = Match.query.filter_by(
            category_id=cat.id, match_type="knockout", parent_match_id=None
        ).all()
        self.assertGreater(len(ko_matches), 0)
        # Knockout bracket should not duplicate parent ties with child rubbers,
        # and 2-group Semi-Finals must cross-pair (no same-group clash)
        sf_matches = [m for m in ko_matches if m.round == 1]
        self.assertEqual(len(sf_matches), 2)
        for sf in sf_matches:
            self.assertEqual(html.count(f'id="match-card-{sf.id}"'), 1)
            p1 = db.session.get(Participant, sf.participant1_id)
            p2 = db.session.get(Participant, sf.participant2_id)
            self.assertNotEqual(p1.group_id, p2.group_id)

    def test_15_tdc_finish_category_calculates_final_rankings(self):
        t, cat = self._setup_category("tdc-t15", num_a=2, num_b=2, num_c=2)
        teams = TeamDoublesChampionshipFormat.form_squads_from_buckets(cat, t, num_groups=1)
        cat.status = "in_progress"
        final_match = Match(
            tournament_id=t.id,
            category_id=cat.id,
            participant1_id=teams[0].id,
            participant2_id=teams[1].id,
            winner_id=teams[0].id,
            score1="21",
            score2="18",
            round=1,
            match_number=1,
            match_type="knockout",
            match_stage="final",
            status="completed",
        )
        db.session.add(final_match)
        db.session.commit()

        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess["user_id"] = self.admin.id
            sess["_fresh"] = True

        resp = client.post(
            f"/tournaments/{t.url_slug}/categories/{cat.id}/manage",
            data={"action": "finish_category"},
            follow_redirects=True,
        )
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertNotIn("calculate_final_rankings", html)
        self.assertEqual(db.session.get(Category, cat.id).status, "completed")
        self.assertEqual(db.session.get(Participant, teams[0].id).final_rank, 1)
        self.assertEqual(db.session.get(Participant, teams[1].id).final_rank, 2)

        t1_obj = db.session.get(Participant, teams[0].id)
        t2_obj = db.session.get(Participant, teams[1].id)
        self.assertIn(" - ", t1_obj.display_name_with_players)

        # Tournament Results tab & Category Podium display Team N - All Players
        t_resp = client.get(f"/tournaments/{t.url_slug}")
        self.assertEqual(t_resp.status_code, 200)
        t_html = t_resp.get_data(as_text=True)
        self.assertIn(t1_obj.display_name_with_players, t_html)
        self.assertIn(t2_obj.display_name_with_players, t_html)

        c_resp = client.get(f"/tournaments/{t.url_slug}/categories/{cat.id}?tab=knockout")
        self.assertEqual(c_resp.status_code, 200)
        c_html = c_resp.get_data(as_text=True)
        self.assertIn(t1_obj.display_name_with_players, c_html)
        self.assertIn(t2_obj.display_name_with_players, c_html)

    def test_16_export_category_tier_roster_pdf(self):
        t, cat = self._setup_category("tdc-t16", num_a=2, num_b=2, num_c=2)

        # Public/unauthenticated cannot export
        anon = self.app.test_client()
        anon_resp = anon.get(
            f"/tournaments/{t.url_slug}/categories/{cat.id}/export_tier_roster_pdf"
        )
        self.assertIn(anon_resp.status_code, (302, 403))

        # Admin can download Tier Roster PDF
        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess["user_id"] = self.admin.id
            sess["_fresh"] = True

        # Add an unassigned approved registration and verify assigned tiers + unassigned section in PDF
        from app.domain.models import Registration
        import io
        from pypdf import PdfReader

        unassigned_p = Player(name="Unassigned Ace", gender="Male")
        db.session.add(unassigned_p)
        db.session.flush()
        db.session.add(
            Registration(
                tournament_id=t.id,
                category_id=cat.id,
                user_id=self.admin.id,
                player_id=unassigned_p.id,
                status="approved",
            )
        )
        db.session.commit()

        pdf_resp = client.get(
            f"/tournaments/{t.url_slug}/categories/{cat.id}/export_tier_roster_pdf"
        )
        self.assertEqual(pdf_resp.status_code, 200)
        self.assertEqual(pdf_resp.content_type, "application/pdf")
        self.assertTrue(pdf_resp.data.startswith(b"%PDF"))

        reader = PdfReader(io.BytesIO(pdf_resp.data))
        pdf_text = "\n".join(page.extract_text() or "" for page in reader.pages)
        self.assertIn("Tier A — Captain (2 players)", pdf_text)
        self.assertIn("Tier B — Vice-Captain (2 players)", pdf_text)
        self.assertIn("Tier C — Member 1 (2 players)", pdf_text)
        self.assertIn("Unassigned Players (1)", pdf_text)
        self.assertIn("UNASSIGNED ACE", pdf_text)

        # Draft & Manage pages show Download Roster PDF link
        draft_resp = client.get(f"/tournaments/{t.url_slug}/categories/{cat.id}/draft")
        self.assertEqual(draft_resp.status_code, 200)
        self.assertIn("export_tier_roster_pdf", draft_resp.get_data(as_text=True))

        manage_resp = client.get(f"/tournaments/{t.url_slug}/categories/{cat.id}/manage")
        self.assertEqual(manage_resp.status_code, 200)
        self.assertIn("export_tier_roster_pdf", manage_resp.get_data(as_text=True))

        # Non-team category (e.g. Single Elimination) also shows Download Roster PDF and exports Player Roster
        se_cat = Category(
            tournament_id=t.id,
            name="Singles Open",
            format="single_elimination",
            status="setup",
        )
        db.session.add(se_cat)
        db.session.flush()
        se_p = Player(name="Singles Star", gender="Female")
        db.session.add(se_p)
        db.session.flush()
        db.session.add(
            Participant(
                tournament_id=t.id,
                category_id=se_cat.id,
                player_id=se_p.id,
                name=se_p.name,
            )
        )
        db.session.commit()

        se_manage_resp = client.get(
            f"/tournaments/{t.url_slug}/categories/{se_cat.id}/manage"
        )
        self.assertEqual(se_manage_resp.status_code, 200)
        self.assertIn("export_tier_roster_pdf", se_manage_resp.get_data(as_text=True))

        se_pdf_resp = client.get(
            f"/tournaments/{t.url_slug}/categories/{se_cat.id}/export_tier_roster_pdf"
        )
        self.assertEqual(se_pdf_resp.status_code, 200)
        self.assertEqual(se_pdf_resp.content_type, "application/pdf")
        se_reader = PdfReader(io.BytesIO(se_pdf_resp.data))
        se_text = "\n".join(page.extract_text() or "" for page in se_reader.pages)
        self.assertIn("PLAYER ROSTER", se_text)
        self.assertIn("SINGLES STAR", se_text)
        self.assertNotIn("Tier A", se_text)

    def test_17_player_names_always_saved_uppercase(self):
        p = Player(name="rahil mehta", gender="Male")
        db.session.add(p)
        db.session.flush()
        self.assertEqual(p.name, "RAHIL MEHTA")

        dummy = Player(name="TBD / Dummy (Team 1)", gender="Male", is_dummy=True)
        db.session.add(dummy)
        db.session.flush()
        self.assertEqual(dummy.name, "TBD / Dummy (Team 1)")

        t, cat = self._setup_category("tdc-t17", num_a=2, num_b=2, num_c=2)
        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess["user_id"] = self.admin.id
            sess["_fresh"] = True

        resp = client.post(
            f"/tournaments/{t.url_slug}/categories/{cat.id}/manage",
            data={
                "action": "add_participant",
                "participant_name": "john doe",
                "participant_dob": "2001-05-10",
                "participant_mobile": "9876543210",
                "participant_gender": "Male",
                "participant_academy_choice": "independent",
            },
            follow_redirects=True,
        )
        self.assertEqual(resp.status_code, 200)
        saved_p = Player.query.filter_by(name="JOHN DOE").first()
        self.assertIsNotNone(saved_p)
        saved_part = Participant.query.filter_by(category_id=cat.id, player_id=saved_p.id).first()
        self.assertIsNotNone(saved_part)
        self.assertEqual(saved_part.name, "JOHN DOE")
