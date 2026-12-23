import os
import tempfile
import unittest
from datetime import date

from app import create_app
from app.domain.models import Category, Match, Participant, Tournament, User, db


class PdfAccessAndCollapsibleInfoTestCase(unittest.TestCase):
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

        self.director = User(
            username="director_u",
            email="director_u@example.com",
            role="admin",
        )
        self.director.set_password("TestPass123!")

        self.coach = User(
            username="coach_u",
            email="coach_u@example.com",
            role="coach",
        )
        self.coach.set_password("TestPass123!")

        self.player = User(
            username="player_u",
            email="player_u@example.com",
            role="player",
        )
        self.player.set_password("TestPass123!")

        db.session.add_all([self.director, self.coach, self.player])
        db.session.commit()

        self.tournament = Tournament(
            user_id=self.director.id,
            name="Restricted PDF Cup",
            url_slug="restricted-pdf-cup",
            status="in_progress",
            description="<p>Tournament rules and entry fees.</p>",
            start_date=date(2026, 12, 20),
            end_date=date(2026, 12, 21),
        )
        db.session.add(self.tournament)
        db.session.flush()

        self.category = Category(
            tournament_id=self.tournament.id,
            name="Mens Singles",
            format="single_elimination",
            status="in_progress",
            draw_published=True,
        )
        db.session.add(self.category)
        db.session.flush()

        p1 = Participant(tournament_id=self.tournament.id, category_id=self.category.id, name="P1")
        p2 = Participant(tournament_id=self.tournament.id, category_id=self.category.id, name="P2")
        db.session.add_all([p1, p2])
        db.session.flush()

        m = Match(
            tournament_id=self.tournament.id,
            category_id=self.category.id,
            match_type="knockout",
            round=1,
            match_number=1,
            participant1_id=p1.id,
            participant2_id=p2.id,
            status="pending",
        )
        db.session.add(m)
        db.session.commit()

    def _login_as(self, user):
        with self.client.session_transaction() as sess:
            sess["user_id"] = user.id
            sess["username"] = user.username
            sess["role"] = user.role

    def test_collapsible_info_default_collapsed_and_pdf_hidden_for_public_and_player(self):
        # 1. Anonymous user: info collapsed by default, PDF buttons hidden, PDF routes blocked
        resp_pub = self.client.get(f"/tournaments/{self.tournament.url_slug}")
        self.assertEqual(resp_pub.status_code, 200)
        self.assertIn(b'id="tournamentInfoBody" style="display: none;', resp_pub.data)
        self.assertNotIn(b"Desk Roster PDF", resp_pub.data)

        resp_cat_pub = self.client.get(
            f"/tournaments/{self.tournament.url_slug}/categories/{self.category.id}"
        )
        self.assertEqual(resp_cat_pub.status_code, 200)
        self.assertNotIn(b"Download Bracket", resp_cat_pub.data)

        resp_oop_pub = self.client.get(f"/tournaments/{self.tournament.url_slug}/order-of-play")
        self.assertEqual(resp_oop_pub.status_code, 200)
        self.assertNotIn(b"Export PDF", resp_oop_pub.data)

        # Direct PDF endpoints must reject anonymous user
        self.assertEqual(
            self.client.get(
                f"/tournaments/{self.tournament.url_slug}/categories/{self.category.id}/export_draw_pdf"
            ).status_code,
            302,
        )
        self.assertEqual(
            self.client.get(
                f"/tournaments/{self.tournament.url_slug}/order-of-play/export_pdf"
            ).status_code,
            302,
        )

        # 2. Signed-in regular player: PDF buttons hidden, PDF endpoints return 403
        self._login_as(self.player)
        resp_cat_pl = self.client.get(
            f"/tournaments/{self.tournament.url_slug}/categories/{self.category.id}"
        )
        self.assertNotIn(b"Download Bracket", resp_cat_pl.data)
        self.assertEqual(
            self.client.get(
                f"/tournaments/{self.tournament.url_slug}/categories/{self.category.id}/export_draw_pdf"
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.get(
                f"/tournaments/{self.tournament.url_slug}/order-of-play/export_pdf"
            ).status_code,
            403,
        )

    def test_coach_and_director_can_see_and_export_pdfs(self):
        self._login_as(self.coach)
        resp_cat = self.client.get(
            f"/tournaments/{self.tournament.url_slug}/categories/{self.category.id}"
        )
        self.assertIn(b"Download Bracket", resp_cat.data)

        resp_oop = self.client.get(f"/tournaments/{self.tournament.url_slug}/order-of-play")
        self.assertIn(b"Export PDF", resp_oop.data)

        resp_pdf = self.client.get(
            f"/tournaments/{self.tournament.url_slug}/categories/{self.category.id}/export_draw_pdf"
        )
        self.assertEqual(resp_pdf.status_code, 200)
        self.assertEqual(resp_pdf.mimetype, "application/pdf")
