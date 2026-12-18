import os
import tempfile
import unittest
from datetime import date, timedelta

from app import create_app
from app.domain.models import (
    Category,
    Participant,
    Player,
    Registration,
    Tournament,
    TournamentSettings,
    User,
    db,
)
from app.services.utils.time_utils import now_utc


class ThirdPartyRegistrationPreservesUserNameTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.db_fd, cls.db_path = tempfile.mkstemp(suffix=".db")
        os.close(cls.db_fd)

        class TestConfig:
            TESTING = True
            SECRET_KEY = "test-secret-key-32-bytes-minimum-length"
            JWT_SECRET_KEY = "jwt-test-secret-key-32-bytes-min"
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
        Registration.query.delete()
        Participant.query.delete()
        Player.query.delete()
        Category.query.delete()
        TournamentSettings.query.delete()
        Tournament.query.delete()
        User.query.delete()
        db.session.commit()

        self.director = User(
            username="SiDarth",
            email="smewada@gmail.com",
            role="admin",
            full_name=None,
            account_status="ACTIVE",
        )
        self.director.set_password("SecurePass123!")
        db.session.add(self.director)
        db.session.flush()

        self.director_player = Player(
            user_id=self.director.id,
            name="SiDarth",
            email="smewada@gmail.com",
            gender="Male",
            dob=date(1990, 1, 15),
        )
        db.session.add(self.director_player)

        self.tournament = Tournament(
            user_id=self.director.id,
            name="Blossom Cup Test",
            url_slug="blossom-cup-test",
            status="registration",
            creator_name="Navarang Tennis Academy",
        )
        db.session.add(self.tournament)
        db.session.flush()

        self.category = Category(
            tournament_id=self.tournament.id,
            name="Men's Singles",
            format="single_elimination",
            status="setup",
            entry_fee=0.0,
        )
        db.session.add(self.category)
        db.session.commit()

        self.client.post(
            "/login",
            data={"username": "SiDarth", "password": "SecurePass123!"},
            follow_redirects=True,
        )

    def test_logged_in_user_registering_someone_else_preserves_own_name(self):
        resp = self.client.post(
            f"/t/{self.tournament.url_slug}/register",
            data={
                "category_id": str(self.category.id),
                "payment_method": "free",
                "participant_name": "Ayan Patel",
                "email": "ayan@example.com",
                "mobile": "9876543210",
                "gender": "Male",
                "dob": "2000-05-10",
            },
            follow_redirects=False,
        )
        self.assertIn(resp.status_code, (302, 200))

        db.session.expire_all()
        director = db.session.get(User, self.director.id)
        director_player = db.session.get(Player, self.director_player.id)
        self.assertIsNone(director.full_name)
        self.assertEqual(director_player.name, "SiDarth")

        ayan_player = Player.query.filter_by(name="Ayan Patel").first()
        self.assertIsNotNone(ayan_player)
        self.assertIsNone(ayan_player.user_id)

    def test_logged_in_user_registering_self_backfills_full_name(self):
        resp = self.client.post(
            f"/t/{self.tournament.url_slug}/register",
            data={
                "category_id": str(self.category.id),
                "payment_method": "free",
                "participant_name": "Siddharth Mewada",
                "email": "smewada@gmail.com",
                "mobile": "9825577687",
                "gender": "Male",
                "dob": "1990-01-15",
            },
            follow_redirects=False,
        )
        self.assertIn(resp.status_code, (302, 200))

        db.session.expire_all()
        director = db.session.get(User, self.director.id)
        director_player = db.session.get(Player, self.director_player.id)
        self.assertEqual(director.full_name, "Siddharth Mewada")
        self.assertEqual(director_player.name, "Siddharth Mewada")

    def test_register_page_renders_myself_and_someone_else_toggle_and_respects_mode(self):
        get_resp = self.client.get(f"/t/{self.tournament.url_slug}/register")
        self.assertEqual(get_resp.status_code, 200)
        html = get_resp.get_data(as_text=True)
        self.assertIn("Registering For", html)
        self.assertIn("btnRegForSelf", html)
        self.assertIn("btnRegForSomeoneElse", html)

        post_resp = self.client.post(
            f"/t/{self.tournament.url_slug}/register",
            data={
                "registration_for": "someone_else",
                "category_id": str(self.category.id),
                "payment_method": "free",
                "participant_name": "Rohan Shah",
                "email": "rohan.shah@example.com",
                "mobile": "9811122233",
                "gender": "Male",
                "dob": "1998-04-20",
            },
            follow_redirects=False,
        )
        self.assertIn(post_resp.status_code, (302, 200))

        db.session.expire_all()
        director = db.session.get(User, self.director.id)
        director_player = db.session.get(Player, self.director_player.id)
        self.assertIsNone(director.full_name)
        self.assertEqual(director_player.name, "SiDarth")

        rohan = Player.query.filter_by(name="Rohan Shah").first()
        self.assertIsNotNone(rohan)
        self.assertIsNone(rohan.user_id)


if __name__ == "__main__":
    unittest.main()
