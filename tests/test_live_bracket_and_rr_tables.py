import os
import tempfile
import unittest
from datetime import date

from app import create_app
from app.domain.models import Category, Match, Participant, Tournament, User, db


class LiveBracketAndRRTablesTestCase(unittest.TestCase):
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
            username="admin_lb",
            email="admin_lb@example.com",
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

    def test_generate_live_bracket_buttons_and_round_robin_table(self):
        self._login_admin()
        t = Tournament(
            user_id=self.admin.id,
            name="Live Bracket Open",
            url_slug="live-bracket-open",
            status="setup",
            start_date=date(2026, 12, 20),
            end_date=date(2026, 12, 21),
        )
        db.session.add(t)
        db.session.flush()

        cat_ko = Category(
            tournament_id=t.id,
            name="Mens Knockout",
            format="single_elimination",
            status="setup",
        )
        cat_rr = Category(
            tournament_id=t.id,
            name="Womens Round Robin",
            format="round_robin",
            status="setup",
        )
        db.session.add_all([cat_ko, cat_rr])
        db.session.flush()

        for i in range(1, 5):
            db.session.add(Participant(tournament_id=t.id, category_id=cat_ko.id, name=f"KO P{i}"))
            db.session.add(Participant(tournament_id=t.id, category_id=cat_rr.id, name=f"RR P{i}"))
        db.session.commit()

        # Manage Tournament shows Generate Live Bracket for both setup categories
        resp_t_manage = self.client.get(f"/tournaments/{t.url_slug}/manage")
        self.assertEqual(resp_t_manage.status_code, 200)
        self.assertIn(b"Generate Live Bracket", resp_t_manage.data)

        # Manage Category shows Generate Live Bracket even while tournament is setup
        resp_c_manage = self.client.get(
            f"/tournaments/{t.url_slug}/categories/{cat_rr.id}/manage"
        )
        self.assertEqual(resp_c_manage.status_code, 200)
        self.assertIn(b"Generate Live Bracket", resp_c_manage.data)

        # Start KO category -> redirects to Live Bracket view
        resp_start_ko = self.client.post(
            f"/tournaments/{t.url_slug}/categories/{cat_ko.id}/manage",
            data={"action": "start_category"},
            follow_redirects=False,
        )
        self.assertEqual(resp_start_ko.status_code, 302)
        self.assertIn(f"/categories/{cat_ko.id}", resp_start_ko.location)

        # Start RR category -> redirects to Live Bracket view with tabular structure
        resp_start_rr = self.client.post(
            f"/tournaments/{t.url_slug}/categories/{cat_rr.id}/manage",
            data={"action": "start_category"},
            follow_redirects=True,
        )
        self.assertEqual(resp_start_rr.status_code, 200)
        self.assertIn(b"rr-fixtures-table", resp_start_rr.data)
        self.assertIn(b"League Standings", resp_start_rr.data)
        self.assertIn(b"Results Matrix Grid", resp_start_rr.data)
