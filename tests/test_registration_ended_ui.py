import os
import tempfile
import unittest
from datetime import date, timedelta

from app import create_app
from app.domain.models import Category, Participant, Tournament, User, db
from app.services.utils.time_utils import now_utc


class RegistrationEndedUITestCase(unittest.TestCase):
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
        Participant.query.delete()
        Category.query.delete()
        Tournament.query.delete()
        User.query.delete()
        db.session.commit()

        self.admin = User(
            username="admin_reg_ui",
            email="admin_reg_ui@example.com",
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

    def test_registration_prompts_hidden_when_deadline_passed_or_categories_closed_or_started(self):
        self._login_admin()
        t = Tournament(
            user_id=self.admin.id,
            name="Reg Window Open",
            url_slug="reg-window-open",
            status="registration",
            registration_status="OPEN",
            registration_closes_at=now_utc() + timedelta(days=2),
            has_categories=True,
            start_date=date(2026, 12, 25),
            end_date=date(2026, 12, 26),
        )
        db.session.add(t)
        db.session.flush()

        cat = Category(
            tournament_id=t.id,
            name="Mens Singles",
            format="single_elimination",
            status="setup",
            is_registration_open=True,
        )
        db.session.add(cat)
        db.session.flush()
        db.session.add(Participant(tournament_id=t.id, category_id=cat.id, name="P1"))
        db.session.add(Participant(tournament_id=t.id, category_id=cat.id, name="P2"))
        db.session.commit()

        # 1. Genuinely open -> shows Register Entry and Go to Registration Form
        resp_open = self.client.get(f"/tournaments/{t.url_slug}")
        self.assertEqual(resp_open.status_code, 200)
        self.assertIn(b"Register Entry", resp_open.data)
        self.assertIn(b"Go to Registration Form", resp_open.data)

        # 2. Deadline passed -> hidden even if registration_status == 'OPEN'
        t.registration_closes_at = now_utc() - timedelta(hours=1)
        db.session.commit()
        resp_expired = self.client.get(f"/tournaments/{t.url_slug}")
        self.assertEqual(resp_expired.status_code, 200)
        self.assertNotIn(b"Register Entry", resp_expired.data)
        self.assertNotIn(b"Go to Registration Form", resp_expired.data)
        self.assertNotIn(b"Registration is currently Open!", resp_expired.data)

        # 3. Future deadline but all categories closed -> hidden and /register redirects
        t.registration_closes_at = now_utc() + timedelta(days=2)
        cat.is_registration_open = False
        db.session.commit()
        resp_cats_closed = self.client.get(f"/tournaments/{t.url_slug}")
        self.assertNotIn(b"Register Entry", resp_cats_closed.data)
        self.assertNotIn(b"Go to Registration Form", resp_cats_closed.data)
        resp_reg = self.client.get(f"/tournaments/{t.url_slug}/register", follow_redirects=False)
        self.assertEqual(resp_reg.status_code, 302)

        # 4. Launching tournament closes registration_status
        cat.is_registration_open = True
        db.session.commit()
        self.client.post(
            f"/tournaments/{t.url_slug}/manage",
            data={"action": "start_tournament"},
            follow_redirects=False,
        )
        db.session.refresh(t)
        self.assertEqual(t.registration_status, "CLOSED")
        resp_started = self.client.get(f"/tournaments/{t.url_slug}")
        self.assertNotIn(b"Register Entry", resp_started.data)
        self.assertNotIn(b"Go to Registration Form", resp_started.data)
