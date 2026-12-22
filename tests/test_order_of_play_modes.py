import os
import tempfile
import unittest
from datetime import date, datetime, timedelta

from app import create_app
from app.domain.models import Category, Match, Participant, Tournament, User, db
from app.services.scheduling.progression import (
    check_match_progression_allowed,
    detect_progression_violations,
)


class OrderOfPlayModesTestCase(unittest.TestCase):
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
            username="admin_oop",
            email="admin_oop@example.com",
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

    def _create_two_day_fixture(self, mode=None):
        t_kwargs = dict(
            user_id=self.admin.id,
            name="Mode Test Open",
            url_slug=f"mode-test-{mode or 'default'}",
            status="in_progress",
            start_date=date(2026, 12, 20),
            end_date=date(2026, 12, 21),
        )
        if mode is not None:
            t_kwargs["order_of_play_mode"] = mode
        t = Tournament(**t_kwargs)
        db.session.add(t)
        db.session.flush()

        cat = Category(
            tournament_id=t.id,
            name="Mens Singles",
            format="single_elimination",
            status="in_progress",
        )
        db.session.add(cat)
        db.session.flush()

        p1 = Participant(tournament_id=t.id, category_id=cat.id, name="Player One")
        p2 = Participant(tournament_id=t.id, category_id=cat.id, name="Player Two")
        p3 = Participant(tournament_id=t.id, category_id=cat.id, name="Player Three")
        p4 = Participant(tournament_id=t.id, category_id=cat.id, name="Player Four")
        db.session.add_all([p1, p2, p3, p4])
        db.session.flush()

        day1_match = Match(
            tournament_id=t.id,
            category_id=cat.id,
            match_type="knockout",
            round=1,
            match_number=1,
            participant1_id=p1.id,
            participant2_id=p2.id,
            court_name="Court 1",
            scheduled_time=datetime(2026, 12, 20, 9, 0),
            status="pending",
        )
        day2_match = Match(
            tournament_id=t.id,
            category_id=cat.id,
            match_type="knockout",
            round=1,
            match_number=2,
            participant1_id=p3.id,
            participant2_id=p4.id,
            court_name="Court 1",
            scheduled_time=datetime(2026, 12, 21, 9, 0),
            status="pending",
        )
        round2_undecided = Match(
            tournament_id=t.id,
            category_id=cat.id,
            match_type="knockout",
            round=2,
            match_number=1,
            participant1_id=None,
            participant2_id=None,
            court_name="Court 1",
            scheduled_time=datetime(2026, 12, 21, 11, 0),
            status="pending",
        )
        db.session.add_all([day1_match, day2_match, round2_undecided])
        db.session.commit()
        return t, day1_match, day2_match, round2_undecided

    def test_default_mode_is_manual_and_allows_next_day_and_decided_r2_match(self):
        t, _d1, d2, r2 = self._create_two_day_fixture(mode=None)
        self.assertEqual(t.order_of_play_mode, "manual")

        allowed, err = check_match_progression_allowed(d2)
        self.assertTrue(allowed)
        self.assertIsNone(err)

        # Round 2 with undecided players must still be blocked
        r2_allowed, r2_err = check_match_progression_allowed(r2)
        self.assertFalse(r2_allowed)
        self.assertIsNotNone(r2_err)

        # Once Round 2 players are decided, scoring is unlocked even while Round 1 has pending matches
        players = Participant.query.filter_by(tournament_id=t.id).all()
        r2.participant1_id = players[0].id
        r2.participant2_id = players[2].id
        db.session.commit()
        r2_decided_allowed, r2_decided_err = check_match_progression_allowed(r2)
        self.assertTrue(r2_decided_allowed)
        self.assertIsNone(r2_decided_err)

    def test_manual_mode_allows_next_day_match(self):
        t, _d1, d2, _r2 = self._create_two_day_fixture(mode="manual")
        allowed, err = check_match_progression_allowed(d2)
        self.assertTrue(allowed)
        self.assertIsNone(err)

        d2.status = "completed"
        db.session.commit()
        self.assertEqual(detect_progression_violations(t.id), [])

    def test_order_of_play_mode_blocks_next_day_match_while_day1_pending(self):
        t, _d1, d2, _r2 = self._create_two_day_fixture(mode="order_of_play")
        allowed, err = check_match_progression_allowed(d2)
        self.assertFalse(allowed)
        self.assertIn("20 Dec", err)
        self.assertIn("must be completed before starting this match", err)

        d2.status = "in_progress"
        db.session.commit()
        violations = detect_progression_violations(t.id)
        self.assertTrue(any("2026-12-20 is incomplete" in v for v in violations))

    def test_create_manage_and_order_of_play_mode_persistence(self):
        self._login_admin()

        resp = self.client.post(
            "/tournaments/new",
            data={
                "name": "Dynamic Default Cup",
                "start_date": "2026-12-20",
                "duration_days": "2",
                "num_courts": "2",
                "court_operating_start": "08:00",
                "court_operating_end": "20:00",
            },
            follow_redirects=False,
        )
        self.assertEqual(resp.status_code, 302)
        t = Tournament.query.filter_by(name="Dynamic Default Cup").first()
        self.assertIsNotNone(t)
        self.assertEqual(t.order_of_play_mode, "manual")

        # Starting a category in default 'manual' mode must NOT auto-generate Order of Play
        cat = Category(
            tournament_id=t.id,
            name="Singles OOP Off",
            format="single_elimination",
            status="setup",
            start_date=t.start_date,
            end_date=t.end_date,
            start_time="08:00",
            end_time="20:00",
        )
        db.session.add(cat)
        db.session.flush()
        for i in range(4):
            db.session.add(Participant(tournament_id=t.id, category_id=cat.id, name=f"P{i}"))
        db.session.commit()

        self.client.post(
            f"/tournaments/{t.url_slug}/categories/{cat.id}/manage",
            data={"action": "start_category"},
            follow_redirects=False,
        )
        unscheduled = Match.query.filter_by(category_id=cat.id, round=1).all()
        self.assertTrue(len(unscheduled) > 0)
        self.assertTrue(all(m.scheduled_time is None for m in unscheduled))

        # Explicitly requesting Order of Play via reschedule_all schedules the matches
        self.client.post(
            f"/t/{t.url_slug}/order-of-play",
            data={"action": "reschedule_all"},
            follow_redirects=False,
        )
        scheduled_after = Match.query.filter_by(category_id=cat.id, round=1).all()
        self.assertTrue(all(m.scheduled_time is not None for m in scheduled_after))

        # Switch to order_of_play via Manage Tournament schedule settings
        resp_manage = self.client.post(
            f"/tournaments/{t.url_slug}/manage",
            data={
                "action": "update_schedule_settings",
                "start_date": "2026-12-20",
                "end_date": (date(2026, 12, 20) + timedelta(days=1)).strftime("%Y-%m-%d"),
                "num_courts": "2",
                "order_of_play_mode": "order_of_play",
            },
            follow_redirects=False,
        )
        self.assertEqual(resp_manage.status_code, 302)
        db.session.refresh(t)
        self.assertEqual(t.order_of_play_mode, "order_of_play")

        # Switch to manual via Order of Play quick switcher
        resp_oop = self.client.post(
            f"/t/{t.url_slug}/order-of-play",
            data={
                "action": "set_order_of_play_mode",
                "order_of_play_mode": "manual",
            },
            follow_redirects=False,
        )
        self.assertEqual(resp_oop.status_code, 302)
        db.session.refresh(t)
        self.assertEqual(t.order_of_play_mode, "manual")
