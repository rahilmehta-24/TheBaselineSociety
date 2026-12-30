import os
import tempfile
import unittest
from datetime import date, datetime

from app import create_app
from app.domain.models import Category, Match, Participant, Tournament, User, db


class OrderOfPlayRedesignTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.db_fd, cls.db_path = tempfile.mkstemp(suffix=".db")
        os.close(cls.db_fd)

        class TestConfig:
            TESTING = True
            SECRET_KEY = "test-secret-key"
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
        self.client = self.app.test_client()
        Match.query.delete()
        Participant.query.delete()
        Category.query.delete()
        Tournament.query.delete()
        User.query.delete()
        db.session.commit()

        self.admin = User(
            username="admin_redesign",
            email="admin_redesign@example.com",
            role="admin",
        )
        self.admin.set_password("TestPass123!")
        db.session.add(self.admin)
        db.session.commit()

        self.tournament = Tournament(
            name="Redesign Open",
            url_slug="redesign-open",
            start_date=date(2026, 8, 1),
            end_date=date(2026, 8, 2),
            court_operating_start="06:00",
            court_operating_end="20:00",
            num_courts=2,
            court_names="Court 1, Court 2",
        )
        db.session.add(self.tournament)
        db.session.commit()

        self.cat_team = Category(
            tournament_id=self.tournament.id,
            name="Team Cup",
            format="group_stage",
            draw_published=True,
            start_date=self.tournament.start_date,
            end_date=self.tournament.end_date,
            start_time="06:00",
            end_time="20:00",
        )
        self.cat_singles = Category(
            tournament_id=self.tournament.id,
            name="U10 Girls",
            format="single_elimination",
            draw_published=True,
            start_date=self.tournament.start_date,
            end_date=self.tournament.end_date,
            start_time="06:00",
            end_time="20:00",
        )
        db.session.add_all([self.cat_team, self.cat_singles])
        db.session.commit()

        p1 = Participant(tournament_id=self.tournament.id, category_id=self.cat_singles.id, name="Jihasa Shah")
        p2 = Participant(tournament_id=self.tournament.id, category_id=self.cat_singles.id, name="Hetvi Mehta")
        t1 = Participant(tournament_id=self.tournament.id, category_id=self.cat_team.id, name="Team Alpha")
        t2 = Participant(tournament_id=self.tournament.id, category_id=self.cat_team.id, name="Team Beta")
        db.session.add_all([p1, p2, t1, t2])
        db.session.commit()
        self.p1_id = p1.id
        self.p2_id = p2.id

        # Day 1: 1 team tie with 2 rubbers + 2 overflow matches
        tie = Match(
            tournament_id=self.tournament.id,
            category_id=self.cat_team.id,
            round=1,
            match_number=1,
            participant1_id=t1.id,
            participant2_id=t2.id,
            scheduled_date=date(2026, 8, 1),
            scheduled_time=datetime(2026, 8, 1, 6, 0),
            court_name="Court 1",
            status="pending",
            overflow=True,
        )
        db.session.add(tie)
        db.session.flush()
        for r_num in (1, 2):
            db.session.add(
                Match(
                    tournament_id=self.tournament.id,
                    category_id=self.cat_team.id,
                    parent_match_id=tie.id,
                    round=1,
                    match_number=r_num,
                    scheduled_date=date(2026, 8, 1),
                    scheduled_time=datetime(2026, 8, 1, 6, 0),
                    court_name="Court 1",
                    status="pending",
                )
            )

        # Day 2: 2 individual singles matches, 1 marked overflow, opener has is_not_before=True
        m_open = Match(
            tournament_id=self.tournament.id,
            category_id=self.cat_singles.id,
            round=1,
            match_number=1,
            participant1_id=p1.id,
            participant2_id=p2.id,
            scheduled_date=date(2026, 8, 2),
            scheduled_time=datetime(2026, 8, 2, 6, 0),
            court_name="Court 1",
            status="pending",
            is_not_before=True,
            overflow=False,
        )
        m_next = Match(
            tournament_id=self.tournament.id,
            category_id=self.cat_singles.id,
            round=1,
            match_number=2,
            participant1_id=p2.id,
            participant2_id=p1.id,
            scheduled_date=date(2026, 8, 2),
            scheduled_time=datetime(2026, 8, 2, 7, 10),
            court_name="Court 1",
            status="completed",
            is_not_before=True,
            overflow=True,  # completed overflow should not be counted as pending shiftable
        )
        db.session.add_all([m_open, m_next])
        db.session.commit()

    def _login_admin(self):
        with self.client.session_transaction() as sess:
            sess["user_id"] = self.admin.id
            sess["role"] = "admin"

    def test_public_timeline_default_and_no_organiser_lanes(self):
        resp = self.client.get("/t/redesign-open/order-of-play?date=2026-08-02")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)

        self.assertIn('id="oopTimelineView"', html)
        self.assertNotIn('id="oopCourtLanesView"', html)
        self.assertIn("Starts 06:00", html)
        # Day 2 only has individual matches, so subtitle must not call them team ties
        self.assertIn("matches scheduled on Day 2", html)
        self.assertNotIn("team ties", html.lower().split("matches scheduled on day 2")[0][-40:])

    def test_organiser_lanes_toggle_publish_hint_and_scoped_overflow(self):
        self._login_admin()
        # Add 1 pending overflow match on Day 2 so button renders with count (1), not Day 1's (1) + Day 2's (1) = 2
        db.session.add(
            Match(
                tournament_id=self.tournament.id,
                category_id=self.cat_singles.id,
                round=1,
                match_number=3,
                participant1_id=self.p1_id,
                participant2_id=self.p2_id,
                scheduled_date=date(2026, 8, 2),
                scheduled_time=datetime(2026, 8, 2, 8, 20),
                court_name="Court 2",
                status="pending",
                overflow=True,
            )
        )
        db.session.commit()

        resp = self.client.get("/t/redesign-open/order-of-play?date=2026-08-02")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)

        self.assertIn('id="oopTimelineView"', html)
        self.assertIn('id="oopCourtLanesView"', html)
        self.assertIn("Court Lanes", html)
        self.assertIn("Publish Day 1 (01 Aug) (Next in Queue)", html)
        self.assertIn("Shift Day 2 Overflow &rarr; Next Day (1)", html)
        self.assertIn("return confirm('Shift 1 unplayable/overflow match from Day 2", html)
        self.assertIn("Starts 06:00", html)
