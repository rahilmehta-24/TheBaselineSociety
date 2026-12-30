import json
import os
import re
import tempfile
import unittest
from datetime import date, datetime

from app import create_app
from app.domain.models import Category, Match, Participant, Tournament, TournamentStaff, User, db


class TournamentViewTabsTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.db_fd, cls.db_path = tempfile.mkstemp(suffix=".db")
        os.close(cls.db_fd)

        class TestConfig:
            TESTING = True
            SECRET_KEY = "test-secret-key-32-bytes-minimum-length"
            JWT_SECRET_KEY = "jwt-test-secret-key-32-bytes-min"
            SQLALCHEMY_DATABASE_URI = f"sqlite:///{cls.db_path}"
            SQLALCHEMY_TRACK_MODIFICATIONS = False
            WTF_CSRF_ENABLED = False
            UPLOAD_FOLDER = tempfile.mkdtemp()

        cls.app = create_app(TestConfig)
        cls.app_context = cls.app.app_context()
        cls.app_context.push()
        with cls.app.app_context():
            db.create_all()

    @classmethod
    def tearDownClass(cls):
        db.session.remove()
        cls.app_context.pop()
        if os.path.exists(cls.db_path):
            os.remove(cls.db_path)

    def tearDown(self):
        db.session.remove()

    def test_three_tabs_player_performance_and_search_schedule(self):
        Match.query.delete()
        Participant.query.delete()
        Category.query.delete()
        Tournament.query.delete()
        User.query.delete()
        db.session.commit()

        admin = User(
            username="tabs_host",
            email="tabshost@example.com",
            role="admin",
            full_name="Tabs Host",
            account_status="ACTIVE", is_email_verified=True)
        admin.set_password("SecurePass123!")
        db.session.add(admin)
        db.session.flush()

        tourn = Tournament(
            user_id=admin.id,
            name="Tabs Cup",
            url_slug="tabs-cup",
            status="in_progress",
            has_categories=True,
        )
        db.session.add(tourn)
        db.session.flush()

        cat = Category(
            tournament_id=tourn.id,
            name="Boys U12",
            format="single_elimination",
            scoring_format="games",
            num_sets=1,
            games_per_set=6,
            status="in_progress",
            draw_published=True,
        )
        db.session.add(cat)
        db.session.flush()

        p1 = Participant(
            tournament_id=tourn.id, category_id=cat.id, name="Aarav Shah", dob=date(2014, 5, 1)
        )
        p2 = Participant(tournament_id=tourn.id, category_id=cat.id, name="Rohan Mehta")
        p3 = Participant(tournament_id=tourn.id, category_id=cat.id, name="Kabir Patel", seed=1)
        db.session.add_all([p1, p2, p3])
        db.session.flush()

        # Round 1: p1 gets a Bye (should NOT count as a played match or win in Player Performance)
        m_bye = Match(
            tournament_id=tourn.id,
            category_id=cat.id,
            match_type="knockout",
            round=1,
            match_number=1,
            participant1_id=p1.id,
            participant2_id=None,
            winner_id=p1.id,
            score1="Bye",
            score2="Bye",
            status="completed",
        )
        # Round 1: p2 beats p3 6-4
        m_played = Match(
            tournament_id=tourn.id,
            category_id=cat.id,
            match_type="knockout",
            round=1,
            match_number=2,
            participant1_id=p2.id,
            participant2_id=p3.id,
            winner_id=p2.id,
            score1="6-4",
            score2="4-6",
            status="completed",
        )
        # Round 2 (Final): p1 vs p2 scheduled
        m_upcoming = Match(
            tournament_id=tourn.id,
            category_id=cat.id,
            match_type="knockout",
            round=2,
            match_number=1,
            participant1_id=p1.id,
            participant2_id=p2.id,
            status="pending",
            court_name="Court 2",
            scheduled_time=datetime(2026, 12, 18, 10, 0),
        )
        db.session.add_all([m_bye, m_played, m_upcoming])
        db.session.commit()

        client = self.app.test_client()
        resp = client.get(f"/tournaments/{tourn.url_slug}")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)

        # 3 tabs in exact order, no Player Registry or Order of Play tab bubble
        idx_overview = html.find("Overview &amp; Divisions")
        idx_search = html.find("Search the Player")
        idx_perf = html.find("Tournament Analytics")
        self.assertNotEqual(idx_overview, -1)
        self.assertNotEqual(idx_search, -1)
        self.assertNotEqual(idx_perf, -1)
        self.assertLess(idx_overview, idx_search)
        self.assertLess(idx_search, idx_perf)
        self.assertNotIn("Player Registry", html)
        self.assertNotIn('id="btnOrderOfPlayTab"', html)

        # Extract searchablePlayersData JSON and verify upcoming match details
        m_json = re.search(r"const searchablePlayersData = (\[.*?\]);", html, re.DOTALL)
        self.assertIsNotNone(m_json)
        players_data = json.loads(m_json.group(1))
        by_name = {p["name"]: p for p in players_data}

        self.assertEqual(len(by_name["AARAV SHAH"]["upcoming_matches"]), 1)
        self.assertEqual(by_name["AARAV SHAH"]["upcoming_matches"][0]["opponent_name"], "ROHAN MEHTA")
        self.assertEqual(by_name["AARAV SHAH"]["upcoming_matches"][0]["court_name"], "Court 2")
        self.assertEqual(by_name["AARAV SHAH"]["upcoming_matches"][0]["round_label"], "Final")
        self.assertEqual(len(by_name["KABIR PATEL"]["upcoming_matches"]), 0)

        # Verify Player Performance excludes Bye from W-L and includes +2/-2 games diff
        self.assertIn("1–0", html)
        self.assertIn("0–1", html)
        self.assertIn("+2", html)
        self.assertIn("-2", html)

        # Verify overall tournament performance KPIs and spotlights
        self.assertIn("Matches Played", html)
        self.assertIn("Total Games Played", html)
        self.assertIn("Tiebreak Thrillers", html)
        self.assertIn("Most Wins", html)
        self.assertIn("Best Game Diff", html)
        self.assertIn("Closest Battle", html)
        self.assertIn("ROHAN MEHTA def. KABIR PATEL", html)

        # Verify visual analytics panels (Division Progress, Competitiveness, Court Utilization, Upsets)
        self.assertIn("Division Progress &amp; Intensity", html)
        self.assertIn("Match Competitiveness", html)
        self.assertIn("Court Utilization", html)
        self.assertIn("Upsets &amp; Seed Tracker", html)
        self.assertIn("[#1] KABIR PATEL", html)

    def test_tournament_staff_manager_sees_manage_button_and_accesses_manage_page(self):
        TournamentStaff.query.delete()
        Match.query.delete()
        Participant.query.delete()
        Category.query.delete()
        Tournament.query.delete()
        User.query.delete()
        db.session.commit()

        owner = User(
            username="owner_dir",
            email="ownerdir@example.com",
            role="admin",
            full_name="Owner Dir",
            account_status="ACTIVE", is_email_verified=True)
        owner.set_password("SecurePass123!")
        co_mgr = User(
            username="co_mgr",
            email="comgr@example.com",
            role="admin",
            full_name="Co Manager",
            account_status="ACTIVE", is_email_verified=True)
        co_mgr.set_password("SecurePass123!")
        db.session.add_all([owner, co_mgr])
        db.session.flush()

        tourn = Tournament(
            user_id=owner.id,
            name="Blossom Test",
            url_slug="blossom-test",
            status="in_progress",
            has_categories=True,
        )
        db.session.add(tourn)
        db.session.flush()

        staff = TournamentStaff(tournament_id=tourn.id, user_id=co_mgr.id, role="manager")
        db.session.add(staff)
        db.session.commit()

        client = self.app.test_client()
        client.post(
            "/login",
            data={"username": "co_mgr", "password": "SecurePass123!"},
            follow_redirects=True,
        )

        list_resp = client.get("/tournaments")
        self.assertEqual(list_resp.status_code, 200)
        list_html = list_resp.get_data(as_text=True)
        self.assertIn(f"/tournaments/{tourn.url_slug}/manage", list_html)
        self.assertNotIn(f"/tournaments/{tourn.url_slug}/delete", list_html)

        manage_resp = client.get(f"/tournaments/{tourn.url_slug}/manage")
        self.assertEqual(manage_resp.status_code, 200)

    def test_superadmin_assigns_multiple_tournaments_in_user_management(self):
        TournamentStaff.query.delete()
        Match.query.delete()
        Participant.query.delete()
        Category.query.delete()
        Tournament.query.delete()
        User.query.delete()
        db.session.commit()

        superadmin = User(
            username="sa_mgr",
            email="samgr@example.com",
            role="superadmin",
            full_name="SA Mgr",
            account_status="ACTIVE", is_email_verified=True)
        superadmin.set_password("SecurePass123!")
        owner = User(
            username="own_1",
            email="own1@example.com",
            role="admin",
            full_name="Owner One",
            account_status="ACTIVE", is_email_verified=True)
        owner.set_password("SecurePass123!")
        target_user = User(
            username="multi_admin",
            email="multi@example.com",
            role="user",
            full_name="Multi Admin",
            account_status="ACTIVE", is_email_verified=True)
        target_user.set_password("SecurePass123!")
        db.session.add_all([superadmin, owner, target_user])
        db.session.flush()

        t1 = Tournament(
            user_id=owner.id, name="Cup One", url_slug="cup-one", status="in_progress", has_categories=True
        )
        t2 = Tournament(
            user_id=owner.id, name="Cup Two", url_slug="cup-two", status="in_progress", has_categories=True
        )
        db.session.add_all([t1, t2])
        db.session.commit()

        client = self.app.test_client()
        client.post(
            "/login",
            data={"username": "sa_mgr", "password": "SecurePass123!"},
            follow_redirects=True,
        )

        # Grant access to BOTH tournaments
        resp = client.post(
            f"/admin/users/{target_user.id}/tournament-access",
            data={"tournament_ids": [str(t1.id), str(t2.id)]},
            follow_redirects=True,
        )
        self.assertEqual(resp.status_code, 200)
        staff_tids = {
            s.tournament_id
            for s in TournamentStaff.query.filter_by(user_id=target_user.id, role="manager").all()
        }
        self.assertEqual(staff_tids, {t1.id, t2.id})

        # Revoke Cup One, keep Cup Two
        client.post(
            f"/admin/users/{target_user.id}/tournament-access",
            data={"tournament_ids": [str(t2.id)]},
            follow_redirects=True,
        )
        staff_tids_after = {
            s.tournament_id
            for s in TournamentStaff.query.filter_by(user_id=target_user.id, role="manager").all()
        }
        self.assertEqual(staff_tids_after, {t2.id})

        # Log in as target_user: can manage Cup Two, blocked from Cup One
        client.post("/logout")
        client.post(
            "/login",
            data={"username": "multi_admin", "password": "SecurePass123!"},
            follow_redirects=True,
        )
        self.assertEqual(client.get(f"/tournaments/{t2.url_slug}/manage").status_code, 200)
        self.assertEqual(client.get(f"/tournaments/{t1.url_slug}/manage").status_code, 403)

    def test_dynamic_match_counts_exclude_withdrawals_and_rubbers(self):
        """Verify completed RR with withdrawals shows 6/6 (100%) and GS+KO counts ties, not rubbers."""
        from app.domain.models import Player

        owner = User(username="mc_owner", email="mc_owner@example.com", role="admin", is_email_verified=True)
        owner.set_password("SecurePass123!")
        db.session.add(owner)
        db.session.flush()

        tourn = Tournament(
            name="Match Count Cup",
            url_slug="match-count-cup",
            user_id=owner.id,
            status="in_progress",
        )
        db.session.add(tourn)
        db.session.flush()

        # 1. Completed Round Robin with 6 players, 6 played, 9 unplayed due to 2 withdrawals
        rr_cat = Category(
            tournament_id=tourn.id,
            name="U10 Girls RR",
            format="round_robin",
            status="completed",
        )
        db.session.add(rr_cat)
        db.session.flush()

        rr_parts = []
        for idx in range(6):
            pl = Player(name=f"RR Girl {idx + 1}", gender="Female")
            db.session.add(pl)
            db.session.flush()
            p = Participant(
                tournament_id=tourn.id,
                category_id=rr_cat.id,
                player_id=pl.id,
                name=pl.name,
                withdrawal_status="withdrawn" if idx >= 4 else None,
            )
            db.session.add(p)
            rr_parts.append(p)
        db.session.flush()

        # 6 completed matches among first 4 players, 9 pending involving withdrawn players
        m_num = 0
        for i in range(6):
            for j in range(i + 1, 6):
                m_num += 1
                is_active_pair = i < 4 and j < 4
                db.session.add(
                    Match(
                        tournament_id=tourn.id,
                        category_id=rr_cat.id,
                        round=1,
                        match_number=m_num,
                        match_type="round_robin",
                        participant1_id=rr_parts[i].id,
                        participant2_id=rr_parts[j].id,
                        winner_id=rr_parts[i].id if is_active_pair else None,
                        score1="11" if is_active_pair else None,
                        score2="5" if is_active_pair else None,
                        status="completed" if is_active_pair else "pending",
                    )
                )

        # 2. Group Stage + Knockout: 6 group ties + 3 knockout ties = 9 ties (with 3 rubbers each)
        gs_cat = Category(
            tournament_id=tourn.id,
            name="Team League GS+KO",
            format="group_stage",
            has_group_stage=True,
            max_players_per_team=5,
            num_groups=2,
            qualifiers_per_group=2,
            status="in_progress",
        )
        db.session.add(gs_cat)
        db.session.flush()

        gs_teams = []
        for idx in range(4):
            tm = Participant(
                tournament_id=tourn.id,
                category_id=gs_cat.id,
                name=f"Team {idx + 1}",
            )
            db.session.add(tm)
            gs_teams.append(tm)
        db.session.flush()

        # 6 group ties + 3 knockout ties, each with 3 child rubbers
        for idx in range(9):
            is_ko = idx >= 6
            parent = Match(
                tournament_id=tourn.id,
                category_id=gs_cat.id,
                round=1 if idx < 8 else 2,
                match_number=idx + 1,
                match_type="knockout" if is_ko else "group_stage",
                participant1_id=gs_teams[0].id,
                participant2_id=gs_teams[1].id,
                winner_id=gs_teams[0].id if idx < 6 else None,
                score1="2" if idx < 6 else None,
                score2="1" if idx < 6 else None,
                status="completed" if idx < 6 else "pending",
            )
            db.session.add(parent)
            db.session.flush()
            for r_num in range(1, 4):
                db.session.add(
                    Match(
                        tournament_id=tourn.id,
                        category_id=gs_cat.id,
                        parent_match_id=parent.id,
                        round=parent.round,
                        match_number=parent.match_number,
                        rubber_number=r_num,
                        rubber_type="singles" if r_num == 1 else f"doubles_{r_num - 1}",
                        match_type="rubber",
                        participant1_id=gs_teams[0].id,
                        participant2_id=gs_teams[1].id,
                        status="completed" if idx < 6 else "pending",
                    )
                )
        db.session.commit()

        client = self.app.test_client()
        resp = client.get(f"/tournaments/{tourn.url_slug}")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)

        # RR completed with withdrawals shows 6/6 and 100%, not 6/15 (40%)
        self.assertIn("6/6", html)
        self.assertIn("100%", html)
        self.assertNotIn("6/15", html)

        # GS+KO shows 6/9 (ties across group + knockout), NOT 24/36 (multiplied by rubbers)
        self.assertIn("6/9", html)
        self.assertNotIn("/36", html)


if __name__ == "__main__":
    unittest.main()
