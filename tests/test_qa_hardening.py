import io
import os
import tempfile
import unittest
from datetime import datetime
from unittest.mock import patch

from werkzeug.datastructures import FileStorage

from app import create_app
from app.core.security import bootstrap_superadmin
from app.domain.models import Category, Match, Participant, Tournament, TournamentStaff, User, db
from app.services.tournament_service import generate_court_pin
from app.services.user_service import request_password_reset
from app.services.utils.time_utils import IST, format_datetime_ist, now_ist, now_utc
from app.services.utils.uploads import MAX_FILE_SIZE, save_uploaded_logo
from config import Config


class _QATestConfig(Config):
    TESTING = True
    WTF_CSRF_ENABLED = False
    MAIL_SUPPRESS_SEND = True
    SQLALCHEMY_ENGINE_OPTIONS = {}
    JWT_SECRET_KEY = "qa-test-jwt-secret-key-minimum-32-bytes"


class QAHardeningTestCase(unittest.TestCase):
    def setUp(self):
        self.db_fd, self.db_path = tempfile.mkstemp(suffix=".db")

        class LocalConfig(_QATestConfig):
            SQLALCHEMY_DATABASE_URI = f"sqlite:///{self.db_path}"

        self.app = create_app(LocalConfig)
        self.client = self.app.test_client()
        self.ctx = self.app.app_context()
        self.ctx.push()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.ctx.pop()
        os.close(self.db_fd)
        if os.path.exists(self.db_path):
            os.unlink(self.db_path)

    def test_01_ist_no_double_shift(self):
        utc_sample = datetime(2026, 12, 8, 7, 30)
        self.assertEqual(format_datetime_ist(utc_sample, "%H:%M"), "13:00")

        ist_aware = now_ist(aware=True)
        self.assertEqual(ist_aware.tzinfo, IST)
        self.assertEqual(format_datetime_ist(ist_aware, "%H:%M"), ist_aware.strftime("%H:%M"))

        naive_utc = now_utc()
        self.assertIsNone(naive_utc.tzinfo)

    def test_02_upload_rejects_svg_oversized_and_spoofed_magic_bytes(self):
        svg_file = FileStorage(
            stream=io.BytesIO(b"<svg><script>alert(1)</script></svg>"),
            filename="evil.svg",
            content_type="image/svg+xml",
        )
        with self.assertRaises(ValueError):
            save_uploaded_logo(svg_file)

        spoofed_png = FileStorage(
            stream=io.BytesIO(b"not-actually-a-png"),
            filename="fake.png",
            content_type="image/png",
        )
        with self.assertRaises(ValueError):
            save_uploaded_logo(spoofed_png)

        oversized = FileStorage(
            stream=io.BytesIO(b"\x89PNG\r\n\x1a\n" + b"0" * (MAX_FILE_SIZE + 10)),
            filename="huge.png",
            content_type="image/png",
        )
        with self.assertRaises(ValueError):
            save_uploaded_logo(oversized)

        valid_png = FileStorage(
            stream=io.BytesIO(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32),
            filename="logo.png",
            content_type="image/png",
        )
        saved_url = save_uploaded_logo(valid_png, subfolder="test_logos")
        self.assertIsNotNone(saved_url)
        self.assertTrue(saved_url.startswith("/static/uploads/test_logos/"))
        self.assertTrue(saved_url.endswith(".png"))

    def test_03_bootstrap_superadmin_fails_closed_in_production(self):
        User.query.delete()
        db.session.commit()
        with patch.dict(
            os.environ, {"APP_ENV": "production", "SUPERADMIN_PASSWORD": ""}, clear=False
        ):
            with self.assertRaises(RuntimeError):
                bootstrap_superadmin()

    def test_04_forgot_password_no_enumeration_and_dispatches_email(self):
        active_user = User(username="qa_active", email="qa_active@example.com", role="user")
        active_user.set_password("SecurePass123!")
        deleted_user = User(username="qa_deleted", email="qa_deleted@example.com", role="deleted")
        deleted_user.set_password("SecurePass123!")
        db.session.add_all([active_user, deleted_user])
        db.session.commit()

        with patch("app.services.email_service.send_password_reset_email") as mock_send:
            res_missing = request_password_reset("nobody@example.com")
            res_deleted = request_password_reset("qa_deleted@example.com")
            res_active = request_password_reset("qa_active@example.com")

            self.assertEqual(res_missing["message"], res_active["message"])
            self.assertEqual(res_deleted["message"], res_active["message"])
            self.assertIsNone(res_missing["token"])
            self.assertIsNone(res_deleted["token"])
            self.assertIsNotNone(res_active["token"])
            mock_send.assert_called_once()

    def test_05_court_pin_and_forgot_password_rate_limited(self):
        owner = User(username="qa_owner", email="qa_owner@example.com", role="admin")
        owner.set_password("SecurePass123!")
        db.session.add(owner)
        db.session.commit()
        t = Tournament(user_id=owner.id, name="QA Open", url_slug="qa-open")
        db.session.add(t)
        db.session.commit()

        for _ in range(11):
            resp = self.client.post("/t/qa-open/score-login", data={"pin": "000000"})
        self.assertIn("Too many PIN attempts", resp.get_data(as_text=True))

        for _ in range(6):
            resp2 = self.client.post("/forgot-password", data={"email": "nobody@example.com"})
        self.assertIn("Too many password reset requests", resp2.get_data(as_text=True))

        from app.services.utils.rate_limiter import reset_rate_limit

        reset_rate_limit(f"court_pin_{t.id}_127.0.0.1")
        reset_rate_limit("web_forgot_pw_127.0.0.1")

    def test_06_score_logger_global_pin_login_and_live_scoring(self):
        from datetime import timedelta

        owner = User(username="sl_owner", email="sl_owner@example.com", role="admin")
        owner.set_password("SecurePass123!")
        db.session.add(owner)
        db.session.commit()

        today = now_utc().date()
        t = Tournament(
            user_id=owner.id,
            name="Score Logger Open",
            url_slug="score-logger-open",
            status="in_progress",
            start_date=today,
            end_date=today + timedelta(days=1),
            num_courts=2,
        )
        db.session.add(t)
        db.session.commit()

        cat = Category(
            tournament_id=t.id,
            name="Men's Singles",
            format="single_elimination",
            status="in_progress",
            draw_published=True,
            scoring_format="games",
            num_sets=1,
            games_per_set=6,
            start_date=t.start_date,
            end_date=t.end_date,
            start_time="09:00",
            end_time="19:00",
        )
        db.session.add(cat)
        db.session.commit()

        p1 = Participant(tournament_id=t.id, category_id=cat.id, name="Player One")
        p2 = Participant(tournament_id=t.id, category_id=cat.id, name="Player Two")
        db.session.add_all([p1, p2])
        db.session.commit()

        from datetime import time

        m = Match(
            tournament_id=t.id,
            category_id=cat.id,
            participant1_id=p1.id,
            participant2_id=p2.id,
            round=1,
            match_number=1,
            match_type="knockout",
            status="pending",
            scheduled_date=today,
            scheduled_time=datetime.combine(today, time(10, 0)),
            court_name="Court 1",
        )
        db.session.add(m)
        db.session.commit()

        pin, _ = generate_court_pin(t.id, role="official", assigned_court=None, hours_valid=24)
        self.assertEqual(len(pin), 6)
        self.assertIsNotNone(
            TournamentStaff.query.filter_by(tournament_id=t.id, access_pin=pin).first()
        )

        # /login exposes Score Logger PIN link
        login_resp = self.client.get("/login")
        self.assertIn("Score Logger PIN Login", login_resp.get_data(as_text=True))

        # Global /score-login requires selecting a tournament
        missing_resp = self.client.post("/score-login", data={"pin": pin}, follow_redirects=True)
        self.assertEqual(missing_resp.status_code, 200)
        self.assertIn("Please select a tournament", missing_resp.get_data(as_text=True))

        # Global /score-login signs in with tournament_id + 6-digit PIN
        resp = self.client.post(
            "/score-login", data={"tournament_id": str(t.id), "pin": pin}, follow_redirects=True
        )
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn("Score Logger Mode Active", html)
        self.assertIn("Start Match", html)

        # Score logger can toggle match to in_progress
        toggle_resp = self.client.post(
            f"/match/{m.id}/toggle-status",
            json={"status": "in_progress"},
        )
        self.assertEqual(toggle_resp.status_code, 200)
        self.assertTrue(toggle_resp.get_json()["success"])

        # Score logger can enter final score
        report_resp = self.client.post(
            f"/t/{t.url_slug}/categories/{cat.id}/match/{m.id}/report",
            data={
                "action": "completed",
                "winner_id": str(p1.id),
                "set1_p1": "6",
                "set1_p2": "3",
                "lock_version": m.lock_version or 1,
            },
            follow_redirects=True,
        )
        self.assertEqual(report_resp.status_code, 200)
        db.session.refresh(m)
        self.assertEqual(m.status, "completed")
        self.assertEqual(m.winner_id, p1.id)

        # Score logger is still blocked from admin manage page
        manage_resp = self.client.get(f"/t/{t.url_slug}/manage")
        self.assertIn(manage_resp.status_code, (302, 401, 403))

        # Score logout clears session
        logout_resp = self.client.get(f"/t/{t.url_slug}/score-logout", follow_redirects=True)
        self.assertEqual(logout_resp.status_code, 200)
        self.assertIn("Exited Court Scoring Mode", logout_resp.get_data(as_text=True))
