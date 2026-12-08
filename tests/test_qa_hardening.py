import io
import os
import tempfile
import unittest
from datetime import datetime
from unittest.mock import patch

from werkzeug.datastructures import FileStorage

from app import create_app
from app.core.security import bootstrap_superadmin
from app.domain.models import Tournament, User, db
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
