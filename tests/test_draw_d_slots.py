import os
import tempfile
import unittest
from datetime import date

from app import create_app
from app.domain.models import Category, Match, Participant, Tournament, User, db
from app.services.pdf.draw_adapter import DrawExportAdapter


class DrawDSlotsTestCase(unittest.TestCase):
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
            username="admin_dslot",
            email="admin_dslot@example.com",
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

    def test_seeded_shows_bye_unseeded_shows_d_and_late_entry_fills_d_slot(self):
        self._login_admin()
        t = Tournament(
            user_id=self.admin.id,
            name="D Slot Open",
            url_slug="d-slot-open",
            status="in_progress",
            start_date=date(2026, 12, 20),
            end_date=date(2026, 12, 21),
        )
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

        seeded_p = Participant(
            tournament_id=t.id,
            category_id=cat.id,
            name="Seed One Player",
            manual_seed=1,
        )
        unseeded_p = Participant(
            tournament_id=t.id,
            category_id=cat.id,
            name="Unseeded Player",
        )
        db.session.add_all([seeded_p, unseeded_p])
        db.session.flush()

        seeded_m = Match(
            tournament_id=t.id,
            category_id=cat.id,
            match_type="knockout",
            bracket_type="main",
            round=1,
            match_number=1,
            participant1_id=seeded_p.id,
            participant2_id=None,
            winner_id=seeded_p.id,
            is_bye=True,
            status="completed",
            score1="Bye",
            score2="",
        )
        unseeded_m = Match(
            tournament_id=t.id,
            category_id=cat.id,
            match_type="knockout",
            bracket_type="main",
            round=1,
            match_number=2,
            participant1_id=unseeded_p.id,
            participant2_id=None,
            winner_id=unseeded_p.id,
            is_bye=True,
            status="completed",
            score1="Bye",
            score2="",
        )
        r2_m = Match(
            tournament_id=t.id,
            category_id=cat.id,
            match_type="knockout",
            bracket_type="main",
            round=2,
            match_number=1,
            participant1_id=seeded_p.id,
            participant2_id=unseeded_p.id,
            status="pending",
        )
        db.session.add_all([seeded_m, unseeded_m, r2_m])
        db.session.commit()

        # 1. HTML bracket renders Bye for seeded and D. for unseeded
        resp_view = self.client.get(f"/tournaments/{t.url_slug}/categories/{cat.id}")
        self.assertEqual(resp_view.status_code, 200)
        html = resp_view.data.decode("utf-8")
        self.assertIn(">Bye<", html)
        self.assertIn(">D.<", html)

        # 2. PDF adapter formats seeded bye as "Bye" and unseeded bye as "D."
        seeded_slot = DrawExportAdapter.format_participant_slot(None, seeded_m, False)
        unseeded_slot = DrawExportAdapter.format_participant_slot(None, unseeded_m, False)
        self.assertEqual(seeded_slot["name"], "Bye")
        self.assertEqual(unseeded_slot["name"], "D.")

        # 3. Late entry placed into unseeded D. slot (leaving seeded Bye intact)
        resp_add = self.client.post(
            f"/tournaments/{t.url_slug}/categories/{cat.id}/manage",
            data={
                "action": "add_participant",
                "participant_name": "Late Entrant",
            },
            follow_redirects=True,
        )
        self.assertEqual(resp_add.status_code, 200)
        self.assertIn(b"placed in D. slot", resp_add.data)

        db.session.refresh(seeded_m)
        db.session.refresh(unseeded_m)
        db.session.refresh(r2_m)

        self.assertTrue(seeded_m.is_bye)
        self.assertIsNone(seeded_m.participant2_id)
        self.assertFalse(unseeded_m.is_bye)
        self.assertIsNotNone(unseeded_m.participant2_id)
        self.assertEqual(unseeded_m.status, "pending")
        self.assertIsNone(r2_m.participant2_id)
