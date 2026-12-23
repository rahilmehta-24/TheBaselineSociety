import os
import tempfile
import unittest
from datetime import date

from sqlalchemy import text

from app import create_app
from app.domain.models import (
    Academy,
    Category,
    Match,
    Participant,
    Player,
    Registration,
    Tournament,
    User,
    db,
)
from app.services.user_service import register_user
from app.services.utils.validation import (
    blank_to_none,
    collapse_spaces,
    normalize_court_name,
    normalize_court_names_csv,
    normalize_email,
    normalize_gender,
    normalize_phone,
    normalize_skill_level,
    normalize_username,
    validate_mobile,
    validate_username,
)
from config import Config
from scripts.normalize_existing_db import find_duplicates, normalize_database


class _StdTestConfig(Config):
    TESTING = True
    WTF_CSRF_ENABLED = False
    MAIL_SUPPRESS_SEND = True
    SQLALCHEMY_ENGINE_OPTIONS = {}
    JWT_SECRET_KEY = "db-std-test-jwt-secret-key-minimum-32-bytes"


class DatabaseStandardizationTestCase(unittest.TestCase):
    def setUp(self):
        self.db_fd, self.db_path = tempfile.mkstemp(suffix=".db")

        class LocalConfig(_StdTestConfig):
            SQLALCHEMY_DATABASE_URI = f"sqlite:///{self.db_path}"

        self.app = create_app(LocalConfig)
        self.client = self.app.test_client()
        self.ctx = self.app.app_context()
        self.ctx.push()
        db.create_all()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.ctx.pop()
        os.close(self.db_fd)
        if os.path.exists(self.db_path):
            os.unlink(self.db_path)

    def test_layer1_shared_normalizers(self):
        self.assertIsNone(blank_to_none("   "))
        self.assertEqual(blank_to_none("  ok  "), "ok")
        self.assertEqual(collapse_spaces("  Rahul   Sharma  "), "Rahul Sharma")
        self.assertEqual(normalize_email("  JOHN@EXAMPLE.COM "), "john@example.com")
        self.assertEqual(normalize_username("  John_Doe "), "john_doe")
        self.assertEqual(normalize_phone("  +91 98765-43210  "), "9876543210")
        self.assertEqual(normalize_phone("919876543210"), "9876543210")
        self.assertEqual(normalize_phone("09876543210"), "9876543210")
        self.assertEqual(normalize_phone("+1 (415) 555-0199"), "+14155550199")
        self.assertEqual(normalize_gender("female"), "Female")
        self.assertEqual(normalize_gender("Boys"), "Male")
        self.assertEqual(normalize_skill_level("Professional"), "Pro")
        self.assertEqual(normalize_skill_level("advanced"), "Advanced")
        self.assertEqual(normalize_court_name("  Court   1  "), "Court 1")
        self.assertEqual(
            normalize_court_names_csv(" Court 1 ,  court 1,  Center  Court "),
            "Court 1, Center Court",
        )

        ok_u, clean_u = validate_username("  MixedCase_User ")
        self.assertTrue(ok_u)
        self.assertEqual(clean_u, "mixedcase_user")

        ok_m, clean_m = validate_mobile("+91 98765-43210")
        self.assertTrue(ok_m)
        self.assertEqual(clean_m, "9876543210")

    def test_layer2_orm_validates_safety_net(self):
        user = User(
            username="  DirtyUser  ",
            email="  DIRTY@EXAMPLE.COM ",
            phone_number=" +91 98765-43210 ",
            full_name="  Dirty   User ",
        )
        user.set_password("StrongPass123!")
        db.session.add(user)
        db.session.flush()

        self.assertEqual(user.username, "dirtyuser")
        self.assertEqual(user.email, "dirty@example.com")
        self.assertEqual(user.phone_number, "9876543210")
        self.assertEqual(user.full_name, "Dirty User")

        player = Player(
            user_id=user.id,
            name="  Player   One  ",
            email="  ",
            contact_number="919876543210",
            gender="female",
            skill_level="Professional",
            bio="   ",
        )
        db.session.add(player)
        db.session.flush()

        self.assertEqual(player.name, "PLAYER ONE")
        self.assertIsNone(player.email)
        self.assertEqual(player.contact_number, "9876543210")
        self.assertEqual(player.gender, "Female")
        self.assertEqual(player.skill_level, "Pro")
        self.assertIsNone(player.bio)

        academy = Academy(
            name="  Apex   Academy ",
            url_slug="apex-academy",
            owner_id=user.id,
            contact_email="  INFO@APEX.COM ",
            contact_phone="09876543210",
            description="   ",
        )
        db.session.add(academy)
        db.session.flush()

        self.assertEqual(academy.name, "Apex Academy")
        self.assertEqual(academy.contact_email, "info@apex.com")
        self.assertEqual(academy.contact_phone, "9876543210")
        self.assertIsNone(academy.description)

        tourn = Tournament(
            name="  Winter   Cup ",
            url_slug="winter-cup",
            user_id=user.id,
            court_names=" Court 1 , court 1 , Court 2 ",
            description="  ",
            start_date=date(2026, 12, 24),
            end_date=date(2026, 12, 27),
        )
        db.session.add(tourn)
        db.session.flush()

        self.assertEqual(tourn.name, "Winter Cup")
        self.assertEqual(tourn.court_names, "Court 1, Court 2")
        self.assertIsNone(tourn.description)

        cat = Category(tournament_id=tourn.id, name="  Boys   U12 ", format="knockout")
        db.session.add(cat)
        db.session.flush()
        self.assertEqual(cat.name, "Boys U12")

        part = Participant(
            tournament_id=tourn.id,
            category_id=cat.id,
            player_id=player.id,
            name="  Player   One ",
            email="   ",
            mobile="  +91 98765 43210 ",
            gender="boys",
        )
        db.session.add(part)
        db.session.flush()
        self.assertIsNone(part.email)
        self.assertEqual(part.mobile, "9876543210")
        self.assertEqual(part.gender, "Male")

        reg = Registration(
            tournament_id=tourn.id,
            category_id=cat.id,
            user_id=user.id,
            player_id=player.id,
            transaction_id="  upi 12345 ",
            status="PENDING",
        )
        db.session.add(reg)
        db.session.flush()
        self.assertEqual(reg.transaction_id, "UPI12345")
        self.assertEqual(reg.status, "pending")

        match = Match(
            tournament_id=tourn.id,
            category_id=cat.id,
            round=1,
            match_number=1,
            court_name="  Court   1 ",
            score1="",
            score2="  ",
        )
        db.session.add(match)
        db.session.commit()
        self.assertEqual(match.court_name, "Court 1")
        self.assertIsNone(match.score1)
        self.assertIsNone(match.score2)

    def test_layer3_case_insensitive_username_uniqueness(self):
        res1 = register_user(
            username="CaseUser",
            email="CaseUser@example.com",
            password="StrongPass123!",
            password_confirm="StrongPass123!",
        )
        self.assertTrue(res1.success)

        res2 = register_user(
            username="caseuser",
            email="other@example.com",
            password="StrongPass123!",
            password_confirm="StrongPass123!",
        )
        self.assertFalse(res2.success)
        self.assertIn("Username already exists", res2.message)

    def test_layer4_cleanup_script_normalizes_and_reports_duplicates(self):
        user = User(username="cleanupuser", email="clean@example.com")
        user.set_password("StrongPass123!")
        db.session.add(user)
        db.session.flush()

        # Insert raw unnormalized rows bypassing ORM @validates to simulate legacy DB rows
        db.session.execute(
            text(
                "INSERT INTO players (user_id, name, age_category, is_dummy, total_points, matches_played, matches_won, matches_lost, email, contact_number, gender, skill_level) "
                "VALUES (:uid, '  Legacy   Player ', 'Open', 0, 0.0, 0, 0, 0, '  LEGACY@EXAMPLE.COM ', '+91 98765-43210', 'female', 'Professional'), "
                "(:uid, 'Legacy Player', 'Open', 0, 0.0, 0, 0, 0, 'legacy@example.com', '9876543210', 'Female', 'Pro')"
            ),
            {"uid": user.id},
        )
        db.session.commit()

        dups = find_duplicates()
        self.assertEqual(len(dups["players_by_email"]), 1)
        self.assertEqual(len(dups["players_by_phone"]), 1)
        self.assertEqual(len(dups["players_by_name"]), 1)

        dry = normalize_database(apply=False)
        self.assertFalse(dry["applied"])
        self.assertEqual(dry["changes"].get("players"), 1)

        applied = normalize_database(apply=True)
        self.assertTrue(applied["applied"])
        self.assertEqual(applied["changes"].get("players"), 1)

        p1 = Player.query.order_by(Player.id.asc()).first()
        self.assertEqual(p1.name, "LEGACY PLAYER")
        self.assertEqual(p1.email, "legacy@example.com")
        self.assertEqual(p1.contact_number, "9876543210")
        self.assertEqual(p1.gender, "Female")
        self.assertEqual(p1.skill_level, "Pro")

    def test_sibling_guest_registrations_share_contact_without_colliding(self):
        admin = User(
            username="org_sib",
            email="org_sib@example.com",
            role="admin",
            is_email_verified=True,
        )
        admin.set_password("StrongPass123!")
        db.session.add(admin)
        db.session.flush()

        tourn = Tournament(
            name="Sibling Open",
            url_slug="sibling-open",
            user_id=admin.id,
            status="registration",
            registration_status="OPEN",
            has_categories=True,
            start_date=date(2026, 12, 24),
            end_date=date(2026, 12, 27),
        )
        db.session.add(tourn)
        db.session.flush()

        cat = Category(
            tournament_id=tourn.id,
            name="Boys U10",
            format="knockout",
            status="registration",
            registration_status="OPEN",
            is_registration_open=True,
            entry_fee=0.0,
        )
        db.session.add(cat)
        db.session.commit()

        for sib_name, dob_str in [("Diyansh Shah", "2016-08-15"), ("Navya Shah", "2017-05-10")]:
            resp = self.client.post(
                f"/tournaments/{tourn.url_slug}/register",
                data={
                    "category_id": str(cat.id),
                    "guest_name": sib_name,
                    "guest_email": "shahfulva06@gmail.com",
                    "guest_mobile": "9925685747",
                    "guest_gender": "Male",
                    "guest_dob": dob_str,
                    "payment_method": "free",
                },
                follow_redirects=False,
            )
            self.assertEqual(resp.status_code, 302)

        regs = Registration.query.filter_by(tournament_id=tourn.id, category_id=cat.id).all()
        self.assertEqual(len(regs), 2)
        self.assertNotEqual(regs[0].player_id, regs[1].player_id)
        names = {db.session.get(Player, r.player_id).name for r in regs}
        self.assertEqual(names, {"DIYANSH SHAH", "NAVYA SHAH"})

    def test_admin_can_add_siblings_with_same_phone_and_email_to_same_category(self):
        admin = User(
            username="org_sib_admin",
            email="org_sib_admin@example.com",
            role="admin",
            is_email_verified=True,
        )
        admin.set_password("StrongPass123!")
        db.session.add(admin)
        db.session.flush()

        tourn = Tournament(
            name="ACTF Sibling Test",
            url_slug="actf-sibling-test",
            user_id=admin.id,
            status="registration",
            registration_status="OPEN",
            has_categories=True,
            start_date=date(2026, 12, 24),
            end_date=date(2026, 12, 27),
        )
        db.session.add(tourn)
        db.session.flush()

        cat = Category(
            tournament_id=tourn.id,
            name="UNDER 12 FEEDING POINT (FULL COURT) - Boys",
            format="round_robin",
            status="registration",
            registration_status="OPEN",
            is_registration_open=True,
        )
        db.session.add(cat)
        db.session.commit()

        login_resp = self.client.post(
            "/login",
            data={"username": "org_sib_admin", "password": "StrongPass123!"},
            follow_redirects=False,
        )
        self.assertIn(login_resp.status_code, (200, 302))

        for name in ("Vir Virvadiya", "Vihaan Virvadiya"):
            resp = self.client.post(
                f"/tournaments/{tourn.url_slug}/manage",
                data={
                    "action": "add_participant",
                    "category_id": str(cat.id),
                    "participant_name": name,
                    "participant_mobile": "9978992404",
                    "participant_email": "mansivirvadiya0404@gmail.com",
                    "participant_dob": "2015-05-10",
                    "participant_gender": "Male",
                    "participant_academy_choice": "independent",
                    "payment_method": "online",
                },
                follow_redirects=False,
            )
            self.assertEqual(resp.status_code, 302)

        parts = Participant.query.filter_by(tournament_id=tourn.id, category_id=cat.id).all()
        self.assertEqual(len(parts), 2)
        self.assertNotEqual(parts[0].player_id, parts[1].player_id)
        self.assertEqual({p.name for p in parts}, {"VIR VIRVADIYA", "VIHAAN VIRVADIYA"})

    def test_bulk_csv_validates_payment_method_and_status(self):
        from app.services.bulk_import_service import execute_import_batch, validate_and_parse_csv

        admin = User(
            username="csv_pay_admin",
            email="csv_pay_admin@example.com",
            role="admin",
            is_email_verified=True,
        )
        admin.set_password("StrongPass123!")
        db.session.add(admin)
        db.session.flush()

        tourn = Tournament(
            name="CSV Payment Open",
            url_slug="csv-payment-open",
            user_id=admin.id,
            status="registration",
            registration_status="OPEN",
            has_categories=True,
            start_date=date(2026, 12, 24),
            end_date=date(2026, 12, 27),
        )
        db.session.add(tourn)
        db.session.flush()

        cat = Category(
            tournament_id=tourn.id,
            name="Men Singles",
            format="knockout",
            status="registration",
            registration_status="OPEN",
            is_registration_open=True,
            entry_fee=500.0,
        )
        db.session.add(cat)
        db.session.commit()

        csv_text = (
            "First Name,Last Name,Email,Mobile,Date of Birth,Gender,Academy,Category,Payment Method,Payment Status\n"
            "Rohan,Mehta,rohan.csv@example.com,9876543210,2000-01-15,Male,Independent,Men Singles,cash,pending\n"
            "Bad,Pay,bad.csv@example.com,9876543211,2000-01-15,Male,Independent,Men Singles,crypto,paid\n"
        )
        res = validate_and_parse_csv(tourn, csv_text.encode("utf-8"), "pay.csv", admin.id)
        self.assertEqual(res["valid_count"], 1)
        self.assertEqual(res["invalid_count"], 1)

        ok, _msg, imported = execute_import_batch(
            res["batch_id"], admin.id, valid_rows=res["valid_rows"]
        )
        self.assertTrue(ok)
        self.assertEqual(imported, 1)
        p = Participant.query.filter_by(tournament_id=tourn.id, category_id=cat.id).first()
        self.assertEqual(p.payment_method, "cash")
        self.assertEqual(p.payment_status, "pending")


if __name__ == "__main__":
    unittest.main()
