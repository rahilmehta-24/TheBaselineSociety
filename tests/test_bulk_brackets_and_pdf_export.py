import io
import os
import tempfile
import unittest
from datetime import date

from pypdf import PdfReader

from app import create_app
from app.domain.models import Category, Match, Participant, Tournament, User, db


class BulkBracketsAndPdfExportTestCase(unittest.TestCase):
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
            username="admin_bulk_pdf",
            email="admin_bulk_pdf@example.com",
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

    def test_bulk_generate_selected_brackets_and_export_pdfs(self):
        self._login_admin()
        t = Tournament(
            user_id=self.admin.id,
            name="Bulk Export Open",
            url_slug="bulk-export-open",
            status="in_progress",
            start_date=date(2026, 12, 20),
            end_date=date(2026, 12, 21),
        )
        db.session.add(t)
        db.session.flush()

        cat1 = Category(
            tournament_id=t.id,
            name="Mens Singles",
            format="single_elimination",
            status="setup",
        )
        cat2 = Category(
            tournament_id=t.id,
            name="Womens Round Robin",
            format="round_robin",
            status="setup",
        )
        cat3 = Category(
            tournament_id=t.id,
            name="Boys Singles",
            format="single_elimination",
            status="setup",
        )
        db.session.add_all([cat1, cat2, cat3])
        db.session.flush()

        for c in (cat1, cat2, cat3):
            for i in range(1, 5):
                db.session.add(
                    Participant(tournament_id=t.id, category_id=c.id, name=f"{c.name} P{i}")
                )
        db.session.commit()

        # 1. Generate selected brackets (cat1 & cat2 only, leaving cat3 in setup)
        resp_gen = self.client.post(
            f"/tournaments/{t.url_slug}/manage",
            data={
                "action": "generate_selected_brackets",
                "category_ids": [str(cat1.id), str(cat2.id)],
            },
            follow_redirects=False,
        )
        self.assertEqual(resp_gen.status_code, 302)
        db.session.refresh(cat1)
        db.session.refresh(cat2)
        db.session.refresh(cat3)
        self.assertEqual(cat1.status, "in_progress")
        self.assertEqual(cat2.status, "in_progress")
        self.assertEqual(cat3.status, "setup")

        # 1b. Sidebar shows 1/3 bracket is not generated while cat3 is still in setup
        resp_partial = self.client.get(f"/tournaments/{t.url_slug}/manage")
        self.assertEqual(resp_partial.status_code, 200)
        self.assertIn(b"1/3 bracket is not generated", resp_partial.data)

        # 1c. Generate remaining bracket -> shows All brackets are LIVE and published
        self.client.post(
            f"/tournaments/{t.url_slug}/manage",
            data={"action": "generate_selected_brackets", "category_ids": [str(cat3.id)]},
            follow_redirects=False,
        )
        resp_all_live = self.client.get(f"/tournaments/{t.url_slug}/manage")
        self.assertEqual(resp_all_live.status_code, 200)
        self.assertIn(b"All brackets are LIVE and published", resp_all_live.data)

        # 2. Export single selected bracket PDF
        resp_one = self.client.post(
            f"/tournaments/{t.url_slug}/export_all_draws_pdf",
            data={"category_ids": [str(cat1.id)]},
        )
        self.assertEqual(resp_one.status_code, 200)
        self.assertEqual(resp_one.mimetype, "application/pdf")
        reader_one = PdfReader(io.BytesIO(resp_one.data))
        self.assertGreaterEqual(len(reader_one.pages), 1)

        # 3. Export all started brackets combined into one PDF
        resp_all = self.client.post(
            f"/tournaments/{t.url_slug}/export_all_draws_pdf",
            data={"category_ids": [str(cat1.id), str(cat2.id)]},
        )
        self.assertEqual(resp_all.status_code, 200)
        self.assertEqual(resp_all.mimetype, "application/pdf")
        reader_all = PdfReader(io.BytesIO(resp_all.data))
        self.assertGreaterEqual(len(reader_all.pages), 2)
