import unittest
import os
import tempfile
from datetime import date
from app import create_app
from app.domain.models import db, User, Tournament, Category, Participant, Player, Registration


class AdminApprovalBoxTestCase(unittest.TestCase):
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
        Registration.query.delete()
        Participant.query.delete()
        Player.query.delete()
        Category.query.delete()
        Tournament.query.delete()
        User.query.delete()
        db.session.commit()

        # Create admin user with completed profile
        self.admin = User(
            username="admin_tester",
            email="admin_tester@example.com",
            role="admin",
            profile_completed=True,
            completion_percentage=100,
        )
        self.admin.set_password("pass123")
        db.session.add(self.admin)
        db.session.flush()

        self.admin_player = Player(
            user_id=self.admin.id,
            name="Admin Tester",
            email="admin_tester@example.com",
            gender="Male",
            age_category="Open",
            contact_number="9876543299",
            profile_status="complete",
        )
        db.session.add(self.admin_player)
        db.session.commit()

        # Create tournament
        self.tournament = Tournament(
            name="Summer Tennis Championship",
            url_slug="summer-tennis-championship",
            user_id=self.admin.id,
            status="setup",
            start_date=date(2026, 6, 1),
            end_date=date(2026, 6, 5),
            tournament_type="open",
        )
        db.session.add(self.tournament)
        db.session.commit()

        # Create category
        self.category = Category(
            tournament_id=self.tournament.id,
            name="Men's Singles",
            format="knockout",
            entry_fee=500.0,
            gender="Male",
            age_category="Open",
        )
        db.session.add(self.category)
        db.session.commit()

        # Log in client as admin
        self._login()

    def _login(self):
        with self.client.session_transaction() as sess:
            sess["_user_id"] = str(self.admin.id)
            sess["user_id"] = self.admin.id
            sess["role"] = "admin"

    def tearDown(self):
        db.session.rollback()

    def test_01_approve_registration_online(self):
        """Admin approves registration with Online payment method and transaction ID"""
        player = Player(
            name="Rohan Bopanna",
            contact_number="9876543210",
            email="rohan@example.com",
            gender="Male",
            age_category="Open",
            dob=date(1995, 1, 1),
        )
        db.session.add(player)
        db.session.commit()

        reg = Registration(
            tournament_id=self.tournament.id,
            category_id=self.category.id,
            user_id=self.admin.id,
            player_id=player.id,
            status="pending",
            amount_due=500.0,
            transaction_id="UPI987654321012",
            payment_status="pending",
            payment_method="online",
        )
        db.session.add(reg)
        db.session.commit()

        # Post approval via Online
        resp = self.client.post(
            f"/t/{self.tournament.url_slug}/manage",
            data={
                "action": "approve_registration",
                "registration_id": reg.id,
                "payment_method": "online",
                "transaction_id": "VERIFIED_UPI_12345",
            },
            follow_redirects=False,
        )
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(resp.headers["Location"].endswith("#players"))

        # Verify DB records
        updated_reg = db.session.get(Registration, reg.id)
        self.assertEqual(updated_reg.status, "approved")
        self.assertEqual(updated_reg.payment_status, "paid")
        self.assertEqual(updated_reg.payment_method, "online")
        self.assertEqual(updated_reg.transaction_id, "VERIFIED_UPI_12345")

        participant = Participant.query.filter_by(
            tournament_id=self.tournament.id, player_id=player.id
        ).first()
        self.assertIsNotNone(participant)
        self.assertEqual(participant.payment_method, "online")
        self.assertEqual(participant.payment_status, "paid")
        self.assertEqual(participant.mobile, "9876543210")
        self.assertEqual(participant.email, "rohan@example.com")

    def test_02_approve_entry_vs_cash_received_and_mark_paid(self):
        """Admin has two approval options: Approve Entry (cash pending) and Cash Received (cash paid)"""
        p1 = Player(
            name="Sania Mirza",
            contact_number="9123456780",
            email="sania@example.com",
            gender="Female",
            age_category="Open",
            dob=date(1996, 5, 15),
        )
        p2 = Player(
            name="Ankita Raina",
            contact_number="9123456781",
            email="ankita@example.com",
            gender="Female",
            age_category="Open",
            dob=date(1993, 1, 11),
        )
        db.session.add_all([p1, p2])
        db.session.commit()

        reg1 = Registration(
            tournament_id=self.tournament.id,
            category_id=self.category.id,
            user_id=self.admin.id,
            player_id=p1.id,
            status="pending",
            amount_due=500.0,
            transaction_id=None,
            payment_method="cash",
            payment_status="pending",
        )
        reg2 = Registration(
            tournament_id=self.tournament.id,
            category_id=self.category.id,
            user_id=self.admin.id,
            player_id=p2.id,
            status="pending",
            amount_due=500.0,
            transaction_id=None,
            payment_method="cash",
            payment_status="pending",
        )
        db.session.add_all([reg1, reg2])
        db.session.commit()

        # 1. Approve Entry (cash remains pending until collected at desk)
        resp1 = self.client.post(
            f"/t/{self.tournament.url_slug}/manage",
            data={
                "action": "approve_registration",
                "registration_id": reg1.id,
                "payment_method": "cash",
                "approval_mode": "approve_entry",
            },
            follow_redirects=False,
        )
        self.assertEqual(resp1.status_code, 302)
        self.assertTrue(resp1.headers["Location"].endswith("#players"))

        updated_reg1 = db.session.get(Registration, reg1.id)
        part1 = Participant.query.filter_by(
            tournament_id=self.tournament.id, player_id=p1.id
        ).first()
        self.assertEqual(updated_reg1.status, "approved")
        self.assertEqual(updated_reg1.payment_method, "cash")
        self.assertEqual(updated_reg1.payment_status, "pending")
        self.assertIsNotNone(part1)
        self.assertEqual(part1.payment_method, "cash")
        self.assertEqual(part1.payment_status, "pending")

        # 2. Mark Cash Received later from Enrolled Players
        resp_mark = self.client.post(
            f"/t/{self.tournament.url_slug}/manage",
            data={"action": "mark_cash_received", "participant_id": part1.id},
            follow_redirects=False,
        )
        self.assertEqual(resp_mark.status_code, 302)
        db.session.refresh(updated_reg1)
        db.session.refresh(part1)
        self.assertEqual(updated_reg1.payment_status, "paid")
        self.assertEqual(part1.payment_status, "paid")

        # 3. Direct Cash Received approval option
        resp2 = self.client.post(
            f"/t/{self.tournament.url_slug}/manage",
            data={
                "action": "approve_registration",
                "registration_id": reg2.id,
                "approval_mode": "cash_received",
            },
            follow_redirects=False,
        )
        self.assertEqual(resp2.status_code, 302)
        updated_reg2 = db.session.get(Registration, reg2.id)
        part2 = Participant.query.filter_by(
            tournament_id=self.tournament.id, player_id=p2.id
        ).first()
        self.assertEqual(updated_reg2.status, "approved")
        self.assertEqual(updated_reg2.payment_method, "cash")
        self.assertEqual(updated_reg2.payment_status, "paid")
        self.assertEqual(part2.payment_method, "cash")
        self.assertEqual(part2.payment_status, "paid")

    def test_03_manage_page_renders_approval_modal_and_payment_badges(self):
        """Manage page includes the approval modal elements and data attributes"""
        player = Player(
            name="Leander Paes",
            contact_number="9988776655",
            gender="Male",
            age_category="Open",
        )
        db.session.add(player)
        db.session.commit()

        reg = Registration(
            tournament_id=self.tournament.id,
            category_id=self.category.id,
            user_id=self.admin.id,
            player_id=player.id,
            status="pending",
            amount_due=500.0,
            transaction_id="UTR9988776655",
            payment_status="pending",
        )
        db.session.add(reg)
        db.session.commit()

        # Create an existing enrolled player with cash payment
        existing_p = Participant(
            tournament_id=self.tournament.id,
            category_id=self.category.id,
            name="Mahesh Bhupathi",
            payment_method="cash",
            payment_status="paid",
        )
        db.session.add(existing_p)
        db.session.commit()

        resp = self.client.get(f"/t/{self.tournament.url_slug}/manage")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)

        # Check modal existence (online + cash + two-option approval buttons)
        self.assertIn('id="approveRegistrationModal"', html)
        self.assertIn("modalPayMethodOnline", html)
        self.assertIn("modalPayMethodCash", html)
        self.assertIn("modalConfirmApproveBtn", html)
        self.assertIn("modalCashReceivedBtn", html)
        self.assertIn("open-approval-modal-btn", html)
        self.assertIn("UTR9988776655", html)
        # Check legacy enrolled player cash badge still renders read-only
        self.assertIn("💵 Cash", html)

    def test_04_add_late_player_with_payment_method(self):
        """Admin adds late player with selected payment method"""
        resp = self.client.post(
            f"/t/{self.tournament.url_slug}/manage",
            data={
                "action": "add_participant",
                "participant_name": "Somdev Devvarman",
                "participant_dob": "1997-02-16",
                "participant_mobile": "9876501234",
                "participant_gender": "Male",
                "participant_academy_choice": "independent",
                "category_id": self.category.id,
                "payment_method": "online",
            },
            follow_redirects=False,
        )
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(resp.headers["Location"].endswith("#players"))

        participant = Participant.query.filter_by(
            tournament_id=self.tournament.id, name="SOMDEV DEVVARMAN"
        ).first()
        self.assertIsNotNone(participant)
        self.assertEqual(participant.payment_method, "online")
        self.assertEqual(participant.payment_status, "paid")

    def test_05_manage_page_renders_switch_dashboard_tab_and_tab_buttons(self):
        """Dashboard page contains working switchDashboardTab script and tab buttons"""
        resp = self.client.get(f"/t/{self.tournament.url_slug}/manage")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)

        # Tab buttons
        self.assertIn('id="tabBtnCategories"', html)
        self.assertIn('id="tabBtnSchedule"', html)
        self.assertIn('id="tabBtnPlayers"', html)
        self.assertIn('id="tabBtnSettings"', html)

        # Tab contents
        self.assertIn('id="tabContentCategories"', html)
        self.assertIn('id="tabContentSchedule"', html)
        self.assertIn('id="tabContentPlayers"', html)
        self.assertIn('id="tabContentSettings"', html)

        # Global switchDashboardTab definition
        self.assertIn("function switchDashboardTab(tabName)", html)
        self.assertIn("switchDashboardTab('categories')", html)

    def test_06_public_registration_renders_online_and_cash_options(self):
        """Public registration page renders both Online (with QR) and Cash on Arrival options"""
        self._login()
        self.tournament.status = "registration"
        self.tournament.payment_upi_id = "tourney@okhdfcbank"
        db.session.commit()

        resp = self.client.get(f"/t/{self.tournament.url_slug}/register")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)

        self.assertIn("playerPayMethodOnlineLabel", html)
        self.assertIn('id="online_payment_section"', html)
        self.assertIn("playerPayMethodCashLabel", html)
        self.assertIn('id="playerPayMethodCash"', html)

        # Without payment_upi_id, Cash option remains available alongside UPI notice
        self.tournament.payment_upi_id = None
        db.session.commit()
        resp_no_upi = self.client.get(f"/t/{self.tournament.url_slug}/register")
        self.assertEqual(resp_no_upi.status_code, 200)
        html_no_upi = resp_no_upi.get_data(as_text=True)
        self.assertIn('id="upi_not_configured_notice"', html_no_upi)
        self.assertIn("playerPayMethodCashLabel", html_no_upi)

    def test_07_public_registration_submit_online_with_utr(self):
        """Public user registers choosing Online payment and providing valid UTR"""
        self._login()
        self.tournament.status = "registration"
        self.tournament.payment_upi_id = "tourney@okhdfcbank"
        db.session.commit()

        resp = self.client.post(
            f"/t/{self.tournament.url_slug}/register",
            data={
                "category_id": [self.category.id],
                "guest_name": "Yuki Bhambri",
                "guest_age": "30",
                "guest_mobile": "9876543211",
                "guest_gender": "Male",
                "payment_method": "online",
                "transaction_id": "UTR9876543211",
            },
            follow_redirects=False,
        )
        self.assertEqual(resp.status_code, 302)

        reg = Registration.query.filter_by(
            tournament_id=self.tournament.id, category_id=self.category.id
        ).first()
        self.assertIsNotNone(reg)
        self.assertEqual(reg.payment_method, "online")
        self.assertEqual(reg.status, "pending")
        self.assertEqual(reg.transaction_id, "UTR9876543211")

    def test_08_public_registration_allows_cash_and_blocks_invalid_online(self):
        """Paid registration accepts Cash on Arrival without UTR, while Online without UPI ID or UTR is blocked"""
        self._login()
        self.tournament.status = "registration"
        self.tournament.payment_upi_id = "tourney@okhdfcbank"
        db.session.commit()

        # 1. Submitting payment_method='cash' without UTR succeeds
        resp_cash = self.client.post(
            f"/t/{self.tournament.url_slug}/register",
            data={
                "category_id": [self.category.id],
                "guest_name": "Ramkumar Ramanathan",
                "guest_age": "29",
                "guest_mobile": "9876543212",
                "guest_gender": "Male",
                "guest_email": "ram@example.com",
                "payment_method": "cash",
            },
            follow_redirects=False,
        )
        self.assertEqual(resp_cash.status_code, 302)
        cash_reg = Registration.query.filter_by(tournament_id=self.tournament.id).first()
        self.assertIsNotNone(cash_reg)
        self.assertEqual(cash_reg.payment_method, "cash")
        self.assertEqual(cash_reg.payment_status, "pending")
        self.assertIsNone(cash_reg.transaction_id)

        # 2. Online registration when payment_upi_id is missing is blocked
        self.tournament.payment_upi_id = None
        db.session.commit()
        resp_no_upi = self.client.post(
            f"/t/{self.tournament.url_slug}/register",
            data={
                "category_id": [self.category.id],
                "guest_name": "Sumit Nagal",
                "guest_age": "27",
                "guest_mobile": "9876543213",
                "guest_gender": "Male",
                "guest_email": "sumit@example.com",
                "payment_method": "online",
                "transaction_id": "UTR9876543211",
            },
            follow_redirects=True,
        )
        self.assertEqual(resp_no_upi.status_code, 200)
        self.assertIn("Online payment is not configured", resp_no_upi.get_data(as_text=True))
        self.assertEqual(Registration.query.filter_by(tournament_id=self.tournament.id).count(), 1)

        # 3. Free category registration succeeds even when payment_upi_id is None
        free_cat = Category(
            tournament_id=self.tournament.id,
            name="Free Exhibition",
            gender="Male",
            age_category="Open",
            entry_fee=0.0,
            format="knockout",
        )
        db.session.add(free_cat)
        db.session.commit()

        resp_free = self.client.post(
            f"/t/{self.tournament.url_slug}/register",
            data={
                "category_id": [free_cat.id],
                "guest_name": "Free Player",
                "guest_age": "25",
                "guest_mobile": "9876543219",
                "guest_gender": "Male",
                "guest_email": "free@example.com",
            },
            follow_redirects=False,
        )
        self.assertEqual(resp_free.status_code, 302)
        free_reg = Registration.query.filter_by(
            tournament_id=self.tournament.id, category_id=free_cat.id
        ).first()
        self.assertIsNotNone(free_reg)
        self.assertEqual(free_reg.payment_method, "free")

    def test_09_manage_page_renders_cash_badge_for_pending_cash_registration(self):
        """Manage page shows '💵 Cash on Arrival' badge for registrations submitted via cash"""
        player = Player(
            name="Prajnesh Gunneswaran",
            contact_number="9876543213",
            gender="Male",
            age_category="Open",
        )
        db.session.add(player)
        db.session.commit()

        reg = Registration(
            tournament_id=self.tournament.id,
            category_id=self.category.id,
            user_id=self.admin.id,
            player_id=player.id,
            status="pending",
            amount_due=500.0,
            payment_method="cash",
            transaction_id="CASH / Pay at Venue",
            payment_status="pending",
        )
        db.session.add(reg)
        db.session.commit()

        resp = self.client.get(f"/t/{self.tournament.url_slug}/manage")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)

        self.assertIn("💵 Cash on Arrival", html)
        self.assertIn('data-payment-method="cash"', html)

    def test_10_create_tournament_renders_accessible_duration_tabs(self):
        """Create tournament page contains accessible quick duration tab pills and handlers"""
        resp = self.client.get("/tournaments/new")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)

        # Tablist and tabs
        self.assertIn('role="tablist"', html)
        self.assertIn('id="durationTab1"', html)
        self.assertIn('id="durationTab2"', html)
        self.assertIn('id="durationTab3"', html)
        self.assertIn('onclick="selectDurationDays(1)"', html)
        self.assertIn('onclick="selectDurationDays(2)"', html)

        # Global JS handler and turbo load listener
        self.assertIn("function selectDurationDays(days)", html)
        self.assertIn("addEventListener('turbo:load', initCreateTournamentPage)", html)

    def test_11_manage_tournament_renders_duration_presets(self):
        """Manage tournament schedule settings contains duration preset pills and handler"""
        resp = self.client.get(f"/t/{self.tournament.url_slug}/manage")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)

        self.assertIn("manage-dur-pill", html)
        self.assertIn("setManageDurationDays(1)", html)
        self.assertIn("function setManageDurationDays(days)", html)

    def test_12_manage_page_renders_grouped_multi_category_badges(self):
        """When a player registers for multiple categories, page renders a grouped card with category chips"""
        player = Player(
            name="Heer Shah",
            contact_number="8128937379",
            gender="Female",
            age_category="Under 12",
        )
        db.session.add(player)
        db.session.commit()

        cat2 = Category(
            tournament_id=self.tournament.id,
            name="Under 12 Feeding Point",
            gender="Mixed",
            entry_fee=600.0,
            format="round_robin",
        )
        db.session.add(cat2)
        db.session.commit()

        reg1 = Registration(
            tournament_id=self.tournament.id,
            category_id=self.category.id,
            user_id=self.admin.id,
            player_id=player.id,
            status="pending",
            amount_due=600.0,
            transaction_id="UTR633113876643",
            payment_status="pending",
        )
        reg2 = Registration(
            tournament_id=self.tournament.id,
            category_id=cat2.id,
            user_id=self.admin.id,
            player_id=player.id,
            status="pending",
            amount_due=600.0,
            transaction_id="UTR633113876643",
            payment_status="pending",
        )
        db.session.add_all([reg1, reg2])
        db.session.commit()

        resp = self.client.get(f"/t/{self.tournament.url_slug}/manage")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)

        # Player name should appear in the pending list
        self.assertIn("HEER SHAH", html)
        # Category count badge
        self.assertIn("2 Categories", html)
        # Category chips
        self.assertIn("Under 12 Feeding Point", html)
        self.assertTrue("Men&#39;s Singles" in html or "Men's Singles" in html)
        # Total fee should be 1200
        self.assertIn("₹1200", html)
        # UTR
        self.assertIn("UTR633113876643", html)
        # Batch approve button and nested breakdown
        self.assertIn("Approve All (₹1200)", html)
        self.assertIn("Registered Categories Breakdown", html)

    def test_13_batch_approve_multi_category_registrations(self):
        """Batch approving multi-category registrations creates participants for all categories"""
        player = Player(
            name="Rohan Bopanna",
            contact_number="9876543210",
            gender="Male",
            age_category="Open",
        )
        db.session.add(player)
        db.session.commit()

        cat2 = Category(
            tournament_id=self.tournament.id,
            name="Open Doubles",
            gender="Male",
            entry_fee=750.0,
            format="knockout",
        )
        db.session.add(cat2)
        db.session.commit()

        reg1 = Registration(
            tournament_id=self.tournament.id,
            category_id=self.category.id,
            user_id=self.admin.id,
            player_id=player.id,
            status="pending",
            amount_due=500.0,
            transaction_id="UTR_MULTI_123",
            payment_status="pending",
        )
        reg2 = Registration(
            tournament_id=self.tournament.id,
            category_id=cat2.id,
            user_id=self.admin.id,
            player_id=player.id,
            status="pending",
            amount_due=750.0,
            transaction_id="UTR_MULTI_123",
            payment_status="pending",
        )
        db.session.add_all([reg1, reg2])
        db.session.commit()

        # Post batch approval with both registration ids
        resp = self.client.post(
            f"/t/{self.tournament.url_slug}/manage",
            data={
                "action": "approve_registration",
                "registration_ids": f"{reg1.id},{reg2.id}",
                "payment_method": "online",
                "transaction_id": "VERIFIED_UTR_MULTI",
            },
            follow_redirects=True,
        )
        self.assertEqual(resp.status_code, 200)

        db.session.refresh(reg1)
        db.session.refresh(reg2)
        self.assertEqual(reg1.status, "approved")
        self.assertEqual(reg2.status, "approved")
        self.assertEqual(reg1.transaction_id, "VERIFIED_UTR_MULTI")
        self.assertEqual(reg2.transaction_id, "VERIFIED_UTR_MULTI")

        # Check Participants were created for each category
        p1 = Participant.query.filter_by(
            tournament_id=self.tournament.id, category_id=self.category.id, player_id=player.id
        ).first()
        p2 = Participant.query.filter_by(
            tournament_id=self.tournament.id, category_id=cat2.id, player_id=player.id
        ).first()
        self.assertIsNotNone(p1)
        self.assertIsNotNone(p2)

    def test_14_batch_reject_multi_category_registrations(self):
        """Batch rejecting multi-category registrations marks all as rejected"""
        player = Player(
            name="Sania Mirza",
            contact_number="9876543211",
            gender="Female",
            age_category="Open",
        )
        db.session.add(player)
        db.session.commit()

        reg1 = Registration(
            tournament_id=self.tournament.id,
            category_id=self.category.id,
            user_id=self.admin.id,
            player_id=player.id,
            status="pending",
            amount_due=500.0,
            transaction_id="UTR_REJECT_123",
            payment_status="pending",
        )
        db.session.add(reg1)
        db.session.commit()

        resp = self.client.post(
            f"/t/{self.tournament.url_slug}/manage",
            data={
                "action": "reject_registration",
                "registration_ids": f"{reg1.id}",
            },
            follow_redirects=True,
        )
        self.assertEqual(resp.status_code, 200)

        db.session.refresh(reg1)
        self.assertEqual(reg1.status, "rejected")

    def test_15_doubles_registration_displays_partner_name(self):
        """Doubles pending registration displays the partner name in header and category breakdown"""
        player = Player(
            name="Vatsal Parikh",
            contact_number="9328192316",
            gender="Male",
            age_category="Open",
        )
        db.session.add(player)
        db.session.commit()

        doubles_cat = Category(
            tournament_id=self.tournament.id,
            name="Men's DOUBLES",
            gender="Male",
            entry_fee=500.0,
            format="knockout",
        )
        db.session.add(doubles_cat)
        db.session.commit()

        reg = Registration(
            tournament_id=self.tournament.id,
            category_id=doubles_cat.id,
            user_id=self.admin.id,
            player_id=player.id,
            partner_name="Anand Shah",
            partner_mobile="9876543210",
            status="pending",
            amount_due=1000.0,
            payment_method="cash",
            payment_status="pending",
        )
        db.session.add(reg)
        db.session.commit()

        resp = self.client.get(f"/t/{self.tournament.url_slug}/manage")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)

        # Primary player name and partner name
        self.assertIn("VATSAL PARIKH", html)
        self.assertIn("ANAND SHAH", html)
        # Partner badge in category row
        self.assertIn("Partner: ANAND SHAH", html)
        # Category name
        self.assertTrue("Men&#39;s DOUBLES" in html or "Men's DOUBLES" in html)

    def test_16_add_doubles_partner_after_approval(self):
        """Admin can add a partner to an approved doubles participant who didn't have one initially"""
        player = Player(
            name="Vatsal Parikh",
            contact_number="9328192316",
            gender="Male",
            age_category="Open",
        )
        db.session.add(player)
        db.session.commit()

        doubles_cat = Category(
            tournament_id=self.tournament.id,
            name="Men's DOUBLES",
            gender="Male",
            entry_fee=500.0,
            format="knockout",
        )
        db.session.add(doubles_cat)
        db.session.commit()

        # Registration approved with NO partner initially
        reg = Registration(
            tournament_id=self.tournament.id,
            category_id=doubles_cat.id,
            user_id=self.admin.id,
            player_id=player.id,
            partner_name=None,
            partner_mobile=None,
            status="approved",
            amount_due=1000.0,
            payment_method="online",
            payment_status="paid",
        )
        db.session.add(reg)
        db.session.commit()

        participant = Participant(
            tournament_id=self.tournament.id,
            category_id=doubles_cat.id,
            name=player.name,
            player_id=player.id,
            player2_id=None,
            partner_name=None,
            partner_mobile=None,
            email="vatsal@example.com",
            mobile="9328192316",
            payment_status="paid",
            payment_method="online",
        )
        db.session.add(participant)
        db.session.commit()

        # Check manage page renders "+ Add Partner" button and editPartnerModal
        resp = self.client.get(f"/t/{self.tournament.url_slug}/manage")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn("Add Partner", html)
        self.assertIn("editPartnerModal", html)

        # POST action update_participant_partner to add partner
        post_resp = self.client.post(
            f"/t/{self.tournament.url_slug}/manage",
            data={
                "action": "update_participant_partner",
                "participant_id": participant.id,
                "partner_name": "Rohan Bopanna",
                "partner_mobile": "9876543210",
            },
            follow_redirects=True,
        )
        self.assertEqual(post_resp.status_code, 200)

        db.session.refresh(participant)
        self.assertEqual(participant.partner_name, "ROHAN BOPANNA")
        self.assertEqual(participant.partner_mobile, "9876543210")
        self.assertEqual(participant.name, "VATSAL PARIKH / ROHAN BOPANNA")
        self.assertIsNotNone(participant.player2_id)

        # Verify created Player 2
        p2 = db.session.get(Player, participant.player2_id)
        self.assertEqual(p2.name, "ROHAN BOPANNA")
        self.assertEqual(p2.contact_number, "9876543210")

        # Verify registration was synced
        db.session.refresh(reg)
        self.assertEqual(reg.partner_name, "ROHAN BOPANNA")
        self.assertEqual(reg.partner_mobile, "9876543210")
        self.assertEqual(reg.player2_id, participant.player2_id)

    def test_17_change_existing_doubles_partner_after_approval(self):
        """Admin can change an existing doubles partner to a new partner name and mobile"""
        player = Player(
            name="Vatsal Parikh",
            contact_number="9328192316",
            gender="Male",
            age_category="Open",
        )
        p2_initial = Player(
            name="Anand Shah",
            contact_number="9876500000",
            gender="Male",
        )
        db.session.add_all([player, p2_initial])
        db.session.commit()

        doubles_cat = Category(
            tournament_id=self.tournament.id,
            name="Men's DOUBLES",
            gender="Male",
            entry_fee=500.0,
            format="knockout",
        )
        db.session.add(doubles_cat)
        db.session.commit()

        participant = Participant(
            tournament_id=self.tournament.id,
            category_id=doubles_cat.id,
            name=f"{player.name} / {p2_initial.name}",
            player_id=player.id,
            player2_id=p2_initial.id,
            partner_name=p2_initial.name,
            partner_mobile=p2_initial.contact_number,
            payment_status="paid",
            payment_method="online",
        )
        db.session.add(participant)
        db.session.commit()

        # Update partner to Leander Paes
        post_resp = self.client.post(
            f"/t/{self.tournament.url_slug}/manage",
            data={
                "action": "update_participant_partner",
                "participant_id": participant.id,
                "partner_name": "Leander Paes",
                "partner_mobile": "9123456789",
            },
            follow_redirects=True,
        )
        self.assertEqual(post_resp.status_code, 200)

        db.session.refresh(participant)
        self.assertEqual(participant.partner_name, "LEANDER PAES")
        self.assertEqual(participant.partner_mobile, "9123456789")
        self.assertEqual(participant.name, "VATSAL PARIKH / LEANDER PAES")
        self.assertNotEqual(participant.player2_id, p2_initial.id)

    def test_18_remove_doubles_partner(self):
        """Submitting empty partner name removes the partner and reverts name to primary player"""
        player = Player(
            name="Vatsal Parikh",
            contact_number="9328192316",
            gender="Male",
            age_category="Open",
        )
        db.session.add(player)
        db.session.commit()

        doubles_cat = Category(
            tournament_id=self.tournament.id,
            name="Men's DOUBLES",
            gender="Male",
            entry_fee=500.0,
            format="knockout",
        )
        db.session.add(doubles_cat)
        db.session.commit()

        participant = Participant(
            tournament_id=self.tournament.id,
            category_id=doubles_cat.id,
            name="Vatsal Parikh / Mahesh Bhupathi",
            player_id=player.id,
            partner_name="Mahesh Bhupathi",
            partner_mobile="9876543210",
            payment_status="paid",
            payment_method="cash",
        )
        db.session.add(participant)
        db.session.commit()

        # Remove partner by posting empty string
        post_resp = self.client.post(
            f"/t/{self.tournament.url_slug}/manage",
            data={
                "action": "update_participant_partner",
                "participant_id": participant.id,
                "partner_name": "",
                "partner_mobile": "",
            },
            follow_redirects=True,
        )
        self.assertEqual(post_resp.status_code, 200)

        db.session.refresh(participant)
        self.assertIsNone(participant.partner_name)
        self.assertIsNone(participant.partner_mobile)
        self.assertIsNone(participant.player2_id)
        self.assertEqual(participant.name, "VATSAL PARIKH")

    def test_19_ist_24hr_time_format_and_pending_display(self):
        """Verify format_datetime_ist converts UTC to IST in 24hr format and pending cards show IST"""
        from datetime import datetime
        from app.services.utils.time_utils import format_datetime_ist

        # 11:24 UTC should be 16:54 IST (UTC + 5:30)
        utc_dt = datetime(2026, 11, 30, 11, 24)
        formatted = format_datetime_ist(utc_dt, "%b %d, %H:%M")
        self.assertEqual(formatted, "Nov 30, 16:54")

        # Default format should be 24-hr without AM/PM
        default_fmt = format_datetime_ist(utc_dt)
        self.assertEqual(default_fmt, "30 Nov 2026, 16:54")
        self.assertNotIn("AM", default_fmt)
        self.assertNotIn("PM", default_fmt)

        # Legacy 12-hr format tokens should auto-sanitize to 24-hr
        legacy_fmt = format_datetime_ist(utc_dt, "%d %b %Y, %I:%M %p IST")
        self.assertEqual(legacy_fmt, "30 Nov 2026, 16:54 IST")

        # Create pending registration with known created_at (11:24 UTC)
        player = Player(
            name="Rohan Bopanna",
            contact_number="9876543210",
            gender="Male",
            age_category="Open",
        )
        db.session.add(player)
        db.session.commit()

        reg = Registration(
            tournament_id=self.tournament.id,
            category_id=self.category.id,
            user_id=self.admin.id,
            player_id=player.id,
            status="pending",
            amount_due=500.0,
            payment_method="online",
            payment_status="pending",
            created_at=utc_dt,
        )
        db.session.add(reg)
        db.session.commit()

        resp = self.client.get(f"/t/{self.tournament.url_slug}/manage")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)

        # Should render IST 24-hr format "Nov 30, 16:54" and not raw UTC "11:24"
        self.assertIn("Nov 30, 16:54", html)

    def test_20_approve_grouped_categories_does_not_leak_partner_to_singles_or_team_game(self):
        """Approving a grouped multi-category registration must not copy doubles partner onto Singles or Team Game."""
        cat_singles = Category(
            tournament_id=self.tournament.id,
            name="Men's Singles",
            format="single_elimination",
            status="registration",
        )
        cat_doubles = Category(
            tournament_id=self.tournament.id,
            name="Men's DOUBLES - Knock Out",
            format="doubles_elimination",
            status="registration",
        )
        cat_team = Category(
            tournament_id=self.tournament.id,
            name="Surprise Doubles - Team Game",
            format="team_doubles_championship",
            status="registration",
        )
        db.session.add_all([cat_singles, cat_doubles, cat_team])
        db.session.flush()

        player = Player(
            name="Sarang Adalja",
            contact_number="9876543211",
            gender="Male",
            age_category="Open",
        )
        db.session.add(player)
        db.session.flush()

        r_singles = Registration(
            tournament_id=self.tournament.id,
            category_id=cat_singles.id,
            user_id=self.admin.id,
            player_id=player.id,
            status="pending",
            amount_due=500.0,
            payment_method="online",
            payment_status="pending",
        )
        r_doubles = Registration(
            tournament_id=self.tournament.id,
            category_id=cat_doubles.id,
            user_id=self.admin.id,
            player_id=player.id,
            partner_name="Krutarth Shah",
            partner_mobile="9898039683",
            status="pending",
            amount_due=1000.0,
            payment_method="online",
            payment_status="pending",
        )
        r_team = Registration(
            tournament_id=self.tournament.id,
            category_id=cat_team.id,
            user_id=self.admin.id,
            player_id=player.id,
            status="pending",
            amount_due=500.0,
            payment_method="online",
            payment_status="pending",
        )
        db.session.add_all([r_singles, r_doubles, r_team])
        db.session.commit()

        resp = self.client.post(
            f"/t/{self.tournament.url_slug}/manage",
            data={
                "action": "approve_registration",
                "registration_ids": f"{r_singles.id},{r_doubles.id},{r_team.id}",
                "partner_name": "Krutarth Shah",
            },
            follow_redirects=True,
        )
        self.assertEqual(resp.status_code, 200)

        p_singles = Participant.query.filter_by(
            tournament_id=self.tournament.id, category_id=cat_singles.id, player_id=player.id
        ).first()
        p_doubles = Participant.query.filter_by(
            tournament_id=self.tournament.id, category_id=cat_doubles.id, player_id=player.id
        ).first()
        p_team = Participant.query.filter_by(
            tournament_id=self.tournament.id, category_id=cat_team.id, player_id=player.id
        ).first()

        self.assertIsNotNone(p_singles)
        self.assertIsNone(p_singles.partner_name)
        self.assertIsNone(p_singles.player2_id)
        self.assertEqual(p_singles.name, "SARANG ADALJA")

        self.assertIsNotNone(p_doubles)
        self.assertEqual(p_doubles.partner_name, "KRUTARTH SHAH")
        self.assertEqual(p_doubles.partner_mobile, "9898039683")
        self.assertEqual(p_doubles.name, "SARANG ADALJA / KRUTARTH SHAH")

        self.assertIsNotNone(p_team)
        self.assertIsNone(p_team.partner_name)
        self.assertIsNone(p_team.player2_id)
        self.assertEqual(p_team.name, "SARANG ADALJA")

    def test_21_extend_registration_deadline(self):
        """Organizer can extend registration_closes_at when tournament is in registration."""
        self.tournament.status = "registration"
        self.tournament.registration_status = "OPEN"
        db.session.commit()

        resp = self.client.post(
            f"/t/{self.tournament.url_slug}/manage",
            data={
                "action": "extend_registration_deadline",
                "registration_closes_at": "2026-12-20T18:30",
                "tz_offset": "-330",
            },
            follow_redirects=True,
        )
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn("Registration deadline extended to", html)
        self.assertIn("Extend Registration Deadline", html)

        db.session.refresh(self.tournament)
        self.assertIsNotNone(self.tournament.registration_closes_at)
        self.assertEqual(self.tournament.registration_status, "OPEN")

    def test_22_manage_tournament_and_category_settings_parity(self):
        """Manage Tournament and Manage Category settings can update all Create-form fields."""
        # 1) Tournament Settings parity
        resp_t = self.client.post(
            f"/t/{self.tournament.url_slug}/manage",
            data={
                "action": "update_description",
                "name": "Updated Summer Open",
                "registration_status": "UPCOMING",
                "registration_opens_at": "2026-12-15T09:00",
                "registration_closes_at": "2026-12-22T18:00",
                "is_published_present": "1",
                "is_published": "on",
                "tz_offset": "-330",
            },
            follow_redirects=True,
        )
        self.assertEqual(resp_t.status_code, 200)
        db.session.refresh(self.tournament)
        self.assertEqual(self.tournament.name, "Updated Summer Open")
        self.assertEqual(self.tournament.registration_status, "UPCOMING")
        self.assertIsNotNone(self.tournament.registration_opens_at)
        self.assertIsNotNone(self.tournament.registration_closes_at)
        self.assertTrue(self.tournament.is_published)

        # 2) Category Settings parity
        resp_c = self.client.post(
            f"/tournaments/{self.tournament.url_slug}/categories/{self.category.id}/manage",
            data={
                "action": "update_settings",
                "name": "Boys U14 Singles",
                "max_participants": "32",
                "entry_fee": "750",
                "gender": "Boys",
                "age_category": "U14",
                "require_partner_present": "1",
                "require_partner_on_registration": "1",
                "format": "single_elimination",
                "sub_format": "singles",
                "scoring_format": "games",
            },
            follow_redirects=True,
        )
        self.assertEqual(resp_c.status_code, 200)
        db.session.refresh(self.category)
        self.assertEqual(self.category.name, "Boys U14 Singles")
        self.assertEqual(self.category.gender, "Boys")
        self.assertEqual(self.category.age_category, "U14")
        self.assertTrue(self.category.require_partner_on_registration)


if __name__ == "__main__":
    unittest.main()
