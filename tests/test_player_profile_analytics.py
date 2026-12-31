import os
import tempfile
import unittest
from datetime import date, datetime, timedelta

from app import create_app
from app.domain.models import (
    Academy,
    AcademyMember,
    Category,
    Match,
    Participant,
    Player,
    PlayerTournamentRecord,
    TeamMember,
    Tournament,
    User,
    db,
)
from app.services.player_analytics_service import build_player_analytics


class PlayerProfileAnalyticsTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.db_fd, cls.db_path = tempfile.mkstemp(suffix=".db")
        os.close(cls.db_fd)

        class TestConfig:
            TESTING = True
            SECRET_KEY = "test-player-analytics-secret"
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

    def setUp(self):
        db.session.rollback()
        self.client = self.app.test_client()
        Match.query.delete()
        TeamMember.query.delete()
        Participant.query.delete()
        PlayerTournamentRecord.query.delete()
        AcademyMember.query.delete()
        Academy.query.delete()
        Player.query.delete()
        Category.query.delete()
        Tournament.query.delete()
        User.query.delete()
        db.session.commit()

    def _create_user_and_player(self, username, email, name, role="player", **player_kwargs):
        u = User(
            username=username,
            email=email,
            role=role,
            full_name=name,
            profile_completed=True,
            completion_percentage=100,
        )
        u.set_password("StrongPass123!")
        db.session.add(u)
        db.session.flush()

        p = Player(
            user_id=u.id,
            name=name,
            gender=player_kwargs.pop("gender", "Male"),
            age_category=player_kwargs.pop("age_category", "Open"),
            dob=player_kwargs.pop("dob", date(1998, 5, 10)),
            email=email,
            contact_number=player_kwargs.pop("contact_number", "9876543210"),
            blood_group=player_kwargs.pop("blood_group", "O+"),
            primary_sport="Tennis",
            skill_level="Advanced",
            **player_kwargs,
        )
        db.session.add(p)
        db.session.commit()
        return u, p

    def test_analytics_splits_efficiency_streaks_and_rubbers(self):
        _, p1 = self._create_user_and_player(
            "arjun", "arjun@test.com", "ARJUN MEHTA", total_points=650.0, matches_won=3, matches_played=4
        )
        _, p2 = self._create_user_and_player(
            "rohan", "rohan@test.com", "ROHAN SHAH", total_points=400.0, matches_won=1, matches_played=2
        )
        _, p3 = self._create_user_and_player("kabir", "kabir@test.com", "KABIR RAO")
        _, p4 = self._create_user_and_player("dev", "dev@test.com", "DEV PATEL")

        # Verified academy via AcademyMember
        acad = Academy(name="Heritage Tennis Club", url_slug="heritage-tennis-club", status="ACTIVE")
        db.session.add(acad)
        db.session.flush()
        db.session.add(
            AcademyMember(academy_id=acad.id, user_id=p1.user_id, membership_status="ACTIVE")
        )

        t = Tournament(name="Autumn Open", url_slug="autumn-open", status="in_progress", has_categories=True)
        db.session.add(t)
        db.session.flush()

        cat_singles = Category(
            tournament_id=t.id, name="Men's Singles", format="single_elimination"
        )
        cat_doubles = Category(
            tournament_id=t.id, name="Men's Doubles", format="doubles_round_robin"
        )
        cat_team = Category(
            tournament_id=t.id,
            name="Team League",
            format="team_doubles_championship",
        )
        db.session.add_all([cat_singles, cat_doubles, cat_team])
        db.session.flush()

        part1_s = Participant(tournament_id=t.id, category_id=cat_singles.id, player_id=p1.id, name=p1.name)
        part2_s = Participant(tournament_id=t.id, category_id=cat_singles.id, player_id=p2.id, name=p2.name)
        part1_d = Participant(
            tournament_id=t.id,
            category_id=cat_doubles.id,
            player_id=p1.id,
            player2_id=p3.id,
            name=f"{p1.name} / {p3.name}",
        )
        part2_d = Participant(
            tournament_id=t.id,
            category_id=cat_doubles.id,
            player_id=p2.id,
            player2_id=p4.id,
            name=f"{p2.name} / {p4.name}",
        )
        team1 = Participant(tournament_id=t.id, category_id=cat_team.id, player_id=p1.id, name="Team Alpha")
        team2 = Participant(tournament_id=t.id, category_id=cat_team.id, player_id=p2.id, name="Team Beta")
        db.session.add_all([part1_s, part2_s, part1_d, part2_d, team1, team2])
        db.session.flush()

        db.session.add(TeamMember(participant_id=team1.id, player_id=p1.id, role="captain", tier="A"))

        now = datetime.utcnow()
        # Match 1: Singles Knockout Loss as participant2 (score from p1 perspective: 6-4, 7-6(4))
        m1 = Match(
            tournament_id=t.id,
            category_id=cat_singles.id,
            round=1,
            match_number=1,
            participant1_id=part2_s.id,
            participant2_id=part1_s.id,
            winner_id=part2_s.id,
            score1="6-4, 7-6(4)",
            match_type="knockout",
            status="completed",
            completed_at=now - timedelta(days=3),
        )
        # Match 2: Doubles Group Win as participant1 (6-0, 6-1 -> 1 bagel, 1 breadstick)
        m2 = Match(
            tournament_id=t.id,
            category_id=cat_doubles.id,
            round=1,
            match_number=2,
            participant1_id=part1_d.id,
            participant2_id=part2_d.id,
            winner_id=part1_d.id,
            score1="6-0, 6-1",
            match_type="round_robin",
            status="completed",
            completed_at=now - timedelta(days=2),
        )
        # Match 3 & 4: Team League parent tie + singles rubber (should NOT double-count parent tie)
        m3_parent = Match(
            tournament_id=t.id,
            category_id=cat_team.id,
            round=1,
            match_number=3,
            participant1_id=team1.id,
            participant2_id=team2.id,
            winner_id=team1.id,
            score1="2-1",
            match_type="group_stage",
            status="completed",
            completed_at=now - timedelta(days=1),
        )
        db.session.add_all([m1, m2, m3_parent])
        db.session.flush()

        m4_rubber = Match(
            tournament_id=t.id,
            category_id=cat_team.id,
            parent_match_id=m3_parent.id,
            rubber_type="singles",
            rubber_number=1,
            round=1,
            match_number=3,
            participant1_id=team1.id,
            participant2_id=team2.id,
            winner_id=team1.id,
            p1_player1_id=p1.id,
            p2_player1_id=p2.id,
            score1="6-3, 6-4",
            match_type="group_stage",
            status="completed",
            completed_at=now - timedelta(days=1),
        )
        # Upcoming match
        m_up = Match(
            tournament_id=t.id,
            category_id=cat_singles.id,
            round=2,
            match_number=1,
            participant1_id=part1_s.id,
            participant2_id=part2_s.id,
            status="pending",
            scheduled_time=now + timedelta(days=1),
        )
        rec = PlayerTournamentRecord(
            player_id=p1.id,
            tournament_name="Autumn Open",
            level="State",
            round_reached="Winner",
            points_earned=650.0,
        )
        db.session.add_all([m4_rubber, m_up, rec])
        db.session.commit()

        analytics = build_player_analytics(p1)

        # 3 completed matches (m1, m2, m4_rubber) -> 2W 1L
        self.assertEqual(analytics["stats"]["matches_played"], 3)
        self.assertEqual(analytics["stats"]["wins"], 2)
        self.assertEqual(analytics["stats"]["losses"], 1)
        self.assertEqual(analytics["stats"]["win_rate"], 66.7)
        self.assertEqual(analytics["stats"]["titles_count"], 1)
        self.assertEqual(analytics["rank"]["overall_rank"], 1)
        self.assertEqual(analytics["verified_academy"], "Heritage Tennis Club")

        # Splits: Singles 1W-1L, Doubles 1W-0L; Group 2W-0L, Knockout 0W-1L
        self.assertEqual(analytics["splits"]["singles"]["played"], 2)
        self.assertEqual(analytics["splits"]["singles"]["wins"], 1)
        self.assertEqual(analytics["splits"]["doubles"]["played"], 1)
        self.assertEqual(analytics["splits"]["doubles"]["wins"], 1)
        self.assertEqual(analytics["splits"]["group_stage"]["wins"], 2)
        self.assertEqual(analytics["splits"]["knockout"]["losses"], 1)

        # Efficiency:
        # m1 (as p2): 4-6, 6-7(4) -> 10G won, 13G lost, 0 sets won, 2 sets lost, 1 TB played (0 won)
        # m2 (as p1): 6-0, 6-1 -> 12G won, 1G lost, 2 sets won, 0 sets lost, 1 bagel, 1 breadstick
        # m4 (as p1): 6-3, 6-4 -> 12G won, 7G lost, 2 sets won, 0 sets lost
        eff = analytics["efficiency"]
        self.assertEqual(eff["games_won"], 34)
        self.assertEqual(eff["games_lost"], 21)
        self.assertEqual(eff["game_diff"], 13)
        self.assertEqual(eff["sets_won"], 4)
        self.assertEqual(eff["sets_lost"], 2)
        self.assertEqual(eff["tiebreaks_played"], 1)
        self.assertEqual(eff["tiebreaks_won"], 0)
        self.assertEqual(eff["bagels_won"], 1)
        self.assertEqual(eff["breadsticks_won"], 1)

        # Streaks: L, W, W -> current W2, best 2
        self.assertEqual(analytics["form"]["current_streak"]["label"], "W2")
        self.assertEqual(analytics["form"]["best_win_streak"], 2)
        self.assertEqual(len(analytics["upcoming_matches"]), 1)
        self.assertEqual(len(analytics["assigned_teams"]), 1)
        self.assertEqual(len(analytics["points_trend"]), 1)

    def test_public_profile_pii_gating_and_analytics_render(self):
        u1, p1 = self._create_user_and_player(
            "owner", "owner_secret@test.com", "OWNER PLAYER", contact_number="9998887776", blood_group="AB+"
        )
        u2, _ = self._create_user_and_player("viewer", "viewer@test.com", "OTHER VIEWER")

        # Unauthenticated view: renders analytics sections, hides PII
        resp_anon = self.client.get(f"/player/{p1.id}")
        self.assertEqual(resp_anon.status_code, 200)
        html_anon = resp_anon.get_data(as_text=True)
        self.assertIn("OWNER PLAYER", html_anon)
        self.assertIn("Form &amp; Momentum", html_anon)
        self.assertIn("Format &amp; Stage Splits", html_anon)
        self.assertIn("Court Efficiency", html_anon)
        self.assertNotIn("owner_secret@test.com", html_anon)
        self.assertNotIn("9998887776", html_anon)
        self.assertNotIn("AB+", html_anon)

        # Other user view: hides PII
        with self.client.session_transaction() as sess:
            sess["user_id"] = u2.id
            sess["role"] = u2.role
        resp_other = self.client.get(f"/player/{p1.id}")
        self.assertEqual(resp_other.status_code, 200)
        self.assertNotIn("owner_secret@test.com", resp_other.get_data(as_text=True))

        # Owner view: shows PII + analytics
        with self.client.session_transaction() as sess:
            sess["user_id"] = u1.id
            sess["role"] = u1.role
        resp_owner = self.client.get(f"/player/{p1.id}")
        self.assertEqual(resp_owner.status_code, 200)
        html_owner = resp_owner.get_data(as_text=True)
        self.assertIn("owner_secret@test.com", html_owner)
        self.assertIn("9998887776", html_owner)
        self.assertIn("AB+", html_owner)

    def test_player_dashboard_renders_redesigned_analytics(self):
        u1, p1 = self._create_user_and_player("dashuser", "dash@test.com", "DASH PLAYER")
        _, p2 = self._create_user_and_player("dashopp", "dashopp@test.com", "DASH OPP")
        t = Tournament(name="Blossom Cup", url_slug="blossom-cup", status="in_progress", has_categories=True)
        db.session.add(t)
        db.session.flush()
        cat = Category(tournament_id=t.id, name="Singles", format="single_elimination")
        db.session.add(cat)
        db.session.flush()
        part1 = Participant(tournament_id=t.id, category_id=cat.id, player_id=p1.id, name=p1.name)
        part2 = Participant(tournament_id=t.id, category_id=cat.id, player_id=p2.id, name=p2.name)
        db.session.add_all([part1, part2])
        db.session.flush()
        m = Match(
            tournament_id=t.id,
            category_id=cat.id,
            round=1,
            match_number=1,
            participant1_id=part1.id,
            participant2_id=part2.id,
            winner_id=part2.id,
            score1="8-10",
            score2="10-8",
            status="completed",
        )
        db.session.add(m)
        db.session.commit()

        with self.client.session_transaction() as sess:
            sess["user_id"] = u1.id
            sess["role"] = u1.role

        resp = self.client.get("/player/dashboard")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn("DASH PLAYER", html)
        self.assertIn("Form &amp; Momentum", html)
        self.assertIn("Format &amp; Stage Splits", html)
        self.assertIn("Court Efficiency", html)
        self.assertIn("Edit Details", html)
        self.assertIn("Danger Zone", html)
        self.assertIn("8-10", html)
        self.assertNotIn("8-10 : 10-8", html)


if __name__ == "__main__":
    unittest.main()
