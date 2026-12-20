import json
import os
import tempfile
import unittest
from datetime import date, timedelta

from app import create_app
from app.domain.models import Category, Match, Participant, Tournament, User, db
from app.services.scheduling.engine import auto_schedule_tournament
from app.services.scheduling.window_resolver import resolve_knockout_half_key


class KnockoutHalfTimingsTestCase(unittest.TestCase):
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
            username="admin_halves",
            email="admin_halves@example.com",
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

    def test_resolve_knockout_half_key_round_1_only(self):
        t = Tournament(
            user_id=self.admin.id,
            name="Half Key Cup",
            url_slug="half-key-cup",
            status="in_progress",
            start_date=date(2026, 12, 20),
            end_date=date(2026, 12, 20),
        )
        db.session.add(t)
        db.session.flush()

        cat = Category(
            tournament_id=t.id,
            name="U18 Singles",
            format="single_elimination",
            status="in_progress",
        )
        db.session.add(cat)
        db.session.flush()

        r1_m1 = Match(
            tournament_id=t.id,
            category_id=cat.id,
            match_type="knockout",
            round=1,
            match_number=1,
            status="pending",
        )
        r1_m2 = Match(
            tournament_id=t.id,
            category_id=cat.id,
            match_type="knockout",
            round=1,
            match_number=2,
            status="pending",
        )
        r1_m3 = Match(
            tournament_id=t.id,
            category_id=cat.id,
            match_type="knockout",
            round=1,
            match_number=3,
            status="pending",
        )
        r1_m4 = Match(
            tournament_id=t.id,
            category_id=cat.id,
            match_type="knockout",
            round=1,
            match_number=4,
            status="pending",
        )
        r2_m1 = Match(
            tournament_id=t.id,
            category_id=cat.id,
            match_type="knockout",
            round=2,
            match_number=1,
            status="pending",
        )
        r3_m1 = Match(
            tournament_id=t.id,
            category_id=cat.id,
            match_type="knockout",
            round=3,
            match_number=1,
            status="pending",
        )
        db.session.add_all([r1_m1, r1_m2, r1_m3, r1_m4, r2_m1, r3_m1])
        db.session.commit()

        self.assertEqual(resolve_knockout_half_key(r1_m1, max_round=3), "knockout_top_half")
        self.assertEqual(resolve_knockout_half_key(r1_m2, max_round=3), "knockout_top_half")
        self.assertEqual(resolve_knockout_half_key(r1_m3, max_round=3), "knockout_bottom_half")
        self.assertEqual(resolve_knockout_half_key(r1_m4, max_round=3), "knockout_bottom_half")
        # Round 2 and Round 3 should NOT be split into halves
        self.assertIsNone(resolve_knockout_half_key(r2_m1, max_round=3))
        self.assertIsNone(resolve_knockout_half_key(r3_m1, max_round=3))

    def test_auto_schedule_respects_round_1_top_and_bottom_half_windows(self):
        future_day = date.today() + timedelta(days=7)
        t = Tournament(
            user_id=self.admin.id,
            name="Half Window Open",
            url_slug="half-window-open",
            status="in_progress",
            start_date=future_day,
            end_date=future_day,
            num_courts=2,
            court_operating_start="08:00",
            court_operating_end="20:00",
            avg_match_duration=45,
        )
        db.session.add(t)
        db.session.flush()

        cat = Category(
            tournament_id=t.id,
            name="Mens Singles",
            format="single_elimination",
            status="in_progress",
            start_date=future_day,
            end_date=future_day,
            start_time="08:00",
            end_time="20:00",
            avg_match_duration=45,
            stage_windows_json=json.dumps(
                {
                    "knockout_top_half": {"start_time": "09:00", "end_time": "12:00"},
                    "knockout_bottom_half": {"start_time": "14:00", "end_time": "18:00"},
                }
            ),
        )
        db.session.add(cat)
        db.session.flush()

        players = [
            Participant(tournament_id=t.id, category_id=cat.id, name=f"Player {i}")
            for i in range(1, 9)
        ]
        db.session.add_all(players)
        db.session.flush()

        r1_matches = []
        for idx in range(4):
            m = Match(
                tournament_id=t.id,
                category_id=cat.id,
                match_type="knockout",
                round=1,
                match_number=idx + 1,
                participant1_id=players[idx * 2].id,
                participant2_id=players[idx * 2 + 1].id,
                status="pending",
            )
            r1_matches.append(m)
        sf1 = Match(
            tournament_id=t.id,
            category_id=cat.id,
            match_type="knockout",
            round=2,
            match_number=1,
            status="pending",
        )
        sf2 = Match(
            tournament_id=t.id,
            category_id=cat.id,
            match_type="knockout",
            round=2,
            match_number=2,
            status="pending",
        )
        final = Match(
            tournament_id=t.id,
            category_id=cat.id,
            match_type="knockout",
            round=3,
            match_number=1,
            status="pending",
        )
        db.session.add_all([*r1_matches, sf1, sf2, final])
        db.session.commit()

        res = auto_schedule_tournament(t.id)
        self.assertGreaterEqual(res.get("scheduled", 0), 4)

        for m in r1_matches[:2]:
            db.session.refresh(m)
            self.assertIsNotNone(m.scheduled_time)
            self.assertGreaterEqual(m.scheduled_time.hour, 9)
            self.assertLess(m.scheduled_time.hour, 12)

        for m in r1_matches[2:]:
            db.session.refresh(m)
            self.assertIsNotNone(m.scheduled_time)
            self.assertGreaterEqual(m.scheduled_time.hour, 14)
            self.assertLess(m.scheduled_time.hour, 18)

    def test_create_and_manage_category_persists_knockout_half_windows(self):
        self._login_admin()
        t = Tournament(
            user_id=self.admin.id,
            name="Category UI Cup",
            url_slug="category-ui-cup",
            status="setup",
            start_date=date(2026, 12, 20),
            end_date=date(2026, 12, 21),
        )
        db.session.add(t)
        db.session.commit()

        resp_create = self.client.post(
            f"/tournaments/{t.url_slug}/categories/new",
            data={
                "name": "Boys U14",
                "format": "single_elimination",
                "start_date": "2026-12-20",
                "end_date": "2026-12-21",
                "start_time": "08:00",
                "end_time": "20:00",
                "knockout_top_half_start": "09:00",
                "knockout_top_half_end": "12:30",
                "knockout_bottom_half_start": "14:00",
                "knockout_bottom_half_end": "17:30",
            },
            follow_redirects=False,
        )
        self.assertEqual(resp_create.status_code, 302)

        cat = Category.query.filter_by(tournament_id=t.id, name="Boys U14").first()
        self.assertIsNotNone(cat)
        sw = json.loads(cat.stage_windows_json)
        self.assertEqual(
            sw.get("knockout_top_half"), {"start_time": "09:00", "end_time": "12:30"}
        )
        self.assertEqual(
            sw.get("knockout_bottom_half"), {"start_time": "14:00", "end_time": "17:30"}
        )

        # Update via Manage Category
        resp_manage = self.client.post(
            f"/tournaments/{t.url_slug}/categories/{cat.id}/manage",
            data={
                "action": "update_settings",
                "name": "Boys U14",
                "start_date": "2026-12-20",
                "end_date": "2026-12-21",
                "start_time": "08:00",
                "end_time": "20:00",
                "knockout_top_half_start": "08:30",
                "knockout_top_half_end": "12:00",
                "knockout_bottom_half_start": "15:00",
                "knockout_bottom_half_end": "18:30",
            },
            follow_redirects=False,
        )
        self.assertEqual(resp_manage.status_code, 302)
        db.session.refresh(cat)
        sw2 = json.loads(cat.stage_windows_json)
        self.assertEqual(
            sw2.get("knockout_top_half"), {"start_time": "08:30", "end_time": "12:00"}
        )
        self.assertEqual(
            sw2.get("knockout_bottom_half"), {"start_time": "15:00", "end_time": "18:30"}
        )
