import json
import os
import tempfile
import unittest
from datetime import date, datetime, timedelta

from app import create_app
from app.domain.models import Category, Match, Participant, Tournament, User, db
from app.services.scheduling.engine import auto_schedule_tournament
from app.services.scheduling.order_of_play import get_order_of_play


class GlobalTimingRulesTestCase(unittest.TestCase):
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
            username="admin_timing",
            email="admin_timing@example.com",
            role="admin",
        )
        self.admin.set_password("TestPass123!")
        db.session.add(self.admin)
        db.session.commit()

    def _login_admin(self):
        with self.client.session_transaction() as sess:
            sess["user_id"] = self.admin.id
            sess["username"] = self.admin.username
            sess["role"] = self.admin.role

    def test_per_day_category_schedule_display_and_bracket_court_time_ist(self):
        self._login_admin()
        d1 = date.today() + timedelta(days=10)
        d2 = d1 + timedelta(days=1)
        d3 = d1 + timedelta(days=2)
        t = Tournament(
            user_id=self.admin.id,
            name="IST Timing Open",
            url_slug="ist-timing-open",
            status="in_progress",
            start_date=d1,
            end_date=d3,
            num_courts=2,
            court_operating_start="06:00",
            court_operating_end="21:00",
            avg_match_duration=45,
        )
        db.session.add(t)
        db.session.flush()

        cat = Category(
            tournament_id=t.id,
            name="Mens Singles",
            format="single_elimination",
            status="in_progress",
            start_date=d1,
            end_date=d3,
            start_time="06:00",
            end_time="11:30",
            daily_schedule=json.dumps(
                {
                    d1.isoformat(): {"start": "06:00", "end": "11:30"},
                    d2.isoformat(): {"start": "06:00", "end": "11:30"},
                    d3.isoformat(): {"start": "06:00", "end": "11:30"},
                }
            ),
        )
        db.session.add(cat)
        db.session.flush()

        p1 = Participant(tournament_id=t.id, category_id=cat.id, name="Alice")
        p2 = Participant(tournament_id=t.id, category_id=cat.id, name="Bob")
        db.session.add_all([p1, p2])
        db.session.flush()

        m = Match(
            tournament_id=t.id,
            category_id=cat.id,
            match_type="knockout",
            round=1,
            match_number=1,
            participant1_id=p1.id,
            participant2_id=p2.id,
            status="pending",
        )
        db.session.add(m)
        db.session.commit()

        # 1. Per-day category schedule string on Manage Tournament
        resp_manage = self.client.get(f"/tournaments/{t.url_slug}/manage")
        self.assertEqual(resp_manage.status_code, 200)
        expected_sched = (
            f"{d1.strftime('%b %d')} 06:00 - 11:30, "
            f"{d2.strftime('%b %d')} 06:00 - 11:30, "
            f"{d3.strftime('%b %d')} 06:00 - 11:30 IST"
        ).encode()
        self.assertIn(expected_sched, resp_manage.data)

        # 2. Auto-schedule respects 06:00 - 11:30 category daily window
        m_id = m.id
        res = auto_schedule_tournament(t.id)
        self.assertEqual(res.get("scheduled"), 1)
        m = db.session.get(Match, m_id)
        self.assertIsNotNone(m.scheduled_time)
        self.assertGreaterEqual(m.scheduled_time.hour, 6)
        self.assertLess(m.scheduled_time.hour, 12)
        self.assertIsNotNone(m.court_name)

        # 3. Bracket view displays 24H IST time + court name
        resp_view = self.client.get(f"/tournaments/{t.url_slug}/categories/{cat.id}")
        self.assertEqual(resp_view.status_code, 200)
        html = resp_view.data.decode("utf-8")
        self.assertIn("IST", html)
        self.assertIn(m.court_name, html)

    def test_evening_session_starts_at_16_00(self):
        t = Tournament(
            user_id=self.admin.id,
            name="Evening Session Open",
            url_slug="evening-session-open",
            status="in_progress",
            start_date=date(2026, 12, 20),
            end_date=date(2026, 12, 20),
            court_operating_start="06:00",
            court_operating_end="22:00",
        )
        db.session.add(t)
        db.session.flush()

        cat = Category(
            tournament_id=t.id,
            name="Open Singles",
            format="single_elimination",
            status="in_progress",
            start_date=t.start_date,
            end_date=t.end_date,
            start_time="06:00",
            end_time="22:00",
        )
        db.session.add(cat)
        db.session.flush()

        p1 = Participant(tournament_id=t.id, category_id=cat.id, name="P1")
        p2 = Participant(tournament_id=t.id, category_id=cat.id, name="P2")
        p3 = Participant(tournament_id=t.id, category_id=cat.id, name="P3")
        p4 = Participant(tournament_id=t.id, category_id=cat.id, name="P4")
        db.session.add_all([p1, p2, p3, p4])
        db.session.flush()

        m_afternoon = Match(
            tournament_id=t.id,
            category_id=cat.id,
            match_type="knockout",
            round=1,
            match_number=1,
            participant1_id=p1.id,
            participant2_id=p2.id,
            court_name="Court 1",
            scheduled_time=datetime(2026, 12, 20, 15, 30),
            status="pending",
        )
        m_evening = Match(
            tournament_id=t.id,
            category_id=cat.id,
            match_type="knockout",
            round=1,
            match_number=2,
            participant1_id=p3.id,
            participant2_id=p4.id,
            court_name="Court 1",
            scheduled_time=datetime(2026, 12, 20, 16, 0),
            status="pending",
        )
        db.session.add_all([m_afternoon, m_evening])
        db.session.commit()

        oop = get_order_of_play(t.url_slug, filter_date=date(2026, 12, 20), include_unpublished=True)
        self.assertEqual(oop["evening_session_start"], "16:00")
        rows = oop["courts"]["Court 1"]
        sessions_by_num = {r["match_number"]: r["session"] for r in rows}
        self.assertEqual(sessions_by_num[1], "day")
        self.assertEqual(sessions_by_num[2], "evening")
