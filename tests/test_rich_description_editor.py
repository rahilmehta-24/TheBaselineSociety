"""
Tests for Rich Text Tournament Description Editor & Safe HTML Sanitization.
"""

import os
import tempfile
import unittest

from app import create_app, db
from app.domain.models import Category, Tournament, User
from app.services.utils.validation import render_rich_description_html, sanitize_rich_html


class RichDescriptionEditorTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.db_fd, cls.db_path = tempfile.mkstemp(suffix=".db")
        os.close(cls.db_fd)

        class TestConfig:
            TESTING = True
            SECRET_KEY = "test-rte-secret"
            JWT_SECRET_KEY = "test-rte-jwt-secret"
            SQLALCHEMY_DATABASE_URI = f"sqlite:///{cls.db_path}"
            SQLALCHEMY_TRACK_MODIFICATIONS = False
            WTF_CSRF_ENABLED = False

        cls.app = create_app(TestConfig)
        cls.client = cls.app.test_client()

        with cls.app.app_context():
            db.create_all()

    @classmethod
    def tearDownClass(cls):
        with cls.app.app_context():
            db.session.remove()
            db.drop_all()
        if os.path.exists(cls.db_path):
            os.remove(cls.db_path)

    def setUp(self):
        self.app_context = self.app.app_context()
        self.app_context.push()

    def tearDown(self):
        db.session.rollback()
        self.app_context.pop()

    def _create_user(self, username, email, role="admin"):
        u = User(
            username=username,
            email=email,
            role=role,
            full_name=username.title(),
            is_email_verified=True,
            profile_completed=True,
        )
        u.set_password("Password123!")
        db.session.add(u)
        db.session.flush()
        return u

    def _login(self, username):
        self.client.get("/logout", follow_redirects=True)
        return self.client.post(
            "/login",
            data={"username": username, "password": "Password123!"},
            follow_redirects=True,
        )

    def test_01_sanitizer_preserves_safe_formatting_and_strips_xss(self):
        """Sanitizer keeps rich toolbar formatting & safe links while stripping XSS vectors."""
        dirty = (
            '<h2>Schedule</h2><script>alert("xss")</script>'
            "<p style=\"text-align: center; background-image: url('evil');\">"
            '<span style="color: #0F3D2E; background-color: #FDE68A; font-size: 18px; font-weight: bold; font-style: italic; text-decoration-line: underline;">Bold Highlight</span>'
            '<span style="font-size: 999px;">Oversize Blocked</span></p>'
            '<ul><li><a href="upi://pay?pa=sdesai216-1@okaxis" onclick="steal()">Pay UPI</a></li>'
            '<li><a href="javascript:alert(1)">Bad Link</a></li>'
            '<li><font color="#047857" size="5">Green Note</font></li></ul>'
            "<img src=x onerror=alert(1)><iframe src='https://evil.com'>drop</iframe>"
        )
        cleaned = sanitize_rich_html(dirty)
        self.assertIsNotNone(cleaned)
        self.assertNotIn("<script", cleaned)
        self.assertNotIn("alert(", cleaned)
        self.assertNotIn("<iframe", cleaned)
        self.assertNotIn("onclick", cleaned)
        self.assertNotIn("onerror", cleaned)
        self.assertNotIn("javascript:", cleaned)
        self.assertNotIn("background-image", cleaned)

        self.assertIn("<h2>Schedule</h2>", cleaned)
        self.assertIn('style="text-align: center"', cleaned)
        self.assertIn(
            "color: #0F3D2E; background-color: #FDE68A; font-size: 18px; font-weight: bold; font-style: italic; text-decoration: underline",
            cleaned,
        )
        self.assertNotIn("999px", cleaned)
        self.assertIn('href="upi://pay?pa=sdesai216-1@okaxis"', cleaned)
        self.assertIn('<span style="color: #047857; font-size: 18px">Green Note</span>', cleaned)

        # Empty markup becomes None
        self.assertIsNone(sanitize_rich_html("<p><br></p>"))

    def test_02_legacy_plain_text_renders_as_clean_escaped_bullet_list(self):
        """Plain multi-line descriptions render safely as <ul><li>...</li></ul>."""
        legacy = "- Dates: 18th Dec 2026\n• Fees: 600 /-\n<script>bad()</script>"
        rendered = render_rich_description_html(legacy)
        self.assertTrue(rendered.startswith("<ul>"))
        self.assertIn("<li>Dates: 18th Dec 2026</li>", rendered)
        self.assertIn("<li>Fees: 600 /-</li>", rendered)
        self.assertNotIn("<script>", rendered)
        self.assertIn("&lt;script&gt;", rendered)

    def test_03_inline_rich_editor_renders_and_updates_overview_and_register(self):
        """Overview renders inline toolbar; saving formatted HTML displays identically on Overview & Register."""
        owner = self._create_user("rte_owner", "rte_owner@test.com", role="admin")
        other = self._create_user("rte_other", "rte_other@test.com", role="admin")
        tourn = Tournament(
            name="Rich Editor Open 2026",
            url_slug="rich-editor-open-2026",
            user_id=owner.id,
            creator_name="Navarang Sports Academy",
            game_info="Tennis",
            description="- Dates: 18 Dec\n- Fees: 600",
            status="registration",
            registration_status="OPEN",
            has_categories=True,
        )
        db.session.add(tourn)
        db.session.flush()
        db.session.add(
            Category(
                tournament_id=tourn.id,
                name="Open Singles",
                gender="Male",
                age_category="Open",
                format="single_elimination",
                registration_status="OPEN",
                is_registration_open=True,
            )
        )
        db.session.commit()

        # Non-owner is blocked from editing description
        self._login("rte_other")
        res_403 = self.client.post(
            f"/t/{tourn.url_slug}/edit-description",
            data={"description": "<p>Hacked</p>"},
        )
        self.assertEqual(res_403.status_code, 403)

        # Owner sees inline rich text editor toolbar controls on /t/<slug>
        self._login("rte_owner")
        view_html = self.client.get(f"/t/{tourn.url_slug}").get_data(as_text=True)
        self.assertIn("Edit Description", view_html)
        self.assertIn("tp-rte-toolbar", view_html)
        self.assertIn("tpRteFontSize", view_html)
        self.assertIn("tpRteHandleKeydown", view_html)
        self.assertIn("Bold (Ctrl+B / Cmd+B)", view_html)
        self.assertIn("insertUnorderedList", view_html)
        self.assertIn("insertOrderedList", view_html)
        self.assertIn("justifyCenter", view_html)
        self.assertIn("openTpRteLinkModal", view_html)

        # Save rich HTML via inline edit-description endpoint
        rich_payload = (
            "<h3>Tournament Schedule</h3><ul><li><strong>Dates:</strong> 18th Dec 2026</li>"
            '<li><a href="upi://pay?pa=sdesai216-1@okaxis">Pay UPI ID</a></li></ul>'
            "<script>evil()</script>"
        )
        res_save = self.client.post(
            f"/t/{tourn.url_slug}/edit-description",
            data={"description": rich_payload, "next": f"/t/{tourn.url_slug}"},
            follow_redirects=True,
        )
        self.assertEqual(res_save.status_code, 200)
        saved_view_html = res_save.get_data(as_text=True)
        self.assertIn("<h3>Tournament Schedule</h3>", saved_view_html)
        self.assertIn('href="upi://pay?pa=sdesai216-1@okaxis"', saved_view_html)
        self.assertNotIn("<script>evil()</script>", saved_view_html)

        # Registration page renders the exact same rich description
        reg_html = self.client.get(f"/t/{tourn.url_slug}/register").get_data(as_text=True)
        self.assertIn("<h3>Tournament Schedule</h3>", reg_html)
        self.assertIn('href="upi://pay?pa=sdesai216-1@okaxis"', reg_html)


if __name__ == "__main__":
    unittest.main()
