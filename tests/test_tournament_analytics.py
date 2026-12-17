import os
import tempfile
import unittest
from datetime import date, datetime, timedelta

from app import create_app
from app.domain.models import (
    Category,
    Match,
    Participant,
    Player,
    Registration,
    Tournament,
    TournamentExpense,
    TournamentSponsor,
    User,
    db,
)
from app.services.analytics_service import get_tournament_analytics_dashboard


class TournamentAnalyticsTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.db_fd, cls.db_path = tempfile.mkstemp(suffix=".db")
        os.close(cls.db_fd)

        class TestConfig:
            TESTING = True
            SECRET_KEY = "test-analytics-secret"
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
        Registration.query.delete()
        Participant.query.delete()
        TournamentExpense.query.delete()
        TournamentSponsor.query.delete()
        Player.query.delete()
        Category.query.delete()
        Tournament.query.delete()
        User.query.delete()
        db.session.commit()

        self.org = User(username="org1", email="org1@example.com", role="admin")
        self.org.set_password("secret123")
        db.session.add(self.org)
        db.session.flush()

        self.tournament = Tournament(
            name="Blossom Open 2026",
            url_slug="blossom-open-2026",
            user_id=self.org.id,
            status="in_progress",
            registration_status="OPEN",
            is_published=True,
            has_categories=True,
            num_courts=2,
            court_names='["Court 1", "Court 2"]',
        )
        db.session.add(self.tournament)
        db.session.flush()

        self.cat_singles = Category(
            tournament_id=self.tournament.id,
            name="Boys U-14 Singles",
            gender="Boys",
            format="single_elimination",
            entry_fee=600.0,
        )
        self.cat_doubles = Category(
            tournament_id=self.tournament.id,
            name="Men's Doubles",
            gender="Mens",
            format="single_elimination",
            entry_fee=500.0,
            max_players_per_team=2,
        )
        db.session.add_all([self.cat_singles, self.cat_doubles])
        db.session.flush()

    def _login_organizer(self):
        with self.client.session_transaction() as sess:
            sess["user_id"] = self.org.id
            sess["username"] = self.org.username
            sess["role"] = self.org.role

    def test_pnl_categories_academies_velocity_and_quality(self):
        """Verify end-to-end financial P&L, category share, academies, courts, and match quality."""
        p1_user = User(username="p1", email="p1@example.com", role="player")
        p1_user.set_password("x")
        p2_user = User(username="p2", email="p2@example.com", role="player")
        p2_user.set_password("x")
        p3_user = User(username="p3", email="p3@example.com", role="player")
        p3_user.set_password("x")
        p4_user = User(username="p4", email="p4@example.com", role="player")
        p4_user.set_password("x")
        db.session.add_all([p1_user, p2_user, p3_user, p4_user])
        db.session.flush()

        pl1 = Player(
            user_id=p1_user.id,
            name="Aarav Mehta",
            academy="Royal Tennis Academy",
            coach="Rajesh",
            address="Ahmedabad",
        )
        pl2 = Player(
            user_id=p2_user.id,
            name="Rohan Shah",
            academy="Royal Tennis Academy",
            coach="Rajesh",
            address="Ahmedabad",
        )
        pl3 = Player(
            user_id=p3_user.id,
            name="Kabir Patel",
            academy="Sunrise Club",
            address="Surat",
        )
        pl4 = Player(
            user_id=p4_user.id,
            name="Pending Player",
            academy="City Club",
            address="Vadodara",
        )
        db.session.add_all([pl1, pl2, pl3, pl4])
        db.session.flush()

        # Approved paid registrations: 1 online singles (600), 1 cash doubles (1000)
        r1 = Registration(
            tournament_id=self.tournament.id,
            category_id=self.cat_singles.id,
            user_id=p1_user.id,
            player_id=pl1.id,
            status="approved",
            payment_status="paid",
            payment_method="online",
            amount_due=600.0,
            transaction_id="UTR12345678",
        )
        r2 = Registration(
            tournament_id=self.tournament.id,
            category_id=self.cat_doubles.id,
            user_id=p2_user.id,
            player_id=pl2.id,
            partner_name="Dev Verma",
            status="approved",
            payment_status="paid",
            payment_method="cash",
            amount_due=1000.0,
            transaction_id="CASH",
        )
        # Pending registration (600) for pl4
        r3 = Registration(
            tournament_id=self.tournament.id,
            category_id=self.cat_singles.id,
            user_id=p4_user.id,
            player_id=pl4.id,
            status="pending",
            payment_status="pending",
            payment_method="online",
            amount_due=600.0,
        )
        db.session.add_all([r1, r2, r3])

        part1 = Participant(
            tournament_id=self.tournament.id,
            category_id=self.cat_singles.id,
            player_id=pl1.id,
            name="Aarav Mehta",
            seed=1,
            payment_status="paid",
            payment_method="online",
        )
        part2 = Participant(
            tournament_id=self.tournament.id,
            category_id=self.cat_singles.id,
            player_id=pl3.id,
            name="Kabir Patel",
            payment_status="free",
            payment_method="free",
        )
        part3 = Participant(
            tournament_id=self.tournament.id,
            category_id=self.cat_doubles.id,
            player_id=pl2.id,
            name="Rohan Shah / Dev Verma",
            partner_name="Dev Verma",
        )
        db.session.add_all([part1, part2, part3])
        db.session.flush()

        # Expenses (800 total) and Sponsors (2000 received, 500 pledged)
        exp = TournamentExpense(
            tournament_id=self.tournament.id,
            title="Balls & Courts",
            category="venue",
            amount=800.0,
            incurred_date=date.today(),
        )
        sp1 = TournamentSponsor(
            tournament_id=self.tournament.id,
            name="Babolat",
            tier="Equipment",
            amount=2000.0,
            status="received",
        )
        sp2 = TournamentSponsor(
            tournament_id=self.tournament.id,
            name="Apex Physio",
            tier="Medical",
            amount=500.0,
            status="pledged",
        )
        db.session.add_all([exp, sp1, sp2])

        # Matches: 1 completed nail-biter upset, 1 live match
        start = datetime(2026, 12, 1, 9, 0)
        m1 = Match(
            tournament_id=self.tournament.id,
            category_id=self.cat_singles.id,
            round=1,
            match_number=1,
            participant1_id=part1.id,
            participant2_id=part2.id,
            winner_id=part2.id,  # Unseeded upsets Seed 1
            score1="4-6, 6-3, 6-7(5)",
            status="completed",
            court_name="Court 1",
            scheduled_time=start,
            completed_at=start + timedelta(minutes=65),
        )
        m2 = Match(
            tournament_id=self.tournament.id,
            category_id=self.cat_doubles.id,
            round=1,
            match_number=1,
            participant1_id=part3.id,
            status="in_progress",
            court_name="Court 2",
            scheduled_time=start,
        )
        db.session.add_all([m1, m2])
        db.session.commit()

        data = get_tournament_analytics_dashboard(self.tournament)
        pnl = data["pnl"]
        self.assertEqual(pnl["online_revenue"], 600.0)
        self.assertEqual(pnl["cash_revenue"], 1000.0)
        self.assertEqual(pnl["player_revenue"], 1600.0)
        self.assertEqual(pnl["received_sponsors"], 2000.0)
        self.assertEqual(pnl["pledged_sponsors"], 500.0)
        self.assertEqual(pnl["total_income"], 3600.0)
        self.assertEqual(pnl["total_expenses"], 800.0)
        self.assertEqual(pnl["net_surplus"], 2800.0)
        self.assertEqual(pnl["pending_receivables"], 600.0)
        self.assertEqual(pnl["pending_count"], 1)
        self.assertTrue(pnl["breakeven_exceeded"])

        # Categories breakdown
        cats = data["categories_breakdown"]
        self.assertEqual(cats[0]["name"], "Men's Doubles")
        self.assertEqual(cats[0]["gross_revenue"], 1000.0)
        self.assertEqual(cats[1]["gross_revenue"], 600.0)

        # Academy leaderboard
        acad = data["academy_data"]
        self.assertEqual(acad["leaderboard"][0]["name"], "Royal Tennis Academy")
        self.assertEqual(acad["leaderboard"][0]["entries"], 2)

        # Velocity & Quality
        vel = data["velocity"]
        self.assertEqual(vel["completed_matches"], 1)
        self.assertEqual(vel["live_matches"], 1)
        self.assertEqual(vel["avg_duration_display"], "65 mins")

        qual = data["quality"]
        self.assertEqual(qual["nail_biter_pct"], 100.0)
        self.assertEqual(qual["upset_count"], 1)
        self.assertEqual(qual["seeding_accuracy_pct"], 0.0)
        self.assertEqual(qual["walkover_count"], 0)

    def test_controller_expense_sponsor_crud_and_exports(self):
        """Test POST routes for expense/sponsor management and CSV/PDF export downloads."""
        self._login_organizer()

        # Add expense
        res = self.client.post(
            f"/t/{self.tournament.url_slug}/manage",
            data={
                "action": "add_tournament_expense",
                "title": "Wilson Tennis Balls",
                "category": "balls",
                "amount": "3500",
                "payment_method": "upi",
                "reference_number": "INV-901",
            },
            follow_redirects=False,
        )
        self.assertEqual(res.status_code, 302)
        exp = TournamentExpense.query.filter_by(tournament_id=self.tournament.id).first()
        self.assertIsNotNone(exp)
        self.assertEqual(exp.amount, 3500.0)

        # Add sponsor (pledged)
        res = self.client.post(
            f"/t/{self.tournament.url_slug}/manage",
            data={
                "action": "add_tournament_sponsor",
                "name": "Yonex India",
                "tier": "Title Sponsor",
                "amount": "25000",
                "status": "pledged",
                "deliverables": "Main Banner",
            },
            follow_redirects=False,
        )
        self.assertEqual(res.status_code, 302)
        sp = TournamentSponsor.query.filter_by(tournament_id=self.tournament.id).first()
        self.assertIsNotNone(sp)
        self.assertEqual(sp.status, "pledged")

        # Toggle sponsor status pledged -> received
        res = self.client.post(
            f"/t/{self.tournament.url_slug}/manage",
            data={"action": "toggle_sponsor_status", "sponsor_id": sp.id},
            follow_redirects=False,
        )
        self.assertEqual(res.status_code, 302)
        db.session.refresh(sp)
        self.assertEqual(sp.status, "received")

        # Manage page renders Analytics & Finances tab
        res = self.client.get(f"/t/{self.tournament.url_slug}/manage")
        self.assertEqual(res.status_code, 200)
        html = res.get_data(as_text=True)
        self.assertIn("Analytics &amp; Finances", html)
        self.assertIn("Wilson Tennis Balls", html)
        self.assertIn("Yonex India", html)

        # Export Financial Ledger CSV
        csv_res = self.client.get(f"/t/{self.tournament.url_slug}/export/financial-ledger-csv")
        self.assertEqual(csv_res.status_code, 200)
        self.assertIn("text/csv", csv_res.headers.get("Content-Type", ""))
        csv_text = csv_res.get_data(as_text=True)
        self.assertIn("Wilson Tennis Balls", csv_text)
        self.assertIn("Yonex India", csv_text)
        self.assertIn("-3500.00", csv_text)
        self.assertIn("25000.00", csv_text)

        # Export Executive Financial PDF
        pdf_res = self.client.get(f"/t/{self.tournament.url_slug}/export/financial-report")
        self.assertEqual(pdf_res.status_code, 200)
        self.assertEqual(pdf_res.headers.get("Content-Type"), "application/pdf")
        self.assertTrue(pdf_res.data.startswith(b"%PDF"))

        # Delete expense & sponsor
        self.client.post(
            f"/t/{self.tournament.url_slug}/manage",
            data={"action": "delete_tournament_expense", "expense_id": exp.id},
        )
        self.client.post(
            f"/t/{self.tournament.url_slug}/manage",
            data={"action": "delete_tournament_sponsor", "sponsor_id": sp.id},
        )
        self.assertEqual(TournamentExpense.query.count(), 0)
        self.assertEqual(TournamentSponsor.query.count(), 0)

    def test_cash_paid_and_payment_pending_breakdown(self):
        """Verify approved cash-pending registrations and manual cash-pending participants are included in Payment Pending."""
        p_cash_paid = Player(name="Cash Paid", gender="Male", age_category="Open")
        p_cash_app_pend = Player(name="Cash Approved Pending", gender="Male", age_category="Open")
        p_cash_manual_pend = Player(name="Cash Manual Pending", gender="Male", age_category="Open")
        p_reg_pend = Player(name="Online Awaiting Approval", gender="Male", age_category="Open")
        db.session.add_all([p_cash_paid, p_cash_app_pend, p_cash_manual_pend, p_reg_pend])
        db.session.flush()

        # 1. Approved + Cash Paid (₹600)
        db.session.add(
            Registration(
                tournament_id=self.tournament.id,
                category_id=self.cat_singles.id,
                user_id=self.org.id,
                player_id=p_cash_paid.id,
                status="approved",
                payment_status="paid",
                payment_method="cash",
                amount_due=600.0,
            )
        )
        # 2. Approved + Cash Pending (₹600)
        db.session.add(
            Registration(
                tournament_id=self.tournament.id,
                category_id=self.cat_singles.id,
                user_id=self.org.id,
                player_id=p_cash_app_pend.id,
                status="approved",
                payment_status="pending",
                payment_method="cash",
                amount_due=600.0,
            )
        )
        # 3. Pending Registration (Online ₹600)
        db.session.add(
            Registration(
                tournament_id=self.tournament.id,
                category_id=self.cat_singles.id,
                user_id=self.org.id,
                player_id=p_reg_pend.id,
                status="pending",
                payment_status="pending",
                payment_method="online",
                amount_due=600.0,
            )
        )
        # 4. Manual Participant with Cash Pending (₹600, no Registration row)
        db.session.add(
            Participant(
                tournament_id=self.tournament.id,
                category_id=self.cat_singles.id,
                player_id=p_cash_manual_pend.id,
                name="Cash Manual Pending",
                payment_status="pending",
                payment_method="cash",
            )
        )
        db.session.commit()

        data = get_tournament_analytics_dashboard(self.tournament)
        pnl = data["pnl"]
        self.assertEqual(pnl["cash_revenue"], 600.0)
        self.assertEqual(pnl["cash_paid_count"], 1)
        self.assertEqual(pnl["pending_receivables"], 1800.0)
        self.assertEqual(pnl["cash_pending_receivables"], 1200.0)
        self.assertEqual(pnl["cash_pending_count"], 2)
        self.assertEqual(pnl["approval_pending_count"], 1)
        self.assertEqual(pnl["pending_count"], 3)

        self._login_organizer()
        res = self.client.get(f"/tournaments/{self.tournament.url_slug}/manage")
        self.assertEqual(res.status_code, 200)
        html = res.get_data(as_text=True)
        self.assertIn("Cash Amount Paid", html)
        self.assertIn("Payment Pending", html)
        self.assertIn("1 cash paid", html)
        self.assertIn("₹1,200 Cash Pending (2)", html)
