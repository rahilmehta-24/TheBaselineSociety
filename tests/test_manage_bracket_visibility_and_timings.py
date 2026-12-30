import os
import tempfile
import unittest
from datetime import date

from app import create_app
from app.domain.models import Category, Participant, Tournament, User, db


class ManageBracketVisibilityAndTimingsTestCase(unittest.TestCase):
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
        Participant.query.delete()
        Category.query.delete()
        Tournament.query.delete()
        User.query.delete()
        db.session.commit()

        self.admin = User(
            username="director1",
            email="director1@example.com",
            role="admin",
            full_name="Tournament Director",
            account_status="ACTIVE", is_email_verified=True)
        self.admin.set_password("SecurePass123!")
        db.session.add(self.admin)
        db.session.flush()

        self.tournament = Tournament(
            user_id=self.admin.id,
            name="Timings & Bracket Cup",
            url_slug="timings-bracket-cup",
            status="registration",
            registration_status="OPEN",
        )
        db.session.add(self.tournament)
        db.session.flush()

        self.rr_cat = Category(
            tournament_id=self.tournament.id,
            name="Under 8 Boys",
            format="round_robin",
            status="setup",
            is_registration_open=True,
            registration_status="OPEN",
            start_date=date(2026, 12, 24),
            end_date=date(2026, 12, 27),
            start_time="09:00",
            end_time="19:00",
        )
        self.gs_cat = Category(
            tournament_id=self.tournament.id,
            name="Open Group Stage",
            format="group_stage",
            status="setup",
            is_registration_open=True,
            registration_status="OPEN",
        )
        db.session.add_all([self.rr_cat, self.gs_cat])
        db.session.flush()

        for cat in (self.rr_cat, self.gs_cat):
            db.session.add_all([
                Participant(tournament_id=self.tournament.id, category_id=cat.id, name="Player One"),
                Participant(tournament_id=self.tournament.id, category_id=cat.id, name="Player Two"),
            ])
        db.session.commit()

        self.client.post(
            "/login",
            data={"username": "director1", "password": "SecurePass123!"},
            follow_redirects=True,
        )

    def test_generate_live_bracket_hidden_while_reg_open_and_shown_when_closed(self):
        # 1. While registration is open -> button must NOT appear
        resp_open = self.client.get(f"/tournaments/{self.tournament.url_slug}/manage")
        self.assertEqual(resp_open.status_code, 200)
        html_open = resp_open.get_data(as_text=True)
        self.assertNotIn('title="Generate Live Bracket"', html_open)
        self.assertNotIn("openBulkSelectModal('generateBracketsModal')", html_open)

        cat_open = self.client.get(
            f"/tournaments/{self.tournament.url_slug}/categories/{self.rr_cat.id}/manage"
        )
        self.assertEqual(cat_open.status_code, 200)
        self.assertNotIn("Generate Live Bracket", cat_open.get_data(as_text=True))

        # 2. Close registration on Round Robin & Group Stage -> button appears for both
        self.rr_cat.is_registration_open = False
        self.rr_cat.registration_status = "CLOSED"
        self.gs_cat.is_registration_open = False
        self.gs_cat.registration_status = "CLOSED"
        db.session.commit()

        resp_closed = self.client.get(f"/tournaments/{self.tournament.url_slug}/manage")
        self.assertEqual(resp_closed.status_code, 200)
        html_closed = resp_closed.get_data(as_text=True)
        self.assertIn("Generate Live Bracket", html_closed)
        # Both Round Robin and Group Stage cards render the button + bulk button
        self.assertGreaterEqual(html_closed.count('title="Generate Live Bracket"'), 2)

        cat_closed = self.client.get(
            f"/tournaments/{self.tournament.url_slug}/categories/{self.rr_cat.id}/manage"
        )
        self.assertEqual(cat_closed.status_code, 200)
        self.assertIn("Generate Live Bracket", cat_closed.get_data(as_text=True))

    def test_category_daily_schedule_and_alignment(self):
        filt = self.app.jinja_env.filters["category_daily_schedule"]
        self.assertEqual(
            filt(self.rr_cat),
            "Dec 24 09:00 - 19:00, Dec 25 09:00 - 19:00, Dec 26 09:00 - 19:00, Dec 27 09:00 - 19:00 IST",
        )

        resp = self.client.get(f"/tournaments/{self.tournament.url_slug}/manage")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn("align-items: flex-start; gap: 0.45rem;", html)
        self.assertNotIn("align-items: center; gap: 0.45rem; flex-wrap: wrap;", html)

    def test_division_rules_sections_no_duplicate_knockout_checkbox_and_save_works(self):
        resp = self.client.get(
            f"/tournaments/{self.tournament.url_slug}/categories/{self.rr_cat.id}/manage"
        )
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn("Division Identity &amp; Entry", html)
        self.assertIn("Competition &amp; Scoring Format", html)
        self.assertIn("Setup Schedule &amp; Courts", html)
        self.assertIn("Group Stage &amp; Advancement Rules", html)
        self.assertNotIn("applyScoringPreset(", html)
        self.assertEqual(html.count('id="has_knockout_stage"'), 1)

        post_resp = self.client.post(
            f"/tournaments/{self.tournament.url_slug}/categories/{self.rr_cat.id}/manage",
            data={
                "action": "update_settings",
                "name": "Under 8 Boys Updated",
                "gender": "Boys",
                "age_category": "U8",
                "format": "round_robin",
                "sub_format": "singles",
                "scoring_format": "games",
                "num_sets": "1",
                "games_per_set": "6",
                "num_groups": "2",
                "qualifiers_per_group": "2",
            },
            follow_redirects=False,
        )
        self.assertEqual(post_resp.status_code, 302)
        db.session.expire_all()
        updated = db.session.get(Category, self.rr_cat.id)
        self.assertEqual(updated.name, "Under 8 Boys Updated")
        self.assertEqual(updated.num_sets, 1)
        self.assertEqual(updated.games_per_set, 6)

    def test_odd_number_of_groups_auto_enables_lucky_losers(self):
        post_resp = self.client.post(
            f"/tournaments/{self.tournament.url_slug}/categories/{self.gs_cat.id}/manage",
            data={
                "action": "update_settings",
                "name": "Open Group Stage",
                "gender": "Mix",
                "format": "group_stage",
                "num_groups": "3",
                "qualifiers_per_group": "2",
                "total_games": "7",
                "max_players_per_team": "5",
                "singles_count": "1",
                "doubles_count": "2",
            },
            follow_redirects=False,
        )
        self.assertEqual(post_resp.status_code, 302)
        db.session.expire_all()
        updated = db.session.get(Category, self.gs_cat.id)
        self.assertEqual(updated.num_groups, 3)
        self.assertTrue(updated.allow_lucky_losers)

        get_resp = self.client.get(
            f"/tournaments/{self.tournament.url_slug}/categories/{self.gs_cat.id}/manage"
        )
        self.assertEqual(get_resp.status_code, 200)
        self.assertIn("syncLuckyLosersForGroupCount", get_resp.get_data(as_text=True))


if __name__ == "__main__":
    unittest.main()
