import os
import tempfile
import unittest

from app import create_app
from app.domain.models import Category, Match, Participant, Tournament, User, db
from app.services.tennis_logic import validate_and_format_score


class TraditionalSetsScoringTestCase(unittest.TestCase):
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

    def tearDown(self):
        db.session.remove()

    def test_standard_set_5_5_diff_of_2_and_7pt_tiebreak_at_6_6(self):
        # 6-5 must be rejected (5-5 enforces difference of 2)
        with self.assertRaises(ValueError):
            validate_and_format_score(
                1, 1, 2, 3, 6,
                {"set1_p1": "6", "set1_p2": "5", "set2_p1": "6", "set2_p2": "4"},
                scoring_format="traditional_sets",
            )

        # 7-5 is valid
        s1, s2 = validate_and_format_score(
            1, 1, 2, 3, 6,
            {"set1_p1": "7", "set1_p2": "5", "set2_p1": "6", "set2_p2": "4"},
            scoring_format="traditional_sets",
        )
        self.assertEqual(s1, "7-5, 6-4")

        # 6-6 without tiebreak points is rejected
        with self.assertRaises(ValueError):
            validate_and_format_score(
                1, 1, 2, 3, 6,
                {"set1_p1": "6", "set1_p2": "6", "set2_p1": "6", "set2_p2": "4"},
                scoring_format="traditional_sets",
            )

        # 6-6 in tiebreak with 7-6 (must win by 2) is rejected
        with self.assertRaises(ValueError):
            validate_and_format_score(
                1, 1, 2, 3, 6,
                {
                    "set1_p1": "6", "set1_p2": "6", "tb1_p1": "7", "tb1_p2": "6",
                    "set2_p1": "6", "set2_p2": "4",
                },
                scoring_format="traditional_sets",
            )

        # 6-6 with 8-6 tiebreak is valid
        s1, _ = validate_and_format_score(
            1, 1, 2, 3, 6,
            {
                "set1_p1": "6", "set1_p2": "6", "tb1_p1": "8", "tb1_p2": "6",
                "set2_p1": "6", "set2_p2": "4",
            },
            scoring_format="traditional_sets",
        )
        self.assertEqual(s1, "7-6(6), 6-4")

    def test_final_set_10pt_tiebreak_in_3_set_match(self):
        # 10-9 in deciding 3rd set must be rejected (must win by 2)
        with self.assertRaises(ValueError):
            validate_and_format_score(
                1, 1, 2, 3, 6,
                {
                    "set1_p1": "6", "set1_p2": "4",
                    "set2_p1": "4", "set2_p2": "6",
                    "set3_p1": "1", "set3_p2": "0", "tb3_p1": "10", "tb3_p2": "9",
                },
                scoring_format="traditional_sets",
            )

        # 7-5 in deciding 3rd set tiebreak must be rejected (must reach at least 10)
        with self.assertRaises(ValueError):
            validate_and_format_score(
                1, 1, 2, 3, 6,
                {
                    "set1_p1": "6", "set1_p2": "4",
                    "set2_p1": "4", "set2_p2": "6",
                    "set3_p1": "6", "set3_p2": "6", "tb3_p1": "7", "tb3_p2": "5",
                },
                scoring_format="traditional_sets",
            )

        # 12-10 super tiebreak in 3rd set is valid
        s1, s2 = validate_and_format_score(
            1, 1, 2, 3, 6,
            {
                "set1_p1": "6", "set1_p2": "4",
                "set2_p1": "4", "set2_p2": "6",
                "set3_p1": "1", "set3_p2": "0", "tb3_p1": "12", "tb3_p2": "10",
            },
            scoring_format="traditional_sets",
        )
        self.assertEqual(s1, "6-4, 4-6, 12-10")
        self.assertEqual(s2, "4-6, 6-4, 10-12")

    def test_save_traditional_sets_in_category_settings(self):
        Category.query.delete()
        Tournament.query.delete()
        User.query.delete()
        db.session.commit()

        admin = User(
            username="trad_dir",
            email="traddir@example.com",
            role="admin",
            full_name="Trad Director",
            account_status="ACTIVE", is_email_verified=True)
        admin.set_password("SecurePass123!")
        db.session.add(admin)
        db.session.flush()

        tourn = Tournament(user_id=admin.id, name="Trad Cup", url_slug="trad-cup", status="registration")
        db.session.add(tourn)
        db.session.flush()

        cat = Category(tournament_id=tourn.id, name="Men's Open", format="single_elimination", status="setup")
        db.session.add(cat)
        db.session.commit()

        client = self.app.test_client()
        client.post("/login", data={"username": "trad_dir", "password": "SecurePass123!"}, follow_redirects=True)

        resp = client.post(
            f"/tournaments/{tourn.url_slug}/categories/{cat.id}/manage",
            data={
                "action": "update_settings",
                "name": "Men's Open",
                "gender": "Mens",
                "age_category": "Open",
                "format": "single_elimination",
                "sub_format": "singles",
                "scoring_format": "traditional_sets",
                "num_sets": "3",
                "games_per_set": "6",
            },
            follow_redirects=False,
        )
        self.assertEqual(resp.status_code, 302)
        db.session.expire_all()
        updated = db.session.get(Category, cat.id)
        self.assertEqual(updated.scoring_format, "traditional_sets")
        self.assertEqual(updated.num_sets, 3)
        self.assertEqual(updated.games_per_set, 6)
        self.assertEqual(updated.tiebreak_at, 6)
        self.assertEqual(updated.tiebreak_points, 7)

    def test_games_format_triggers_7pt_tiebreak_at_5_5_for_6_games(self):
        # 5-5 with 7-5 tiebreak promotes to 6-5(5)
        s1, s2 = validate_and_format_score(
            1, 1, 2, 1, 6,
            {"set1_p1": "5", "set1_p2": "5", "tb1_p1": "7", "tb1_p2": "5"},
            scoring_format="games",
        )
        self.assertEqual(s1, "6-5(5)")
        self.assertEqual(s2, "5-6(5)")

        # 6-5 without tiebreak points is rejected
        with self.assertRaises(ValueError):
            validate_and_format_score(
                1, 1, 2, 1, 6,
                {"set1_p1": "6", "set1_p2": "5"},
                scoring_format="games",
            )

        # 6-6 in tiebreak must win by 2
        with self.assertRaises(ValueError):
            validate_and_format_score(
                1, 1, 2, 1, 6,
                {"set1_p1": "5", "set1_p2": "5", "tb1_p1": "7", "tb1_p2": "6"},
                scoring_format="games",
            )

    def test_bracket_renders_tiebreak_score_superscript(self):
        Match.query.delete()
        Participant.query.delete()
        Category.query.delete()
        Tournament.query.delete()
        User.query.delete()
        db.session.commit()

        admin = User(
            username="tb_host",
            email="tbhost@example.com",
            role="admin",
            full_name="TB Host",
            account_status="ACTIVE", is_email_verified=True)
        admin.set_password("SecurePass123!")
        db.session.add(admin)
        db.session.flush()

        tourn = Tournament(user_id=admin.id, name="TB Bracket Cup", url_slug="tb-bracket-cup", status="in_progress")
        db.session.add(tourn)
        db.session.flush()

        cat = Category(
            tournament_id=tourn.id,
            name="Singles",
            format="single_elimination",
            scoring_format="traditional_sets",
            num_sets=1,
            games_per_set=6,
            status="in_progress",
            draw_published=True,
        )
        db.session.add(cat)
        db.session.flush()

        p1 = Participant(tournament_id=tourn.id, category_id=cat.id, name="Alice")
        p2 = Participant(tournament_id=tourn.id, category_id=cat.id, name="Bob")
        db.session.add_all([p1, p2])
        db.session.flush()

        match = Match(
            tournament_id=tourn.id,
            category_id=cat.id,
            match_type="knockout",
            round=1,
            match_number=1,
            participant1_id=p1.id,
            participant2_id=p2.id,
            winner_id=p1.id,
            score1="7-6(5)",
            score2="6-7(5)",
            status="completed",
        )
        db.session.add(match)
        db.session.commit()

        client = self.app.test_client()
        resp = client.get(f"/tournaments/{tourn.url_slug}/categories/{cat.id}")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn(">7</sup>", html)
        self.assertIn(">5</sup>", html)

    def test_match_modal_tiebreak_trigger_and_format_options(self):
        modal_path = os.path.join(
            os.path.dirname(os.path.dirname(__file__)),
            "app",
            "web",
            "templates",
            "components",
            "match_modal.html",
        )
        with open(modal_path, encoding="utf-8") as fh:
            modal_src = fh.read()

        self.assertIn('<option value="traditional_sets">Classic Tennis Sets</option>', modal_src)
        self.assertIn("const trig = W - 1;", modal_src)
        self.assertIn("const isFinalSet10Pt = (numSets >= 3 && setNum === numSets);", modal_src)
        self.assertIn("formatSelect.value !== 'points'", modal_src)
        self.assertIn('id="tbHint{{ s }}"', modal_src)

    def test_draw_pdf_single_winner_score_box_and_full_tiebreak(self):
        from pypdf import PdfReader
        from app.services.pdf.draw_adapter import DrawExportAdapter
        from app.services.pdf.pdf_generator import DrawPdfService

        Match.query.delete()
        Participant.query.delete()
        Category.query.delete()
        Tournament.query.delete()
        User.query.delete()
        db.session.commit()

        admin = User(
            username="pdf_tb_host",
            email="pdftb@example.com",
            role="admin",
            full_name="PDF TB Host",
            account_status="ACTIVE", is_email_verified=True)
        admin.set_password("SecurePass123!")
        db.session.add(admin)
        db.session.flush()

        tourn = Tournament(
            user_id=admin.id,
            name="PDF Tiebreak Open",
            url_slug="pdf-tiebreak-open",
            status="in_progress",
        )
        db.session.add(tourn)
        db.session.flush()

        cat = Category(
            tournament_id=tourn.id,
            name="Boys U12",
            format="single_elimination",
            scoring_format="games",
            num_sets=1,
            games_per_set=6,
            status="in_progress",
            draw_published=True,
        )
        db.session.add(cat)
        db.session.flush()

        p1 = Participant(tournament_id=tourn.id, category_id=cat.id, name="Kunal")
        p2 = Participant(tournament_id=tourn.id, category_id=cat.id, name="Mahipal")
        p3 = Participant(tournament_id=tourn.id, category_id=cat.id, name="Nitya")
        p4 = Participant(tournament_id=tourn.id, category_id=cat.id, name="Sarang")
        db.session.add_all([p1, p2, p3, p4])
        db.session.flush()

        m1 = Match(
            tournament_id=tourn.id,
            category_id=cat.id,
            match_type="knockout",
            round=1,
            match_number=1,
            participant1_id=p1.id,
            participant2_id=p2.id,
            winner_id=p2.id,
            score1="0-6",
            score2="6-0",
            status="completed",
        )
        m2 = Match(
            tournament_id=tourn.id,
            category_id=cat.id,
            match_type="knockout",
            round=1,
            match_number=2,
            participant1_id=p3.id,
            participant2_id=p4.id,
            winner_id=p3.id,
            score1="6-5(5)",
            score2="5-6(5)",
            status="completed",
        )
        m3 = Match(
            tournament_id=tourn.id,
            category_id=cat.id,
            match_type="knockout",
            round=2,
            match_number=1,
            participant1_id=p2.id,
            participant2_id=p3.id,
            status="pending",
        )
        db.session.add_all([m1, m2, m3])
        db.session.commit()

        draw_data = DrawExportAdapter.adapt(tourn, cat)
        with self.app.test_request_context():
            pdf_buf = DrawPdfService.render_draw_pdf(draw_data)
        reader = PdfReader(pdf_buf)
        pdf_text = "\n".join(page.extract_text() or "" for page in reader.pages)

        self.assertIn("6-0", pdf_text)
        self.assertNotIn("0-6", pdf_text)
        self.assertIn("6-5(7-5)", pdf_text)
        self.assertNotIn("5-6(5)", pdf_text)
        self.assertNotIn("Match #", pdf_text)
        self.assertIn("The Baseline Society", pdf_text)

        # Verify Bye match card does not render a score-cell in draw_pdf.html
        from flask import render_template

        bye_match = Match(
            tournament_id=tourn.id,
            category_id=cat.id,
            match_type="knockout",
            round=1,
            match_number=3,
            participant1_id=p1.id,
            participant2_id=None,
            winner_id=p1.id,
            score1="Bye",
            score2="Bye",
            status="completed",
        )
        bye_card = DrawExportAdapter.format_match_card(bye_match, 1, 2)
        draw_data["pages"] = [
            {
                "title": "Main",
                "is_final_page": True,
                "round_headers": [{"name": "Final", "width": "100%"}],
                "grid_cells": [[{"type": "match", "rowspan": 1, "width": "100%", "data": bye_card}]],
            }
        ]
        with self.app.test_request_context():
            bye_html = render_template("export/draw_pdf.html", draw_data=draw_data)
        self.assertNotIn('class="score-cell', bye_html)
        self.assertIn('colspan="2"', bye_html)


if __name__ == "__main__":
    unittest.main()
