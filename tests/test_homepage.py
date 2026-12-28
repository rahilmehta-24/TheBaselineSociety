import os
import tempfile
import unittest
from app import create_app
from app.domain.models import db, Tournament, Category, Participant, Match, Player


class HomepageTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.db_fd, cls.db_path = tempfile.mkstemp(suffix=".db")
        os.close(cls.db_fd)

        class TestConfig:
            TESTING = True
            SECRET_KEY = "test-secret"
            SQLALCHEMY_DATABASE_URI = f"sqlite:///{cls.db_path}"
            SQLALCHEMY_TRACK_MODIFICATIONS = False
            WTF_CSRF_ENABLED = False
            UPLOAD_FOLDER = tempfile.mkdtemp()

        cls.app = create_app(TestConfig)
        cls.app_context = cls.app.app_context()
        cls.app_context.push()
        db.create_all()

    @classmethod
    def tearDownClass(cls):
        db.session.remove()
        cls.app_context.pop()
        if os.path.exists(cls.db_path):
            os.unlink(cls.db_path)

    def setUp(self):
        self.client = self.app.test_client()
        db.session.begin_nested()

    def tearDown(self):
        db.session.rollback()

    def _create_tournament_with_players(
        self, name="Club Open", slug="club-open", is_internal=False
    ):
        t = Tournament(
            name=name,
            url_slug=slug,
            status="in_progress",
            tournament_type="single_stage",
            is_internal=is_internal,
        )
        db.session.add(t)
        db.session.flush()

        cat = Category(
            tournament_id=t.id,
            name="Men's Singles",
            format="single_elimination",
            status="in_progress",
        )
        db.session.add(cat)
        db.session.flush()

        p1 = Participant(tournament_id=t.id, category_id=cat.id, name="Alice Vance")
        p2 = Participant(tournament_id=t.id, category_id=cat.id, name="Bob Sterling")
        db.session.add_all([p1, p2])
        db.session.flush()
        return t, cat, p1, p2

    def test_homepage_renders_single_stage_live_results_leaderboard_and_formats(self):
        t, cat, p1, p2 = self._create_tournament_with_players()

        live_match = Match(
            tournament_id=t.id,
            category_id=cat.id,
            round=1,
            match_number=1,
            participant1_id=p1.id,
            participant2_id=p2.id,
            status="in_progress",
            court_name="Court 1",
            score1="6-4, 3-2",
        )
        done_match = Match(
            tournament_id=t.id,
            category_id=cat.id,
            round=1,
            match_number=2,
            participant1_id=p1.id,
            participant2_id=p2.id,
            winner_id=p1.id,
            status="completed",
            court_name="Court 2",
            score1="6-2, 6-3",
        )
        db.session.add_all([live_match, done_match])

        top_player = Player(
            name="Rohan Kapoor",
            gender="Male",
            age_category="Open",
            academy="Baseline Academy",
            total_points=850.0,
            matches_played=10,
            matches_won=9,
            matches_lost=1,
        )
        db.session.add(top_player)
        db.session.flush()

        resp = self.client.get("/")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)

        # Quick fix: Single Stage instead of Single_Stage
        self.assertIn("Single Stage", html)
        self.assertNotIn("Single_Stage", html)

        # Live & Results section
        self.assertIn("Live &amp; Results", html)
        self.assertIn("Live Now", html)
        self.assertIn("Recent Results", html)
        self.assertIn("Court 1", html)
        self.assertIn("ALICE VANCE", html)
        self.assertIn("6-2, 6-3", html)

        # Leaderboard snapshot with age category bubbles
        self.assertIn("ROHAN KAPOOR", html)
        self.assertIn("Baseline Academy", html)
        self.assertIn("850", html)
        self.assertIn('id="lb-btn-all"', html)
        self.assertIn('id="lb-btn-open"', html)
        self.assertNotIn('id="lb-btn-veterans-60plus"', html)

        # Browse by format chip row + modal
        self.assertIn("Browse by format", html)
        self.assertIn("openFormatModal(", html)

    def test_homepage_hides_leaderboard_when_no_tournament_started(self):
        t = Tournament(
            name="Upcoming Cup",
            url_slug="upcoming-cup",
            status="registration",
            tournament_type="single_stage",
            is_internal=False,
        )
        db.session.add(t)
        db.session.flush()

        player = Player(
            name="Registered Only",
            gender="Male",
            age_category="Under 14",
            academy="City Club",
            total_points=0.0,
            matches_played=0,
        )
        db.session.add(player)
        db.session.flush()

        p = Participant(
            tournament_id=t.id,
            player_id=player.id,
            name="Registered Only",
        )
        db.session.add(p)
        db.session.flush()

        resp = self.client.get("/")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)

        self.assertNotIn("Society Standings", html)
        self.assertNotIn('id="lb-btn-all"', html)

    def test_homepage_falls_back_to_next_up_and_hides_internal_matches(self):
        t_pub, cat_pub, p1, p2 = self._create_tournament_with_players(
            name="Public Cup", slug="public-cup", is_internal=False
        )
        pending_match = Match(
            tournament_id=t_pub.id,
            category_id=cat_pub.id,
            round=1,
            match_number=1,
            participant1_id=p1.id,
            participant2_id=p2.id,
            status="pending",
            court_name="Center Court",
        )
        db.session.add(pending_match)

        t_int, cat_int, ip1, ip2 = self._create_tournament_with_players(
            name="Secret Academy Cup", slug="secret-cup", is_internal=True
        )
        internal_match = Match(
            tournament_id=t_int.id,
            category_id=cat_int.id,
            round=1,
            match_number=1,
            participant1_id=ip1.id,
            participant2_id=ip2.id,
            status="in_progress",
            court_name="Hidden Court",
        )
        db.session.add(internal_match)
        db.session.flush()

        resp = self.client.get("/")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)

        self.assertIn("Next Up", html)
        self.assertIn("Center Court", html)
        self.assertNotIn("Secret Academy Cup", html)
        self.assertNotIn("Hidden Court", html)

    def test_homepage_excludes_completed_tournament_from_live_and_results(self):
        t_done, cat_done, dp1, dp2 = self._create_tournament_with_players(
            name="Finished Grand Cup", slug="finished-grand-cup"
        )
        t_done.status = "completed"
        m_done = Match(
            tournament_id=t_done.id,
            category_id=cat_done.id,
            round=1,
            match_number=1,
            participant1_id=dp1.id,
            participant2_id=dp2.id,
            winner_id=dp1.id,
            score1="6-1, 6-2",
            score2="1-6, 2-6",
            status="completed",
            court_name="Completed Court 9",
        )
        db.session.add(m_done)
        db.session.flush()

        resp = self.client.get("/")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)

        # Completed tournament's matches must not appear in Court Activity Live & Results
        self.assertNotIn("Completed Court 9", html)
        self.assertNotIn("6-1, 6-2", html)
        self.assertIn("No live or upcoming fixtures scheduled right now", html)
        self.assertIn("No completed match results recorded yet", html)
