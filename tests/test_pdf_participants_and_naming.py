"""Tests for Participants Roster PDF layout fixes and standardized PDF download filenames."""

import os
import tempfile
import unittest
from datetime import date

from app import create_app
from app.domain.models import Category, Participant, Tournament, User, db
from app.services.pdf.participants_adapter import ParticipantsExportAdapter
from app.services.pdf.pdf_generator import DrawPdfService
from app.web.controllers.export import _build_pdf_filename


class PdfParticipantsAndNamingTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.db_fd, cls.db_path = tempfile.mkstemp(suffix=".db")
        os.close(cls.db_fd)

        class TestConfig:
            TESTING = True
            SECRET_KEY = "test-secret-key"
            JWT_SECRET_KEY = "jwt-test-secret"
            SQLALCHEMY_DATABASE_URI = f"sqlite:///{cls.db_path}"
            SQLALCHEMY_TRACK_MODIFICATIONS = False
            WTF_CSRF_ENABLED = False
            UPLOAD_FOLDER = tempfile.mkdtemp()

        cls.app = create_app(TestConfig)
        cls.app_context = cls.app.app_context()
        cls.app_context.push()
        db.create_all()

        cls.admin = User(username="pdf_admin", email="pdf_admin@test.com", role="admin")
        cls.admin.set_password("pass123")
        db.session.add(cls.admin)
        db.session.commit()

        cls.tournament = Tournament(
            name="The Blossom Cup - December 2026",
            url_slug="blossom-cup-dec-2026",
            start_date=date(2026, 12, 18),
            end_date=date(2026, 12, 21),
            status="registration",
            registration_status="OPEN",
            has_categories=True,
            user_id=cls.admin.id,
        )
        db.session.add(cls.tournament)
        db.session.commit()

        # Create 14 categories (15 metric boxes total including Total Participants)
        cls.categories = []
        long_names = [
            "Men's Singles",
            "UNDER 8 FEEDING POINT (MINI COURT) - Girls and Boys Mix - Round Robin",
            "UNDER 10 FEEDING POINT (FULL COURT) - Girls and Boys Mix - Round Robin",
            "UNDER 12 FEEDING POINT (FULL COURT) - Girls and Boys Mix - Round Robin",
            "BOYS UNDER 10 with SERVE - Knock Out",
            "GIRLS UNDER 10 with SERVE - Knock Out",
            "BOYS UNDER 12 with SERVE - Knock Out",
            "GIRLS UNDER 12 with SERVE - Knock Out",
            "BOYS UNDER 14 with SERVE - Knock Out",
            "GIRLS UNDER 14 with SERVE - Knock Out",
            "BOYS UNDER 18 with SERVE - Knock Out",
            "GIRLS UNDER 18 with SERVE - Knock Out",
            "Men's DOUBLES - Knock Out",
            "Surprise Doubles - Team Game",
        ]
        for idx, nm in enumerate(long_names):
            c = Category(
                tournament_id=cls.tournament.id,
                name=nm,
                format="round_robin" if "Round Robin" in nm else "single_elimination",
                entry_fee=600.0 if idx != 12 else 500.0,
                gender="Open",
                age_category="Open",
            )
            db.session.add(c)
            cls.categories.append(c)
        db.session.commit()

        # Enroll a player in two long-named categories
        for c in (cls.categories[2], cls.categories[5]):
            p = Participant(
                tournament_id=cls.tournament.id,
                category_id=c.id,
                name="Hetvi Mehta",
                gender="Female",
                mobile="9924143836",
                email="saketmehta@gmail.com",
                payment_method="online",
            )
            db.session.add(p)
        db.session.commit()

    @classmethod
    def tearDownClass(cls):
        db.session.remove()
        db.drop_all()
        cls.app_context.pop()
        if os.path.exists(cls.db_path):
            os.unlink(cls.db_path)

    def test_01_standardized_pdf_filenames(self):
        t_name = "The Blossom Cup - December 2026"
        self.assertEqual(
            _build_pdf_filename(t_name, "Men's Singles", "Draw"),
            "The-Blossom-Cup-December-2026-Men-s-Singles-Draw.pdf",
        )
        self.assertEqual(
            _build_pdf_filename(t_name, "Order-of-Play", "Full", "", ""),
            "The-Blossom-Cup-December-2026-Order-of-Play-Full.pdf",
        )
        self.assertEqual(
            _build_pdf_filename(t_name, "Order-of-Play", "20261218", "Court 1", "Day"),
            "The-Blossom-Cup-December-2026-Order-of-Play-20261218-Court-1-Day.pdf",
        )
        self.assertEqual(
            _build_pdf_filename(t_name, "Participants-Roster"),
            "The-Blossom-Cup-December-2026-Participants-Roster.pdf",
        )
        self.assertEqual(
            _build_pdf_filename(t_name, "Financial-Report"),
            "The-Blossom-Cup-December-2026-Financial-Report.pdf",
        )

    def test_02_participants_adapter_currency_and_pdf_render(self):
        data = ParticipantsExportAdapter.adapt(self.tournament)
        self.assertEqual(len(data["metric_boxes"]), 15)
        for cat in data["categories"]:
            self.assertNotIn("₹", cat["entry_fee_display"])
            self.assertTrue(
                cat["entry_fee_display"].startswith("Rs. ") or cat["entry_fee_display"] == "Free"
            )

        with self.app.test_request_context():
            from flask import render_template

            html = render_template("export/participants_pdf.html", participants_data=data)
            self.assertIn('<div class="cat-tag"', html)
            self.assertNotIn('<span class="cat-tag"', html)
            pdf_buf = DrawPdfService.render_participants_pdf(data)
            pdf_bytes = pdf_buf.getvalue()
        self.assertTrue(pdf_bytes.startswith(b"%PDF"))
        self.assertGreater(len(pdf_bytes), 2000)


if __name__ == "__main__":
    unittest.main()
