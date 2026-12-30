"""
Integration Tests for Dual Academy Creation, Head Coach -> Coach -> Player Hierarchy
with DOB Auto-Age & Gender, 100% In-Academy Tournament Parity, and Registration Dropdown.
"""

import io
import os
import re
import tempfile
import unittest
from datetime import date

from app import create_app, db
from app.domain.constants import PERM_ACADEMY_MEMBERS_MANAGE, PERM_TOURNAMENT_CREATE
from app.domain.models import (
    Academy,
    AcademyMember,
    Category,
    Player,
    Registration,
    Tournament,
    User,
    calculate_age_from_dob,
)
from app.services.academy_service import (
    create_academy_directly,
    onboard_academy_member,
    remove_academy_member,
    review_academy_application,
    submit_academy_application,
    update_academy_member_hierarchy,
)
from app.services.rbac_service import has_permission


class AcademyEcosystemWorkflowTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.db_fd, cls.db_path = tempfile.mkstemp(suffix=".db")
        os.close(cls.db_fd)

        class TestConfig:
            TESTING = True
            SECRET_KEY = "test-academy-ecosystem-secret"
            JWT_SECRET_KEY = "test-academy-ecosystem-jwt"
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

    def _create_user(self, username, email, role="user", full_name=None):
        u = User(
            username=username,
            email=email,
            role=role,
            full_name=full_name or username.replace("_", " ").title(),
            is_email_verified=True,
            profile_completed=True,
            completion_percentage=100,
        )
        u.set_password("Password123!")
        db.session.add(u)
        db.session.flush()
        return u

    def _login(self, username):
        self.client.post("/logout", follow_redirects=True)
        return self.client.post(
            "/login",
            data={"username": username, "password": "Password123!"},
            follow_redirects=True,
        )

    def test_01_superadmin_direct_academy_creation_and_head_coach_role(self):
        """Superadmin can create an immediately ACTIVE academy and appoint a Head Coach."""
        superadmin = self._create_user("sa_direct", "sa_direct@test.com", role="superadmin")
        regular_user = self._create_user("reg_user", "reg_user@test.com", role="user")
        coach_lead = self._create_user(
            "rajesh_hc", "rajesh.hc@test.com", role="user", full_name="Rajesh Sharma"
        )
        db.session.commit()

        # Non-superadmin cannot call direct academy creation
        with self.assertRaises(PermissionError):
            create_academy_directly(regular_user, {"name": "Blocked Academy"})

        self._login("reg_user")
        res_forbidden = self.client.post(
            "/admin/platform/academies/create",
            data={"name": "Unauthorized Academy"},
        )
        self.assertEqual(res_forbidden.status_code, 403)

        # Superadmin creates academy directly and appoints Head Coach
        self._login("sa_direct")
        res = self.client.post(
            "/admin/platform/academies/create",
            data={
                "name": "Royal Heritage Tennis Academy",
                "city": "Ahmedabad",
                "state": "Gujarat",
                "country": "India",
                "sports_offered": "Tennis",
                "head_coach_email": "rajesh.hc@test.com",
                "owner_role": "head_coach",
                "next": "hub",
            },
            follow_redirects=False,
        )
        self.assertEqual(res.status_code, 302)

        acad = Academy.query.filter_by(name="Royal Heritage Tennis Academy").first()
        self.assertIsNotNone(acad)
        self.assertEqual(acad.status, "ACTIVE")
        self.assertEqual(acad.owner_id, coach_lead.id)

        db.session.refresh(coach_lead)
        self.assertEqual(coach_lead.role, "user")  # Never mutates user.role

        mem = AcademyMember.query.filter_by(academy_id=acad.id, user_id=coach_lead.id).first()
        self.assertIsNotNone(mem)
        self.assertEqual(mem.role, "manager")
        self.assertTrue(
            has_permission(coach_lead, PERM_ACADEMY_MEMBERS_MANAGE, scope={"academy": acad})
        )
        self.assertTrue(has_permission(coach_lead, PERM_TOURNAMENT_CREATE))

        # Regression check: Superadmin provides ONLY Head Coach Full Name + 10-digit Contact Number (no email)
        with self.assertRaises(ValueError):
            create_academy_directly(
                superadmin,
                {"name": "Bad Phone Academy"},
                head_coach_name="Invalid Phone Coach",
                head_coach_phone="12345",
            )

        res_name_phone = self.client.post(
            "/admin/platform/academies/create",
            data={
                "name": "Patel Racquets Club",
                "city": "Vadodara",
                "head_coach_name": "Suresh Patel",
                "head_coach_phone": "+91 98250-11223",
                "owner_role": "head_coach",
                "next": "hub",
            },
            follow_redirects=True,
        )
        self.assertEqual(res_name_phone.status_code, 200)
        acad2 = Academy.query.filter_by(name="Patel Racquets Club").first()
        self.assertIsNotNone(acad2)
        self.assertNotEqual(acad2.owner_id, superadmin.id)
        hc_user = db.session.get(User, acad2.owner_id)
        self.assertEqual(hc_user.full_name, "Suresh Patel")
        self.assertEqual(hc_user.phone_number, "9825011223")
        self.assertEqual(hc_user.role, "user")
        self.assertTrue(
            has_permission(hc_user, PERM_TOURNAMENT_CREATE, scope={"academy": acad2})
        )
        self.assertIn("Suresh Patel", res_name_phone.get_data(as_text=True))
        self.assertEqual(acad2.contact_phone, "9825011223")

    def test_02_open_application_approval_grants_organizer_tournament_parity(self):
        """Any logged-in user can apply; after Superadmin approval they gain tournament creation rights."""
        applicant = self._create_user("open_applicant", "open_app@test.com", role="user")
        superadmin = self._create_user("sa_approver", "sa_app@test.com", role="superadmin")
        db.session.commit()

        app_rec = submit_academy_application(
            applicant.id,
            {"name": "Sunrise Sports Hub", "contact_email": "open_app@test.com", "city": "Surat"},
        )
        self.assertEqual(app_rec.status, "PENDING")

        _, acad = review_academy_application(app_rec.id, superadmin, "APPROVED")
        db.session.refresh(applicant)
        self.assertEqual(acad.status, "ACTIVE")
        self.assertEqual(applicant.role, "user")
        self.assertTrue(
            has_permission(applicant, PERM_TOURNAMENT_CREATE, scope={"academy": acad})
        )

    def test_03_onboarding_with_dob_auto_age_gender_and_coaching_hierarchy(self):
        """Head Coach can onboard Coaches and Players with DOB (auto-age), Gender, and Coach links."""
        superadmin = self._create_user("sa_hier", "sa_hier@test.com", role="superadmin")
        acad = create_academy_directly(
            superadmin,
            {"name": "Ace Coaching Collective", "city": "Pune"},
        )
        db.session.commit()

        # Onboard Coach under Head Coach
        coach_mem, coach_player, created_coach = onboard_academy_member(
            academy_id=acad.id,
            acting_user=superadmin,
            full_name="Ananya Rao",
            dob_val="1995-04-10",
            gender="female",
            contact_number="9876500001",
            email="ananya.coach@test.com",
            role="coach",
        )
        self.assertTrue(created_coach)
        self.assertEqual(coach_mem.role, "coach")
        self.assertEqual(coach_player.gender, "Female")
        self.assertEqual(coach_player.dob, date(1995, 4, 10))
        self.assertEqual(coach_player.age, calculate_age_from_dob(date(1995, 4, 10)))

        # Onboard Player via HTTP form with DOB, Gender, Role & Assigned Coach
        self._login("sa_hier")
        res = self.client.post(
            f"/academies/{acad.url_slug}/members",
            data={
                "action": "quick_onboard",
                "full_name": "Aarav Mehta",
                "dob": "2012-06-15",
                "gender": "Male",
                "role": "member",
                "assigned_coach_id": str(coach_mem.user_id),
                "contact_number": "9825011223",
                "email": "aarav.junior@test.com",
                "guardian_name": "Parent Mehta",
                "guardian_relationship": "Father",
                "guardian_phone": "9825011220",
            },
            follow_redirects=True,
        )
        self.assertEqual(res.status_code, 200)
        from app.domain.models import GuardianConsent
        p_aarav = Player.query.filter_by(name="AARAV MEHTA").first()
        self.assertIsNotNone(p_aarav)
        consent = GuardianConsent.query.filter_by(player_id=p_aarav.id).first()
        self.assertIsNotNone(consent)
        from app.services.utils.time_utils import now_utc
        consent.consented_at = now_utc()
        aarav_mem_pending = AcademyMember.query.filter_by(
            academy_id=acad.id, user_id=p_aarav.user_id
        ).first()
        aarav_mem_pending.membership_status = "ACTIVE"
        db.session.commit()
        html = self.client.get(f"/academies/{acad.url_slug}/members").get_data(as_text=True)
        self.assertIn("Aarav Mehta", html)
        self.assertIn("2012-06-15", html)
        self.assertEqual(p_aarav.dob, date(2012, 6, 15))
        self.assertEqual(p_aarav.gender, "Male")
        self.assertEqual(p_aarav.coach, "Ananya Rao")
        self.assertEqual(p_aarav.academy, acad.name)
        self.assertEqual(p_aarav.age_category, "Under 14")

        aarav_mem = AcademyMember.query.filter_by(
            academy_id=acad.id, user_id=p_aarav.user_id, membership_status="ACTIVE"
        ).first()
        self.assertEqual(aarav_mem.assigned_coach_id, coach_mem.user_id)

        # Update role & clear coach assignment, then remove member
        update_academy_member_hierarchy(
            academy_id=acad.id,
            member_id=aarav_mem.id,
            acting_user=superadmin,
            new_role="coach",
            clear_coach=True,
        )
        db.session.refresh(aarav_mem)
        self.assertEqual(aarav_mem.role, "coach")
        self.assertIsNone(aarav_mem.assigned_coach_id)

        remove_academy_member(acad.id, aarav_mem.id, superadmin)
        db.session.refresh(aarav_mem)
        self.assertEqual(aarav_mem.membership_status, "REMOVED")

        # Extended CSV bulk import with preview -> confirm and guardian details for minor
        csv_payload = (
            "Name,Email,Mobile,DOB,Gender,Role,Coach Email,Guardian Name,Guardian Rel,Guardian Contact\n"
            "Heer Shah,heer@test.com,9898011223,2015-02-11,Female,member,ananya.coach@test.com,Meera Shah,Mother,9898011220\n"
        ).encode("utf-8")
        res_preview = self.client.post(
            f"/academies/{acad.url_slug}/members",
            data={"action": "csv_preview", "csv_file": (io.BytesIO(csv_payload), "squad.csv")},
            content_type="multipart/form-data",
            follow_redirects=True,
        )
        self.assertEqual(res_preview.status_code, 200)
        self.assertIn("CSV Import Preview", res_preview.get_data(as_text=True))

        res_csv = self.client.post(
            f"/academies/{acad.url_slug}/members",
            data={"action": "csv_confirm"},
            follow_redirects=True,
        )
        self.assertEqual(res_csv.status_code, 200)
        p_heer = Player.query.filter_by(name="HEER SHAH").first()
        self.assertIsNotNone(p_heer)
        self.assertEqual(p_heer.gender, "Female")
        self.assertEqual(p_heer.dob, date(2015, 2, 11))
        self.assertEqual(p_heer.coach, "Ananya Rao")

    def test_04_in_academy_tournament_full_parity_and_visibility_isolation(self):
        """Head Coach creates internal tournament with identical fields/timings; members access, outsiders blocked."""
        superadmin = self._create_user("sa_tourn", "sa_tourn@test.com", role="superadmin")
        self._create_user("hc_vikram", "vikram.hc@test.com", role="user", full_name="Vikram")
        acad_member = self._create_user("acad_kid", "kid@test.com", role="user", full_name="Kabir")
        self._create_user("outsider_x", "out@test.com", role="user", full_name="Outsider")
        db.session.commit()

        acad = create_academy_directly(
            superadmin,
            {"name": "Emerald Court Academy", "city": "Mumbai"},
            head_coach_email="vikram.hc@test.com",
            owner_role="head_coach",
        )
        onboard_academy_member(
            acad.id,
            superadmin,
            full_name="Kabir Patel",
            dob_val="2010-08-01",
            gender="Male",
            email="kid@test.com",
            role="member",
        )
        from app.services.academy_service import respond_to_academy_invitation
        respond_to_academy_invitation(acad.id, acad_member.id, accept=True)
        db.session.commit()

        self._login("hc_vikram")
        res_get = self.client.get(f"/tournaments/new?academy_id={acad.id}")
        self.assertEqual(res_get.status_code, 200)
        self.assertIn("Emerald Court Academy", res_get.get_data(as_text=True))

        res_post = self.client.post(
            "/tournaments/new",
            data={
                "academy_id": str(acad.id),
                "is_internal": "on",
                "name": "Emerald Closed Winter Cup",
                "game_info": "Tennis",
                "registration_status": "OPEN",
                "start_date": "2026-12-20",
                "duration_days": "2",
                "court_operating_start": "08:00",
                "court_operating_end": "20:00",
                "num_courts": "4",
                "category_names_csv": "Boys U-16 Singles",
            },
            follow_redirects=False,
        )
        self.assertEqual(res_post.status_code, 302)
        tourn = Tournament.query.filter_by(name="Emerald Closed Winter Cup").first()
        self.assertIsNotNone(tourn)
        self.assertTrue(tourn.is_internal)
        self.assertEqual(tourn.academy_id, acad.id)

        # Head Coach has full /manage and category draw controls (identical downstream parity)
        res_manage = self.client.get(f"/t/{tourn.url_slug}/manage")
        self.assertEqual(res_manage.status_code, 200)
        res_oop = self.client.get(f"/t/{tourn.url_slug}/order-of-play")
        self.assertEqual(res_oop.status_code, 200)

        # Academy Hub links properly (regression guard for broken url_for tournament_details)
        res_hub = self.client.get(f"/academies/{acad.url_slug}")
        self.assertEqual(res_hub.status_code, 200)
        self.assertIn(f"/tournaments/{tourn.url_slug}", res_hub.get_data(as_text=True))

        # Outsider cannot view or register for internal tournament
        self._login("outsider_x")
        self.assertEqual(self.client.get(f"/t/{tourn.url_slug}").status_code, 403)
        res_out_reg = self.client.get(f"/t/{tourn.url_slug}/register", follow_redirects=False)
        self.assertEqual(res_out_reg.status_code, 302)

        # Internal member sees defaulted academy and registers cleanly
        self._login("acad_kid")
        res_mem_reg = self.client.get(f"/t/{tourn.url_slug}/register")
        self.assertEqual(res_mem_reg.status_code, 200)
        self.assertIn("Emerald Court Academy", res_mem_reg.get_data(as_text=True))

        cat = Category.query.filter_by(tournament_id=tourn.id).first()
        res_submit = self.client.post(
            f"/t/{tourn.url_slug}/register",
            data={"category_id": [str(cat.id)], "academy_choice": str(acad.id)},
            follow_redirects=True,
        )
        self.assertEqual(res_submit.status_code, 200)
        reg = Registration.query.filter_by(tournament_id=tourn.id, user_id=acad_member.id).first()
        self.assertIsNotNone(reg)
        self.assertEqual(reg.academy_id_snapshot, acad.id)

    def test_05_public_registration_academy_dropdown_and_other_textbox(self):
        """Public tournament lists registered active academies + Other textbox which saves custom academy name."""
        self.client.post("/logout", follow_redirects=True)
        superadmin = self._create_user("sa_pubreg", "sa_pubreg@test.com", role="superadmin")
        acad1 = create_academy_directly(
            superadmin, {"name": "Starlight Tennis Club", "city": "Goa"}
        )

        tourn = Tournament(
            name="Public Open Series 2026",
            url_slug="public-open-series-2026",
            user_id=superadmin.id,
            status="registration",
            registration_status="OPEN",
            has_categories=True,
        )
        db.session.add(tourn)
        db.session.flush()

        cat = Category(
            tournament_id=tourn.id,
            name="Men's Open Singles",
            gender="Male",
            age_category="Open",
            format="single_elimination",
            entry_fee=0.0,
            registration_status="OPEN",
            is_registration_open=True,
        )
        db.session.add(cat)
        db.session.commit()

        # Verify GET shows default "-- Select Academy --", required attribute, registered academy AND Other option
        res_get = self.client.get(f"/t/{tourn.url_slug}/register")
        self.assertEqual(res_get.status_code, 200)
        html = res_get.get_data(as_text=True)
        self.assertIn('<option value="" selected>-- Select Academy --</option>', html)
        self.assertIn('id="academy_choice_select"', html)
        self.assertIn("required", html)
        self.assertIn("Starlight Tennis Club", html)
        self.assertIn('value="other"', html)
        self.assertIn("other_academy_name", html)

        # Submitting empty academy_choice on public registration is rejected
        res_empty_acad = self.client.post(
            f"/t/{tourn.url_slug}/register",
            data={
                "category_id": [str(cat.id)],
                "guest_name": "Guest Missing Acad",
                "guest_mobile": "9811100099",
                "guest_email": "guest.missing@test.com",
                "guest_gender": "Male",
                "guest_dob": "1999-01-10",
                "academy_choice": "",
            },
            follow_redirects=True,
        )
        self.assertIn(
            "Please select your Academy / Club affiliation.",
            res_empty_acad.get_data(as_text=True),
        )
        self.assertIsNone(Player.query.filter_by(contact_number="9811100099").first())

        # Guest selects registered academy from dropdown
        self.client.post(
            f"/t/{tourn.url_slug}/register",
            data={
                "category_id": [str(cat.id)],
                "guest_name": "Guest Drop",
                "guest_mobile": "9811122233",
                "guest_email": "guest.drop@test.com",
                "guest_gender": "Male",
                "guest_dob": "1998-05-10",
                "academy_choice": str(acad1.id),
            },
            follow_redirects=True,
        )
        p_drop = Player.query.filter_by(contact_number="9811122233").first()
        self.assertIsNotNone(p_drop)
        self.assertEqual(p_drop.academy, "Starlight Tennis Club")
        reg_drop = Registration.query.filter_by(tournament_id=tourn.id, player_id=p_drop.id).first()
        self.assertEqual(reg_drop.academy_id_snapshot, acad1.id)

        # Guest selects Other + enters custom academy textbox
        self.client.post(
            f"/t/{tourn.url_slug}/register",
            data={
                "category_id": [str(cat.id)],
                "guest_name": "Guest Custom",
                "guest_mobile": "9811144455",
                "guest_email": "guest.custom@test.com",
                "guest_gender": "Male",
                "guest_dob": "1997-03-20",
                "academy_choice": "other",
                "other_academy_name": "Navrangpura Gymkhana",
            },
            follow_redirects=True,
        )
        p_custom = Player.query.filter_by(contact_number="9811144455").first()
        self.assertIsNotNone(p_custom)
        self.assertEqual(p_custom.academy, "Navrangpura Gymkhana")

    def test_07_both_academy_and_director_names_and_public_academy_visibility(self):
        """Linking an academy displays both Academy Name and Director Name everywhere and lists tournament on Academy Hub."""
        superadmin = self._create_user("sa_both", "sa_both@test.com", role="superadmin")
        director = self._create_user(
            "SiDarth", "sidarth@test.com", role="admin", full_name="SiDarth"
        )
        acad = create_academy_directly(
            superadmin,
            {"name": "Navarang Sports Academy", "city": "Ahmedabad"},
            head_coach_email="sidarth@test.com",
        )
        tourn = Tournament(
            name="The Blossom Cup Synced",
            url_slug="blossom-cup-synced",
            user_id=director.id,
            creator_name="SiDarth",
            game_info="Tennis",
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

        # Director links existing tournament to Navarang Sports Academy in /manage Settings
        self._login("SiDarth")
        res_link = self.client.post(
            f"/t/{tourn.url_slug}/manage",
            data={
                "action": "update_description",
                "academy_id": str(acad.id),
                "creator_name": "SiDarth",
                "game_info": "Tennis",
            },
            follow_redirects=False,
        )
        self.assertEqual(res_link.status_code, 302)
        db.session.refresh(tourn)
        self.assertEqual(tourn.academy_id, acad.id)
        self.assertFalse(tourn.is_internal)

        # Both Academy Name and Director Name appear on /tournaments, /t/<slug>, and /t/<slug>/register
        for path in ("/tournaments", f"/t/{tourn.url_slug}", f"/t/{tourn.url_slug}/register"):
            html = self.client.get(path).get_data(as_text=True)
            self.assertIn("Navarang Sports Academy", html)
            self.assertIn("SiDarth", html)

        # Public registration dropdown still defaults to Select (not pre-selected Navarang)
        reg_html = self.client.get(f"/t/{tourn.url_slug}/register").get_data(as_text=True)
        self.assertIn('<option value="" selected>-- Select Academy --</option>', reg_html)

        # Even anonymous visitor on /academies/<slug> sees the public tournament under that academy
        self.client.post("/logout", follow_redirects=True)
        acad_html = self.client.get(f"/academies/{acad.url_slug}").get_data(as_text=True)
        self.assertIn("The Blossom Cup Synced", acad_html)
        self.assertIn("SiDarth", acad_html)

    def test_06_csrf_enabled_academy_forms_render_and_submit(self):
        """With CSRF enabled, Academy POST forms include valid tokens and succeed without 400."""
        db_fd, db_path = tempfile.mkstemp(suffix=".db")
        os.close(db_fd)
        try:

            class CsrfTestConfig:
                TESTING = True
                SECRET_KEY = "csrf-test-secret"
                JWT_SECRET_KEY = "csrf-test-jwt"
                SQLALCHEMY_DATABASE_URI = f"sqlite:///{db_path}"
                SQLALCHEMY_TRACK_MODIFICATIONS = False
                WTF_CSRF_ENABLED = True
                SESSION_COOKIE_SECURE = False

            csrf_app = create_app(CsrfTestConfig)
            csrf_client = csrf_app.test_client()

            with csrf_app.app_context():
                db.create_all()
                sa = User(
                    username="csrf_sa",
                    email="csrf_sa@test.com",
                    role="superadmin",
                    is_email_verified=True,
                    profile_completed=True,
                )
                sa.set_password("Password123!")
                db.session.add(sa)
                db.session.commit()

            # Execute HTTP requests outside any shared app_context so Flask-WTF's flask.g
            # behaves identically to real multi-request HTTP traffic.
            login_page = csrf_client.get("/login").get_data(as_text=True)
            token_match = re.search(r'name="csrf_token"[^>]*value="([^"]+)"', login_page)
            self.assertIsNotNone(token_match)
            csrf_token = token_match.group(1)

            res_login = csrf_client.post(
                "/login",
                data={
                    "username": "csrf_sa",
                    "password": "Password123!",
                    "csrf_token": csrf_token,
                },
                follow_redirects=True,
            )
            self.assertEqual(res_login.status_code, 200)

            acad_page = csrf_client.get("/academies/").get_data(as_text=True)
            token_match_2 = re.search(r'name="csrf_token"[^>]*value="([^"]+)"', acad_page)
            self.assertIsNotNone(token_match_2)

            res_create = csrf_client.post(
                "/admin/platform/academies/create",
                data={
                    "csrf_token": token_match_2.group(1),
                    "name": "CSRF Protected Tennis Academy",
                    "city": "Delhi",
                    "next": "hub",
                },
                follow_redirects=True,
            )
            self.assertEqual(res_create.status_code, 200)
            self.assertIn("CSRF Protected Tennis Academy", res_create.get_data(as_text=True))

            members_page = csrf_client.get(
                "/academies/csrf-protected-tennis-academy/members"
            ).get_data(as_text=True)
            token_match_3 = re.search(r'name="csrf_token"[^>]*value="([^"]+)"', members_page)
            self.assertIsNotNone(token_match_3)

            res_onboard = csrf_client.post(
                "/academies/csrf-protected-tennis-academy/members",
                data={
                    "csrf_token": token_match_3.group(1),
                    "action": "quick_onboard",
                    "full_name": "Rohan Verma",
                    "dob": "1998-04-05",
                    "gender": "Male",
                    "role": "member",
                },
                follow_redirects=True,
            )
            self.assertEqual(res_onboard.status_code, 200)
            self.assertIn("ROHAN VERMA", res_onboard.get_data(as_text=True).upper())

            with csrf_app.app_context():
                db.session.remove()
                db.drop_all()
        finally:
            if os.path.exists(db_path):
                os.remove(db_path)


if __name__ == "__main__":
    unittest.main()
