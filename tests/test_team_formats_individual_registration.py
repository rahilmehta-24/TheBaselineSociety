"""Tests for individual entry fee & partner policy in Group Stage and Team Doubles Championship."""

import os
import tempfile
import unittest
from datetime import date

from flask_jwt_extended import create_access_token

from app import create_app
from app.domain.models import Category, Player, Registration, Tournament, User, db


class TeamFormatsIndividualRegistrationTestCase(unittest.TestCase):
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

        cls.admin = User(username="team_admin", email="team_admin@test.com", role="admin")
        cls.admin.set_password("pass123")
        cls.player_user = User(
            username="solo_player", email="solo@test.com", role="player", phone_number="9876543210"
        )
        cls.player_user.set_password("pass123")
        db.session.add_all([cls.admin, cls.player_user])
        db.session.commit()

        cls.player = Player(
            name="Solo Entrant",
            gender="Male",
            age_category="Open",
            contact_number="9876543210",
            email="solo@test.com",
            user_id=cls.player_user.id,
        )
        db.session.add(cls.player)

        cls.tournament = Tournament(
            name="Team Formats Open",
            url_slug="team-formats-open",
            start_date=date(2026, 5, 1),
            end_date=date(2026, 5, 3),
            status="registration",
            registration_status="OPEN",
            has_categories=True,
            user_id=cls.admin.id,
            payment_upi_id="organizer@upi",
        )
        db.session.add(cls.tournament)
        db.session.commit()

        cls.cat_group_stage = Category(
            tournament_id=cls.tournament.id,
            name="Group Stage Doubles League",
            format="group_stage",
            max_players_per_team=5,
            entry_fee=700.0,
            gender="Open",
            age_category="Open",
            is_registration_open=True,
        )
        cls.cat_tdc = Category(
            tournament_id=cls.tournament.id,
            name="Team Doubles Championship",
            format="team_doubles_championship",
            max_players_per_team=3,
            entry_fee=700.0,
            gender="Open",
            age_category="Open",
            is_registration_open=True,
        )
        cls.cat_se_singular = Category(
            tournament_id=cls.tournament.id,
            name="SE Doubles Singular",
            format="single_elimination",
            require_partner_on_registration=False,
            entry_fee=700.0,
            gender="Open",
            age_category="Open",
            is_registration_open=True,
        )
        cls.cat_se_paired = Category(
            tournament_id=cls.tournament.id,
            name="SE Doubles Paired",
            format="single_elimination",
            require_partner_on_registration=True,
            entry_fee=700.0,
            gender="Open",
            age_category="Open",
            is_registration_open=True,
        )
        db.session.add_all(
            [cls.cat_group_stage, cls.cat_tdc, cls.cat_se_singular, cls.cat_se_paired]
        )
        db.session.commit()

    @classmethod
    def tearDownClass(cls):
        db.session.remove()
        db.drop_all()
        cls.app_context.pop()
        if os.path.exists(cls.db_path):
            os.unlink(cls.db_path)

    def test_01_category_fee_multiplier_and_partner_flags(self):
        """Group Stage + Knockout and Team Doubles Championship take individual entries at 1x fee."""
        self.assertFalse(self.cat_group_stage.is_doubles)
        self.assertFalse(self.cat_group_stage.requires_partner_registration)
        self.assertEqual(self.cat_group_stage.fee_multiplier, 1)
        self.assertEqual(self.cat_group_stage.team_entry_fee, 700.0)

        self.assertFalse(self.cat_tdc.is_doubles)
        self.assertFalse(self.cat_tdc.requires_partner_registration)
        self.assertEqual(self.cat_tdc.fee_multiplier, 1)
        self.assertEqual(self.cat_tdc.team_entry_fee, 700.0)

        self.assertTrue(self.cat_se_singular.is_doubles)
        self.assertFalse(self.cat_se_singular.requires_partner_registration)
        self.assertEqual(self.cat_se_singular.fee_multiplier, 1)
        self.assertEqual(self.cat_se_singular.team_entry_fee, 700.0)

        self.assertTrue(self.cat_se_paired.is_doubles)
        self.assertTrue(self.cat_se_paired.requires_partner_registration)
        self.assertEqual(self.cat_se_paired.fee_multiplier, 2)
        self.assertEqual(self.cat_se_paired.team_entry_fee, 1400.0)

    def test_02_public_register_page_attributes_and_submission(self):
        """Public registration renders 1x multiplier and accepts solo entry at ₹700."""
        client = self.app.test_client()

        resp = client.get(f"/tournaments/{self.tournament.url_slug}/register")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn('data-is-doubles="false"', html)
        self.assertIn('data-multiplier="1"', html)

        post_resp = client.post(
            f"/tournaments/{self.tournament.url_slug}/register",
            data={
                "guest_name": "Rohan Verma",
                "guest_age": "24",
                "guest_mobile": "9811112222",
                "guest_email": "rohan@test.com",
                "guest_gender": "Male",
                "category_id": [str(self.cat_group_stage.id), str(self.cat_tdc.id)],
                "transaction_id": "UTR123456789012",
            },
            follow_redirects=False,
        )
        self.assertIn(post_resp.status_code, (200, 302))

        gs_reg = Registration.query.filter_by(
            category_id=self.cat_group_stage.id, transaction_id="UTR123456789012"
        ).first()
        tdc_reg = Registration.query.filter_by(
            category_id=self.cat_tdc.id, transaction_id="UTR123456789012"
        ).first()
        self.assertIsNotNone(gs_reg)
        self.assertIsNotNone(tdc_reg)
        self.assertEqual(gs_reg.amount_due, 700.0)
        self.assertEqual(tdc_reg.amount_due, 700.0)
        self.assertIsNone(gs_reg.partner_name)
        self.assertIsNone(tdc_reg.partner_name)

    def test_03_api_registration_individual_for_team_formats(self):
        """REST API allows solo registration without partner_name and charges ₹700."""
        client = self.app.test_client()
        token = create_access_token(identity=str(self.player_user.id))
        headers = {"Authorization": f"Bearer {token}"}

        for cat, tx in (
            (self.cat_group_stage, "APIGROUP123456"),
            (self.cat_tdc, "APITDC12345678"),
        ):
            resp = client.post(
                f"/api/v1/tournaments/{self.tournament.url_slug}/register",
                json={
                    "category_id": cat.id,
                    "player_id": self.player.id,
                    "payment_method": "online",
                    "transaction_id": tx,
                },
                headers=headers,
            )
            self.assertEqual(resp.status_code, 201, resp.get_json())
            data = resp.get_json()
            self.assertTrue(data["success"])
            reg = Registration.query.filter_by(category_id=cat.id, player_id=self.player.id).first()
            self.assertIsNotNone(reg)
            self.assertEqual(reg.amount_due, 700.0)

    def test_04_category_create_gender_age_defaults(self):
        """Category create form includes Mens/Womens->Open, Mix->Doubles, Boys/Girls->all ages."""
        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess["user_id"] = self.admin.id

        resp = client.get(f"/tournaments/{self.tournament.url_slug}/categories/new")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn("toggleAgeCategory(this, 'age_category', true)", html)
        self.assertIn("gender === 'Mens' || gender === 'Womens'", html)
        self.assertIn('input[name="sub_format"][value="doubles"]', html)
        for age_opt in ("U8", "U10", "U12", "U14", "U16", "U18", "Open"):
            self.assertIn(f'<option value="{age_opt}">{age_opt}</option>', html)

    def test_05_full_name_prefill_sync_and_pending_display(self):
        """Registration pre-fills Full Name (not username), updates Player shell, and manage shows Full Name."""
        u = User(
            username="rahil24",
            email="rahil24@test.com",
            full_name="Rahil Mehta",
            role="player",
            phone_number="9016516653",
            profile_completed=True,
        )
        u.set_password("pass123")
        db.session.add(u)
        db.session.flush()

        # Simulate shell player initialized with username before full_name was synced
        p_shell = Player(
            user_id=u.id,
            name="rahil24",
            email="rahil24@test.com",
            contact_number="9016516653",
            gender="Male",
            age_category="Open",
        )
        db.session.add(p_shell)
        db.session.commit()

        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess["user_id"] = u.id

        # 1. GET /register shows "Rahil Mehta" (not "rahil24")
        get_resp = client.get(f"/tournaments/{self.tournament.url_slug}/register")
        self.assertEqual(get_resp.status_code, 200)
        get_html = get_resp.get_data(as_text=True)
        reg_as_name = get_html.split("Registering As")[1].split("Mobile:")[0]
        self.assertIn("RAHIL MEHTA", reg_as_name)
        self.assertNotIn("rahil24", reg_as_name.lower())

        # 2. POST /register updates Player.name from "rahil24" to "Rahil Mehta"
        post_resp = client.post(
            f"/tournaments/{self.tournament.url_slug}/register",
            data={
                "guest_name": "Rahil Mehta",
                "guest_age": "24",
                "guest_mobile": "9016516653",
                "guest_email": "rahil24@test.com",
                "guest_gender": "Male",
                "category_id": [str(self.cat_tdc.id)],
                "transaction_id": "UTR670985494751",
            },
            follow_redirects=False,
        )
        self.assertIn(post_resp.status_code, (200, 302))
        db.session.refresh(p_shell)
        self.assertEqual(p_shell.name, "RAHIL MEHTA")

        # 3. Admin manage page displays "Rahil Mehta" in Pending Registrations
        with client.session_transaction() as sess:
            sess["user_id"] = self.admin.id
        mgr_resp = client.get(f"/tournaments/{self.tournament.url_slug}/manage")
        self.assertEqual(mgr_resp.status_code, 200)
        mgr_html = mgr_resp.get_data(as_text=True)
        self.assertIn("Rahil Mehta", mgr_html)
        self.assertNotIn("<span>rahil24</span>", mgr_html)

    def test_06_update_schedule_settings_no_unpack_error(self):
        """Schedule & Courts update validates dates and operating hours without NoneType unpack error."""
        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess["user_id"] = self.admin.id

        resp = client.post(
            f"/tournaments/{self.tournament.url_slug}/manage",
            data={
                "action": "update_schedule_settings",
                "start_date": "2026-12-24",
                "end_date": "2026-12-27",
                "num_courts": "4",
                "court_names": "Court 1, Court 2, Court 3, Court 4",
                "court_operating_start": "08:30",
                "court_operating_end": "20:30",
                "avg_match_duration": "45",
                "court_buffer_minutes": "10",
                "min_rest_minutes": "20",
            },
            follow_redirects=True,
        )
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertNotIn("cannot unpack non-iterable NoneType object", html)
        self.assertIn("updated successfully", html)

        db.session.refresh(self.tournament)
        self.assertEqual(self.tournament.start_date, date(2026, 12, 24))
        self.assertEqual(self.tournament.end_date, date(2026, 12, 27))
        self.assertEqual(self.tournament.num_courts, 4)
        self.assertEqual(self.tournament.court_operating_start, "08:30")
        self.assertEqual(self.tournament.court_operating_end, "20:30")
        self.assertEqual(self.tournament.avg_match_duration, 45)

    def test_07_delete_category_button_and_endpoint(self):
        """Manage page renders X delete button and POST delete_category removes the category."""
        temp_cat = Category(
            tournament_id=self.tournament.id,
            name="Temp Delete Division",
            format="single_elimination",
            gender="Open",
            age_category="Open",
        )
        db.session.add(temp_cat)
        db.session.commit()
        temp_id = temp_cat.id

        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess["user_id"] = self.admin.id

        mgr_resp = client.get(f"/tournaments/{self.tournament.url_slug}/manage")
        self.assertEqual(mgr_resp.status_code, 200)
        mgr_html = mgr_resp.get_data(as_text=True)
        self.assertIn("delete-category-btn", mgr_html)
        self.assertIn('id="deleteCategoryModal"', mgr_html)

        del_resp = client.post(
            f"/tournaments/{self.tournament.url_slug}/categories/{temp_id}/delete",
            data={
                "audit_reason": "Created by Mistake",
                "audit_explanation": "Removing temporary division created by mistake.",
            },
            follow_redirects=True,
        )
        self.assertEqual(del_resp.status_code, 200)
        self.assertIsNone(db.session.get(Category, temp_id))

    def test_08_pending_header_shows_only_registering_player(self):
        """Pending card header shows only registering player name, not partner name."""
        from app.domain.models import Registration

        p1 = Player(
            name="Priyanshu Shukla",
            gender="Male",
            age_category="Open",
            contact_number="7698667507",
        )
        db.session.add(p1)
        db.session.flush()

        reg = Registration(
            tournament_id=self.tournament.id,
            category_id=self.cat_se_paired.id,
            user_id=self.admin.id,
            player_id=p1.id,
            partner_name="Vatsal Parikh",
            partner_mobile="9999988888",
            status="pending",
            amount_due=1400.0,
            transaction_id="UTR633844745602",
            payment_status="pending",
            payment_method="online",
        )
        db.session.add(reg)
        db.session.commit()

        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess["user_id"] = self.admin.id

        resp = client.get(f"/tournaments/{self.tournament.url_slug}/manage")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        header_block = html.split("PRIYANSHU SHUKLA")[1].split("Total Fee:")[0]
        self.assertNotIn("VATSAL PARIKH", header_block)
        self.assertIn("Partner: VATSAL PARIKH", html)
        self.assertIn("max-height: calc(100dvh - 2rem);", html)
        self.assertIn("white-space: nowrap;", html)
        # Paired doubles category shows 'teams', individual-entry categories show 'players'
        paired_block = html.split("SE Doubles Paired")[1].split("Manage")[0]
        singular_block = html.split("SE Doubles Singular")[1].split("Manage")[0]
        self.assertIn("</strong> teams", paired_block)
        self.assertIn("</strong> players", singular_block)

    def test_09_unique_registered_people_count_on_tournament_list(self):
        """Tournament list shows unique registered people across categories (pending + approved, incl. partners)."""
        from app.domain.models import Participant, Registration

        t_count = Tournament(
            name="Unique People Count Open",
            url_slug="unique-people-count-open",
            start_date=date(2026, 12, 20),
            end_date=date(2026, 12, 22),
            status="registration",
            registration_status="OPEN",
            has_categories=True,
            user_id=self.admin.id,
        )
        db.session.add(t_count)
        db.session.flush()

        c1 = Category(tournament_id=t_count.id, name="Singles", format="single_elimination")
        c2 = Category(tournament_id=t_count.id, name="Doubles", format="doubles_elimination")
        c3 = Category(
            tournament_id=t_count.id, name="Team Game", format="team_doubles_championship"
        )
        db.session.add_all([c1, c2, c3])
        db.session.flush()

        p_main = Player(
            name="Main Player", gender="Male", age_category="Open", contact_number="9000011111"
        )
        p_partner = Player(
            name="Partner Player", gender="Male", age_category="Open", contact_number="9000022222"
        )
        p_rejected = Player(
            name="Rejected Player", gender="Male", age_category="Open", contact_number="9000033333"
        )
        db.session.add_all([p_main, p_partner, p_rejected])
        db.session.flush()

        # 1 approved + 2 pending registrations for p_main (with p_partner in doubles), plus 1 rejected
        db.session.add_all(
            [
                Participant(
                    tournament_id=t_count.id,
                    category_id=c1.id,
                    player_id=p_main.id,
                    name=p_main.name,
                ),
                Registration(
                    tournament_id=t_count.id,
                    category_id=c2.id,
                    user_id=self.admin.id,
                    player_id=p_main.id,
                    player2_id=p_partner.id,
                    partner_name=p_partner.name,
                    status="pending",
                    amount_due=1000.0,
                ),
                Registration(
                    tournament_id=t_count.id,
                    category_id=c3.id,
                    user_id=self.admin.id,
                    player_id=p_main.id,
                    status="pending",
                    amount_due=600.0,
                ),
                Registration(
                    tournament_id=t_count.id,
                    category_id=c1.id,
                    user_id=self.admin.id,
                    player_id=p_rejected.id,
                    status="rejected",
                    amount_due=600.0,
                ),
            ]
        )
        db.session.commit()

        # Only p_main and p_partner count -> 2 unique people (not 3 entries, not rejected)
        self.assertEqual(t_count.unique_registered_people_count, 2)

        client = self.app.test_client()
        resp = client.get("/tournaments")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        card_block = html.split("Unique People Count Open")[1].split("View Tournament")[0]
        self.assertIn("2 players registered", card_block)


if __name__ == "__main__":
    unittest.main()
