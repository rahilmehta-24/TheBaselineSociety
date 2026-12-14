import os
import re
import tempfile
import unittest
from datetime import date

from app import create_app
from app.domain.models import (
    Academy,
    Category,
    Participant,
    Player,
    Registration,
    Tournament,
    User,
    db,
)
from config import Config


class _UniquePlayerCountTestConfig(Config):
    TESTING = True
    WTF_CSRF_ENABLED = False
    MAIL_SUPPRESS_SEND = True
    SQLALCHEMY_ENGINE_OPTIONS = {}
    JWT_SECRET_KEY = "unique-player-count-test-jwt-secret-minimum-32"


class UniquePlayerCountsTestCase(unittest.TestCase):
    def setUp(self):
        self.db_fd, self.db_path = tempfile.mkstemp(suffix=".db")

        class LocalConfig(_UniquePlayerCountTestConfig):
            SQLALCHEMY_DATABASE_URI = f"sqlite:///{self.db_path}"

        self.app = create_app(LocalConfig)
        self.client = self.app.test_client()
        self.ctx = self.app.app_context()
        self.ctx.push()
        db.create_all()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.ctx.pop()
        os.close(self.db_fd)
        if os.path.exists(self.db_path):
            os.unlink(self.db_path)

    def test_manage_tournament_shows_unique_player_count_not_category_entries(self):
        director = User(
            username="director_user",
            full_name="Director User",
            email="director@example.com",
            role="admin",
            is_email_verified=True,
        )
        director.set_password("StrongPass123!")
        db.session.add(director)
        db.session.flush()

        academy = Academy(
            name="Test Academy",
            url_slug="test-academy",
            city="Ahmedabad",
            owner_id=director.id,
            status="APPROVED",
        )
        db.session.add(academy)
        db.session.flush()

        tournament = Tournament(
            name="Blossom Cup Test",
            url_slug="blossom-cup-test",
            status="registration",
            has_categories=True,
            user_id=director.id,
            academy_id=academy.id,
            start_date=date(2026, 12, 24),
            end_date=date(2026, 12, 27),
        )
        db.session.add(tournament)
        db.session.flush()

        cat1 = Category(
            tournament_id=tournament.id,
            name="Boys U10",
            format="knockout",
            status="registration",
        )
        cat2 = Category(
            tournament_id=tournament.id,
            name="Boys U12",
            format="knockout",
            status="registration",
        )
        cat3 = Category(
            tournament_id=tournament.id,
            name="U12 Mix",
            format="round_robin",
            status="registration",
        )
        db.session.add_all([cat1, cat2, cat3])
        db.session.flush()

        p1 = Player(name="Vivaan Chavda", email="vivaan@example.com", contact_number="9990001111")
        p2 = Player(name="Hetarth Mewada", email="hetarth@example.com", contact_number="9990002222")
        p3 = Player(name="Pending Player", email="pending@example.com", contact_number="9990003333")
        db.session.add_all([p1, p2, p3])
        db.session.flush()

        # p1 in 3 categories + p2 in 2 categories = 5 category entries, but only 2 unique enrolled players
        db.session.add_all(
            [
                Participant(
                    tournament_id=tournament.id,
                    category_id=cat1.id,
                    player_id=p1.id,
                    name=p1.name,
                    email=p1.email,
                ),
                Participant(
                    tournament_id=tournament.id,
                    category_id=cat2.id,
                    player_id=p1.id,
                    name=p1.name,
                    email=p1.email,
                ),
                Participant(
                    tournament_id=tournament.id,
                    category_id=cat3.id,
                    player_id=p1.id,
                    name=p1.name,
                    email=p1.email,
                ),
                Participant(
                    tournament_id=tournament.id,
                    category_id=cat1.id,
                    player_id=p2.id,
                    name=p2.name,
                    email=p2.email,
                ),
                Participant(
                    tournament_id=tournament.id,
                    category_id=cat2.id,
                    player_id=p2.id,
                    name=p2.name,
                    email=p2.email,
                ),
                Registration(
                    tournament_id=tournament.id,
                    category_id=cat1.id,
                    user_id=director.id,
                    player_id=p3.id,
                    status="pending",
                ),
            ]
        )
        db.session.commit()

        # 2 unique enrolled + 1 unique pending = 3 unique registered people (not 5 or 6)
        self.assertEqual(tournament.unique_registered_people_count, 3)

        login_resp = self.client.post(
            "/login",
            data={"username": "director_user", "password": "StrongPass123!"},
            follow_redirects=False,
        )
        self.assertIn(login_resp.status_code, (200, 302))

        resp = self.client.get(f"/tournaments/{tournament.url_slug}/manage")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)

        self.assertIn("<strong>2</strong> Players", html)
        self.assertIn("Players &amp; Approvals (2)", html)
        self.assertRegex(
            html,
            re.compile(r"Enrolled Players\s*<span[^>]*>\s*2\s*</span>"),
        )
        self.assertNotIn("<strong>5</strong> Players", html)
        self.assertNotIn("Players &amp; Approvals (5)", html)


if __name__ == "__main__":
    unittest.main()
