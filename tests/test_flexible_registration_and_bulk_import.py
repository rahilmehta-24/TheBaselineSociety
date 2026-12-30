import io
import os
import tempfile
import unittest
from datetime import timedelta

from app import create_app
from app.services.utils.time_utils import now_utc
from app.domain.models import (
    db,
    User,
    Tournament,
    Category,
    Participant,
    Player,
    Registration,
    ParticipantImportBatch,
    TournamentSettings,
)
from flask_jwt_extended import create_access_token


class FlexibleRegistrationAndBulkImportTestCase(unittest.TestCase):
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

    def setUp(self):
        from app.services.utils import rate_limiter

        with rate_limiter._lock:
            rate_limiter._attempts.clear()
        db.session.rollback()
        self.client = self.app.test_client()
        ParticipantImportBatch.query.delete()
        Registration.query.delete()
        Participant.query.delete()
        Player.query.delete()
        Category.query.delete()
        TournamentSettings.query.delete()
        Tournament.query.delete()
        User.query.delete()
        db.session.commit()

        # Create Organizer (admin)
        self.organizer = User(
            username="organizer1",
            email="organizer1@example.com",
            role="admin",
            full_name="Tournament Organizer",
            profile_completed=True,
            completion_percentage=100, is_email_verified=True)
        self.organizer.set_password("SecurePass123!")
        db.session.add(self.organizer)

        # Create Player user
        self.player_user = User(
            username="player1",
            email="player1@example.com",
            role="user",
            full_name="Player One",
            profile_completed=True,
            completion_percentage=100, is_email_verified=True)
        self.player_user.set_password("SecurePass123!")
        db.session.add(self.player_user)

        # Create Second Organizer (for cross-tournament tests)
        self.organizer2 = User(
            username="organizer2",
            email="organizer2@example.com",
            role="admin",
            full_name="Second Organizer",
            profile_completed=True,
            completion_percentage=100, is_email_verified=True)
        self.organizer2.set_password("SecurePass123!")
        db.session.add(self.organizer2)

        db.session.commit()

        # Create Player Profile
        self.player_profile = Player(
            user_id=self.player_user.id,
            name="Player One",
            email="player1@example.com",
            contact_number="9876543210",
            gender="Male",
            age_category="Open",
            profile_status="complete",
        )
        db.session.add(self.player_profile)
        db.session.commit()

    def tearDown(self):
        db.session.rollback()
        db.session.remove()

    def _login(self, username="organizer1", password="SecurePass123!"):
        self.client.get("/logout", follow_redirects=True)
        return self.client.post(
            "/login",
            data={"username": username, "password": password},
            follow_redirects=True,
        )

    def _create_sample_tournament(self, format_status="NOT_DECIDED", reg_status="OPEN"):
        tourn = Tournament(
            user_id=self.organizer.id,
            creator_name=self.organizer.full_name,
            name="Open Championship",
            url_slug="open-championship",
            format_status=format_status,
            registration_status=reg_status,
            is_published=True,
            start_date=now_utc().date(),
            end_date=(now_utc() + timedelta(days=2)).date(),
        )
        db.session.add(tourn)
        db.session.flush()

        cat1 = Category(
            tournament_id=tourn.id,
            name="Men's Singles",
            format=None if format_status == "NOT_DECIDED" else "single_elimination",
            format_status=format_status,
            registration_status="OPEN",
            is_registration_open=True,
            entry_fee=0.0,
            max_participants=16,
        )
        cat2 = Category(
            tournament_id=tourn.id,
            name="Men's Doubles",
            format=None if format_status == "NOT_DECIDED" else "doubles_elimination",
            format_status=format_status,
            registration_status="OPEN",
            is_registration_open=True,
            entry_fee=0.0,
            max_participants=8,
        )
        db.session.add(cat1)
        db.session.add(cat2)
        db.session.commit()
        return tourn, cat1, cat2

    # -------------------------------------------------------------------------
    # 1. Tournament creation without a finalized playing format
    # -------------------------------------------------------------------------
    def test_01_tournament_creation_without_finalized_format(self):
        self._login("organizer1")
        resp = self.client.post(
            "/tournaments/new",
            data={
                "name": "Summer Masters",
                "format_status": "NOT_DECIDED",
                "registration_status": "OPEN",
                "category_names_csv": "Open Singles, Veterans 40+",
                "start_date": now_utc().strftime("%Y-%m-%d"),
                "duration_days": 2,
            },
            follow_redirects=True,
        )
        self.assertEqual(resp.status_code, 200)

        tourn = Tournament.query.filter_by(name="Summer Masters").first()
        self.assertIsNotNone(tourn)
        self.assertEqual(tourn.format_status, "NOT_DECIDED")
        self.assertEqual(tourn.registration_status, "OPEN")
        self.assertEqual(len(tourn.categories), 2)
        for cat in tourn.categories:
            self.assertIsNone(cat.format)
            self.assertEqual(cat.format_status, "NOT_DECIDED")

    # -------------------------------------------------------------------------
    # 2. Registration opening while format is undecided
    # -------------------------------------------------------------------------
    def test_02_registration_opening_while_format_undecided(self):
        tourn, cat1, _ = self._create_sample_tournament(format_status="NOT_DECIDED")
        self._login("player1")

        # View registration page
        resp = self.client.get(f"/t/{tourn.url_slug}/register")
        self.assertEqual(resp.status_code, 200)
        self.assertIn(b"To Be Announced (TBA)", resp.data)

        # Register
        resp = self.client.post(
            f"/t/{tourn.url_slug}/register",
            data={"category_id": [cat1.id], "payment_method": "free"},
            follow_redirects=True,
        )
        self.assertEqual(resp.status_code, 200)
        reg = Registration.query.filter_by(tournament_id=tourn.id, category_id=cat1.id).first()
        self.assertIsNotNone(reg)
        self.assertEqual(reg.user_id, self.player_user.id)

    # -------------------------------------------------------------------------
    # 3. Registration for multiple categories
    # -------------------------------------------------------------------------
    def test_03_registration_for_multiple_categories(self):
        tourn, cat1, cat2 = self._create_sample_tournament()
        self._login("player1")

        resp = self.client.post(
            f"/t/{tourn.url_slug}/register",
            data={
                "category_id": [cat1.id, cat2.id],
                "payment_method": "free",
                f"partner_name_{cat2.id}": "Carlos Alcaraz",
                f"partner_dob_{cat2.id}": "2003-05-05",
                f"partner_mobile_{cat2.id}": "9876543299",
                f"partner_gender_{cat2.id}": "Male",
                f"partner_academy_choice_{cat2.id}": "independent",
            },
            follow_redirects=True,
        )
        self.assertEqual(resp.status_code, 200)
        regs = Registration.query.filter_by(
            tournament_id=tourn.id, user_id=self.player_user.id
        ).all()
        self.assertEqual(len(regs), 2)

    # -------------------------------------------------------------------------
    # 4. Category-specific registration closure
    # -------------------------------------------------------------------------
    def test_04_category_specific_registration_closure(self):
        tourn, cat1, cat2 = self._create_sample_tournament()
        self._login("organizer1")

        # Close Cat 1 registration
        resp = self.client.post(
            f"/t/{tourn.url_slug}/categories/{cat1.id}/toggle-registration",
            follow_redirects=True,
        )
        self.assertEqual(resp.status_code, 200)
        db.session.refresh(cat1)
        self.assertFalse(cat1.is_registration_open)
        self.assertEqual(cat1.registration_status, "CLOSED")

        # Attempt to register for Cat 1 (should fail)
        self._login("player1")
        resp = self.client.post(
            f"/t/{tourn.url_slug}/register",
            data={"category_id": [cat1.id], "payment_method": "free"},
            follow_redirects=True,
        )
        self.assertIn(b"is closed", resp.data)

        # Register for Cat 2 (should succeed)
        resp = self.client.post(
            f"/t/{tourn.url_slug}/register",
            data={
                "category_id": [cat2.id],
                "payment_method": "free",
                f"partner_name_{cat2.id}": "Carlos Alcaraz",
                f"partner_dob_{cat2.id}": "2003-05-05",
                f"partner_mobile_{cat2.id}": "9876543299",
                f"partner_gender_{cat2.id}": "Male",
                f"partner_academy_choice_{cat2.id}": "independent",
            },
            follow_redirects=True,
        )
        self.assertEqual(resp.status_code, 200)
        reg2 = Registration.query.filter_by(tournament_id=tourn.id, category_id=cat2.id).first()
        self.assertIsNotNone(reg2)

    # -------------------------------------------------------------------------
    # 5. Playing format finalization after registrations
    # -------------------------------------------------------------------------
    def test_05_playing_format_finalization_after_registrations(self):
        tourn, cat1, _ = self._create_sample_tournament(format_status="NOT_DECIDED")

        # Create approved participant
        part = Participant(
            tournament_id=tourn.id,
            category_id=cat1.id,
            player_id=self.player_profile.id,
            name="Player One",
        )
        db.session.add(part)
        db.session.commit()

        self._login("organizer1")
        resp = self.client.post(
            f"/t/{tourn.url_slug}/categories/{cat1.id}/finalize-format",
            data={
                "format": "single_elimination",
                "scoring_format": "games",
                "num_sets": 1,
                "games_per_set": 6,
            },
            follow_redirects=True,
        )
        self.assertEqual(resp.status_code, 200)

        db.session.refresh(cat1)
        self.assertEqual(cat1.format, "single_elimination")
        self.assertEqual(cat1.format_status, "FINALIZED")

    # -------------------------------------------------------------------------
    # 6. Preservation of existing registrations after format changes
    # -------------------------------------------------------------------------
    def test_06_preservation_of_registrations_after_format_changes(self):
        tourn, cat1, _ = self._create_sample_tournament(format_status="NOT_DECIDED")
        reg = Registration(
            tournament_id=tourn.id,
            category_id=cat1.id,
            user_id=self.player_user.id,
            player_id=self.player_profile.id,
            status="approved",
        )
        part = Participant(
            tournament_id=tourn.id,
            category_id=cat1.id,
            player_id=self.player_profile.id,
            name="Player One",
        )
        db.session.add(reg)
        db.session.add(part)
        db.session.commit()

        self._login("organizer1")
        # Finalize to round robin
        self.client.post(
            f"/t/{tourn.url_slug}/categories/{cat1.id}/finalize-format",
            data={"format": "round_robin", "scoring_format": "games"},
            follow_redirects=True,
        )

        # Assert participant and registration still exist intact
        p = Participant.query.filter_by(tournament_id=tourn.id, category_id=cat1.id).first()
        r = Registration.query.filter_by(tournament_id=tourn.id, category_id=cat1.id).first()
        self.assertIsNotNone(p)
        self.assertIsNotNone(r)
        self.assertEqual(p.name, "PLAYER ONE")

    # -------------------------------------------------------------------------
    # 7. Unauthorized CSV upload attempts
    # -------------------------------------------------------------------------
    def test_07_unauthorized_csv_upload_attempts(self):
        tourn, _, _ = self._create_sample_tournament()

        # 1. Unauthenticated
        resp = self.client.post(
            f"/tournaments/{tourn.url_slug}/import/upload",
            data={"csv_file": (io.BytesIO(b"dummy"), "test.csv")},
        )
        # Should redirect to login or deny
        self.assertIn(resp.status_code, [302, 401, 403])

        # 2. Regular player role
        self._login("player1")
        resp = self.client.post(
            f"/tournaments/{tourn.url_slug}/import/upload",
            data={"csv_file": (io.BytesIO(b"dummy"), "test.csv")},
            follow_redirects=True,
        )
        self.assertIn(b"Forbidden", resp.data)

    # -------------------------------------------------------------------------
    # 8. Invalid CSV files
    # -------------------------------------------------------------------------
    def test_08_invalid_csv_files(self):
        tourn, _, _ = self._create_sample_tournament()
        self._login("organizer1")

        # Empty CSV
        resp = self.client.post(
            f"/tournaments/{tourn.url_slug}/import/upload",
            data={"csv_file": (io.BytesIO(b""), "empty.csv")},
            follow_redirects=True,
        )
        self.assertIn(b"empty", resp.data.lower())

        # Missing required headers
        bad_headers = b"City,Zipcode,Country\nMumbai,400001,India\n"
        resp = self.client.post(
            f"/tournaments/{tourn.url_slug}/import/upload",
            data={"csv_file": (io.BytesIO(bad_headers), "missing.csv")},
            follow_redirects=True,
        )
        self.assertIn(b"Missing required CSV columns", resp.data)

    # -------------------------------------------------------------------------
    # 9. Duplicate participants in CSV
    # -------------------------------------------------------------------------
    def test_09_duplicate_participants_in_csv(self):
        tourn, _, _ = self._create_sample_tournament()
        self._login("organizer1")

        csv_content = (
            "First Name,Last Name,Email,Phone Number,Date of Birth,Gender,Academy,Tournament Category,Registration Type\n"
            "Novak,Djokovic,novak@example.com,9876543210,1987-05-22,Male,Independent,Men's Singles,Singles\n"
            "Novak,Djokovic,novak@example.com,9876543210,1987-05-22,Male,Independent,Men's Singles,Singles\n"
        ).encode("utf-8")

        resp = self.client.post(
            f"/tournaments/{tourn.url_slug}/import/upload",
            data={"csv_file": (io.BytesIO(csv_content), "dups.csv")},
            headers={"Accept": "application/json"},
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual(data["valid_count"], 1)
        self.assertEqual(data["duplicate_count"], 1)

    # -------------------------------------------------------------------------
    # 10. Duplicate registrations (player already in database)
    # -------------------------------------------------------------------------
    def test_10_duplicate_registrations_existing_in_database(self):
        tourn, cat1, _ = self._create_sample_tournament()
        # Seed existing participant
        p = Participant(
            tournament_id=tourn.id,
            category_id=cat1.id,
            player_id=self.player_profile.id,
            name="Novak Djokovic",
            email="novak@example.com",
        )
        db.session.add(p)
        db.session.commit()

        self._login("organizer1")
        csv_content = (
            "First Name,Last Name,Email,Phone Number,Date of Birth,Gender,Academy,Tournament Category,Registration Type\n"
            "Novak,Djokovic,novak@example.com,9876543210,1987-05-22,Male,Independent,Men's Singles,Singles\n"
        ).encode("utf-8")

        resp = self.client.post(
            f"/tournaments/{tourn.url_slug}/import/upload",
            data={"csv_file": (io.BytesIO(csv_content), "dups_db.csv")},
            headers={"Accept": "application/json"},
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual(data["valid_count"], 0)
        self.assertEqual(data["duplicate_count"], 1)

    # -------------------------------------------------------------------------
    # 11. Valid and invalid rows in the same file
    # -------------------------------------------------------------------------
    def test_11_valid_and_invalid_rows_in_same_file(self):
        tourn, _, _ = self._create_sample_tournament()
        self._login("organizer1")

        csv_content = (
            "First Name,Last Name,Email,Phone Number,Date of Birth,Gender,Academy,Tournament Category,Registration Type\n"
            "Carlos,Alcaraz,carlos@example.com,9876543222,2003-05-05,Male,Independent,Men's Singles,Singles\n"
            ",MissingFirst,bad@example.com,9876543223,2000-01-01,Male,Independent,Men's Singles,Singles\n"
            "Jannik,Sinner,bad-email,9876543224,2001-08-16,Male,Independent,Men's Singles,Singles\n"
        ).encode("utf-8")

        resp = self.client.post(
            f"/tournaments/{tourn.url_slug}/import/upload",
            data={"csv_file": (io.BytesIO(csv_content), "mixed.csv")},
            headers={"Accept": "application/json"},
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual(data["valid_count"], 1)
        self.assertEqual(data["invalid_count"], 2)

        # Confirm import of valid rows
        batch_id = data["batch_id"]
        confirm_resp = self.client.post(
            f"/tournaments/{tourn.url_slug}/import/confirm",
            json={"batch_id": batch_id, "valid_rows": data["valid_rows"]},
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(confirm_resp.status_code, 200)

        # Carlos Alcaraz should be in participants
        part = Participant.query.filter_by(tournament_id=tourn.id, name="CARLOS ALCARAZ").first()
        self.assertIsNotNone(part)

        # Download error CSV
        err_resp = self.client.get(f"/tournaments/{tourn.url_slug}/import/{batch_id}/errors")
        self.assertEqual(err_resp.status_code, 200)
        self.assertIn(b"MissingFirst", err_resp.data)
        self.assertIn(b"bad-email", err_resp.data)

    # -------------------------------------------------------------------------
    # 12. Doubles partner validation
    # -------------------------------------------------------------------------
    def test_12_doubles_partner_validation(self):
        tourn, _, _ = self._create_sample_tournament()
        self._login("organizer1")

        # Missing partner on doubles
        csv_content = (
            "First Name,Last Name,Email,Phone Number,Date of Birth,Gender,Academy,Tournament Category,Registration Type,Doubles Partner\n"
            "Bob,Bryan,bob@example.com,9876543230,1978-04-29,Male,Independent,Men's Doubles,Doubles,\n"
            "Mike,Bryan,mike@example.com,9876543231,1978-04-29,Male,Independent,Men's Doubles,Doubles,Mike Bryan\n"
            "Alexander,Zverev,sascha@example.com,9876543232,1997-04-20,Male,Independent,Men's Doubles,Doubles,Marcelo Melo\n"
        ).encode("utf-8")

        resp = self.client.post(
            f"/tournaments/{tourn.url_slug}/import/upload",
            data={"csv_file": (io.BytesIO(csv_content), "doubles.csv")},
            headers={"Accept": "application/json"},
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        # Row 1: missing partner -> invalid
        # Row 2: self-partner -> invalid
        # Row 3: valid partner -> valid
        self.assertEqual(data["valid_count"], 1)
        self.assertEqual(data["invalid_count"], 2)

    # -------------------------------------------------------------------------
    # 13. Repeated CSV imports (idempotency)
    # -------------------------------------------------------------------------
    def test_13_repeated_csv_imports_idempotency(self):
        tourn, _, _ = self._create_sample_tournament()
        self._login("organizer1")

        csv_content = (
            "First Name,Last Name,Email,Phone Number,Date of Birth,Gender,Academy,Tournament Category,Registration Type\n"
            "Daniil,Medvedev,daniil@example.com,9876543240,1996-02-11,Male,Independent,Men's Singles,Singles\n"
        ).encode("utf-8")

        resp = self.client.post(
            f"/tournaments/{tourn.url_slug}/import/upload",
            data={"csv_file": (io.BytesIO(csv_content), "idempotent.csv")},
            headers={"Accept": "application/json"},
        )
        data = resp.get_json()
        batch_id = data["batch_id"]

        # First confirm
        confirm1 = self.client.post(
            f"/tournaments/{tourn.url_slug}/import/confirm",
            json={"batch_id": batch_id, "valid_rows": data["valid_rows"]},
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(confirm1.status_code, 200)

        # Repeated confirm on the same batch should be idempotent and not create duplicate
        confirm2 = self.client.post(
            f"/tournaments/{tourn.url_slug}/import/confirm",
            json={"batch_id": batch_id, "valid_rows": data["valid_rows"]},
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(confirm2.status_code, 200)

        # Count participants named Daniil Medvedev
        count = Participant.query.filter_by(tournament_id=tourn.id, name="DANIIL MEDVEDEV").count()
        self.assertEqual(count, 1)

    # -------------------------------------------------------------------------
    # 14. Cross-tournament authorization
    # -------------------------------------------------------------------------
    def test_14_cross_tournament_authorization(self):
        tourn1, _, _ = self._create_sample_tournament()

        # Create tournament 2 belonging to organizer2
        tourn2 = Tournament(
            user_id=self.organizer2.id,
            name="Tournament Two",
            url_slug="tournament-two",
            is_published=True,
        )
        db.session.add(tourn2)
        db.session.commit()

        # Create a batch under Tournament 1
        batch1 = ParticipantImportBatch(
            tournament_id=tourn1.id,
            user_id=self.organizer.id,
            filename="t1.csv",
            file_hash="hash123",
            total_rows=1,
            valid_rows=1,
            status="PENDING_CONFIRMATION",
        )
        db.session.add(batch1)
        db.session.commit()

        # Organizer 2 logs in and attempts to confirm batch 1 on tournament 2
        self._login("organizer2")
        resp = self.client.post(
            f"/tournaments/{tourn2.url_slug}/import/confirm",
            json={"batch_id": batch1.id},
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(resp.status_code, 403)

    # -------------------------------------------------------------------------
    # 15. Mobile registration and CSV interface responsiveness
    # -------------------------------------------------------------------------
    def test_15_mobile_registration_and_csv_interface_render(self):
        tourn, cat1, cat2 = self._create_sample_tournament(format_status="NOT_DECIDED")
        self._login("organizer1")

        # 1. Manage tournament page renders the Bulk Import tab and buttons
        resp = self.client.get(f"/tournaments/{tourn.url_slug}/manage")
        self.assertEqual(resp.status_code, 200)
        self.assertIn(b"Bulk CSV Import", resp.data)
        self.assertIn(b"tabContentImport", resp.data)
        self.assertIn(b"finalizeFormatModal", resp.data)

        # 2. Registration page renders accessible category cards with format TBA badge
        self._login("player1")
        resp = self.client.get(f"/t/{tourn.url_slug}/register")
        self.assertEqual(resp.status_code, 200)
        self.assertIn(b"To Be Announced (TBA)", resp.data)
        self.assertIn(b"category-option-card", resp.data)

    # -------------------------------------------------------------------------
    # 16. CSV Formula Injection (CWE-1236) Protection
    # -------------------------------------------------------------------------
    def test_16_csv_formula_injection_protection(self):
        from app.services.bulk_import_service import sanitize_for_csv_injection

        self.assertEqual(sanitize_for_csv_injection("=cmd|' /C calc'!A0"), "'=cmd|' /C calc'!A0")
        self.assertEqual(sanitize_for_csv_injection("+12345"), "'+12345")
        self.assertEqual(sanitize_for_csv_injection("-100"), "'-100")
        self.assertEqual(sanitize_for_csv_injection("@SUM(A1:A10)"), "'@SUM(A1:A10)")
        self.assertEqual(sanitize_for_csv_injection("Normal Name"), "Normal Name")

    # -------------------------------------------------------------------------
    # 17. API Endpoint: Finalize Format
    # -------------------------------------------------------------------------
    def test_17_api_finalize_format(self):
        tourn, cat1, _ = self._create_sample_tournament(format_status="NOT_DECIDED")
        token = create_access_token(identity=str(self.organizer.id))

        resp = self.client.post(
            f"/api/v1/tournaments/{tourn.url_slug}/categories/{cat1.id}/format",
            json={"format": "single_elimination", "num_sets": 3, "games_per_set": 6},
            headers={"Authorization": f"Bearer {token}"},
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertTrue(data["success"])
        self.assertEqual(data["category"]["format"], "single_elimination")
        self.assertEqual(data["category"]["format_status"], "FINALIZED")

    # -------------------------------------------------------------------------
    # 18. API Endpoint: Toggle Category Registration Status
    # -------------------------------------------------------------------------
    def test_18_api_toggle_category_registration_status(self):
        tourn, cat1, _ = self._create_sample_tournament()
        token = create_access_token(identity=str(self.organizer.id))

        resp = self.client.patch(
            f"/api/v1/tournaments/{tourn.url_slug}/categories/{cat1.id}/registration-status",
            json={"status": "CLOSED"},
            headers={"Authorization": f"Bearer {token}"},
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual(data["registration_status"], "CLOSED")
        self.assertFalse(data["is_registration_open"])

    # -------------------------------------------------------------------------
    # 19. Tournament Creation Status Sync & Direct Registration Link
    # -------------------------------------------------------------------------
    def test_19_tournament_creation_status_sync_and_direct_registration_link(self):
        self._login("organizer1")
        resp = self.client.post(
            "/tournaments/new",
            data={
                "name": "Sync Test Tournament",
                "format_status": "NOT_DECIDED",
                "registration_status": "OPEN",
                "category_names_csv": "Open Singles",
                "start_date": now_utc().strftime("%Y-%m-%d"),
                "duration_days": 1,
            },
            follow_redirects=True,
        )
        self.assertEqual(resp.status_code, 200)

        tourn = Tournament.query.filter_by(name="Sync Test Tournament").first()
        self.assertIsNotNone(tourn)
        self.assertEqual(tourn.status, "registration")
        self.assertEqual(tourn.registration_status, "OPEN")

        # Verify manage dashboard renders public tournament link
        manage_resp = self.client.get(f"/tournaments/{tourn.url_slug}/manage")
        self.assertEqual(manage_resp.status_code, 200)
        self.assertIn(f"{tourn.url_slug}".encode(), manage_resp.data)
        self.assertIn(b"Public Tournament Link:", manage_resp.data)

        # Verify public view displays the registration banner and entry link
        view_resp = self.client.get(f"/tournaments/{tourn.url_slug}?view=bracket")
        self.assertEqual(view_resp.status_code, 200)
        self.assertIn(b"Registration is currently Open!", view_resp.data)
        self.assertIn(b"Register Entry", view_resp.data)

    # -------------------------------------------------------------------------
    # 20. Prevent Infinite Redirect Loop When Registration Is Closed
    # -------------------------------------------------------------------------
    def test_20_no_infinite_redirect_when_registration_closed(self):
        tourn, _, _ = self._create_sample_tournament(reg_status="CLOSED")
        tourn.status = "registration"
        db.session.commit()

        # Accessing register page when closed must redirect to bracket view, not loop
        resp = self.client.get(f"/tournaments/{tourn.url_slug}/register", follow_redirects=False)
        self.assertEqual(resp.status_code, 302)
        self.assertIn(tourn.url_slug, resp.headers["Location"])
        self.assertIn("view=bracket", resp.headers["Location"])

        # Following redirect terminates at bracket view successfully with 200 OK
        resp_followed = self.client.get(
            f"/tournaments/{tourn.url_slug}/register", follow_redirects=True
        )
        self.assertEqual(resp_followed.status_code, 200)
        self.assertIn(b"Registration is currently closed for this tournament.", resp_followed.data)

    # -------------------------------------------------------------------------
    # 21. Open and Close Registration Actions Keep Status Synchronized
    # -------------------------------------------------------------------------
    def test_21_open_and_close_registration_actions_sync(self):
        tourn, _, _ = self._create_sample_tournament(reg_status="DRAFT")
        tourn.status = "setup"
        db.session.commit()
        self._login("organizer1")

        # Open registration
        resp = self.client.post(
            f"/tournaments/{tourn.url_slug}/manage",
            data={"action": "open_registration"},
            follow_redirects=True,
        )
        self.assertEqual(resp.status_code, 200)
        db.session.refresh(tourn)
        self.assertEqual(tourn.status, "registration")
        self.assertEqual(tourn.registration_status, "OPEN")

        # Close registration
        resp = self.client.post(
            f"/tournaments/{tourn.url_slug}/manage",
            data={"action": "close_registration"},
            follow_redirects=True,
        )
        self.assertEqual(resp.status_code, 200)
        db.session.refresh(tourn)
        self.assertEqual(tourn.status, "setup")
        self.assertEqual(tourn.registration_status, "CLOSED")

    # -------------------------------------------------------------------------
    # 22. Default Route for Unauthenticated Visitors & Guest Registration
    # -------------------------------------------------------------------------
    def test_22_unauthenticated_default_route_and_guest_registration(self):
        tourn, cat_singles, _ = self._create_sample_tournament(reg_status="OPEN")
        tourn.status = "registration"
        db.session.commit()

        # 1. Visiting tournament hub unauthenticated lands on tournament view (200, no redirect to login)
        resp_hub = self.client.get(f"/tournaments/{tourn.url_slug}")
        self.assertEqual(resp_hub.status_code, 200)
        self.assertIn(b"Registration is currently Open!", resp_hub.data)
        self.assertIn(b"Register as a guest or sign in", resp_hub.data)
        self.assertIn(b"Go to Registration Form", resp_hub.data)

        # 2. Visiting direct registration link unauthenticated opens guest registration form
        resp_reg = self.client.get(f"/tournaments/{tourn.url_slug}/register")
        self.assertEqual(resp_reg.status_code, 200)
        self.assertIn(b"Guest Registration & Leaderboard Access", resp_reg.data)
        self.assertIn(b"guest_name", resp_reg.data)
        self.assertIn(b"guest_mobile", resp_reg.data)

        # 3. Submitting registration as guest
        post_data = {
            "category_id": [cat_singles.id],
            "guest_name": "Guest Tennis Star",
            "guest_age": "24",
            "guest_mobile": "9876543299",
            "guest_gender": "Male",
            "guest_email": "gueststar@example.com",
            "payment_method": "free",
            "tz_offset": "0",
        }
        resp_post = self.client.post(
            f"/tournaments/{tourn.url_slug}/register",
            data=post_data,
            follow_redirects=True,
        )
        self.assertEqual(resp_post.status_code, 200)
        self.assertIn(b"Registration Submitted as Guest!", resp_post.data)
        self.assertIn(b"view live leaderboards", resp_post.data)

        # 4. Verify database state
        guest_player = Player.query.filter_by(contact_number="9876543299").first()
        self.assertIsNotNone(guest_player)
        self.assertIsNone(guest_player.user_id)
        self.assertEqual(guest_player.name, "GUEST TENNIS STAR")

        reg = Registration.query.filter_by(
            tournament_id=tourn.id, player_id=guest_player.id
        ).first()
        self.assertIsNotNone(reg)
        anon_user = User.query.filter_by(username="anonymous_registrations").first()
        self.assertIsNotNone(anon_user)
        self.assertEqual(reg.user_id, anon_user.id)

    # -------------------------------------------------------------------------
    # 23. Doubles Category Entry Fee is Per Person (Multiplied by 2 for Doubles)
    # -------------------------------------------------------------------------
    def test_23_doubles_category_entry_fee_per_person_multiplied(self):
        tourn, _, cat_doubles = self._create_sample_tournament(reg_status="OPEN")
        tourn.status = "registration"
        tourn.payment_upi_id = "openchamp@okhdfcbank"
        cat_doubles.entry_fee = 500.0
        db.session.commit()

        post_data = {
            "category_id": [cat_doubles.id],
            "guest_name": "Doubles Captain",
            "guest_age": "25",
            "guest_mobile": "9876543211",
            "guest_gender": "Male",
            "guest_email": "captain@example.com",
            f"partner_name_{cat_doubles.id}": "Doubles Partner",
            f"partner_dob_{cat_doubles.id}": "1999-05-10",
            f"partner_mobile_{cat_doubles.id}": "9876543212",
            f"partner_gender_{cat_doubles.id}": "Male",
            f"partner_academy_choice_{cat_doubles.id}": "independent",
            "payment_method": "online",
            "transaction_id": "UTR1234567890",
            "tz_offset": "0",
        }
        resp = self.client.post(
            f"/tournaments/{tourn.url_slug}/register",
            data=post_data,
            follow_redirects=True,
        )
        self.assertEqual(resp.status_code, 200)

        captain_player = Player.query.filter_by(contact_number="9876543211").first()
        self.assertIsNotNone(captain_player)
        reg = Registration.query.filter_by(
            tournament_id=tourn.id, category_id=cat_doubles.id, player_id=captain_player.id
        ).first()
        self.assertIsNotNone(reg)
        self.assertEqual(reg.amount_due, 1000.0)

    # -------------------------------------------------------------------------
    # 24. Edit Tournament Description from Manage Dashboard
    # -------------------------------------------------------------------------
    def test_24_edit_tournament_description_from_manage_dashboard(self):
        self._login("organizer1")
        tourn, _, _ = self._create_sample_tournament()
        tourn.description = "Old rules and schedule"
        db.session.commit()

        updated_desc = (
            "Boys Under 12 Singles\nBoys Under 14 Singles\nMatches start at 9:00 AM sharp"
        )
        resp = self.client.post(
            f"/tournaments/{tourn.url_slug}/manage",
            data={
                "action": "update_description",
                "description": updated_desc,
                "game_info": "Tennis",
                "payment_upi_id": "tennisorg@okhdfcbank",
            },
            follow_redirects=True,
        )
        self.assertEqual(resp.status_code, 200)

        db.session.refresh(tourn)
        self.assertEqual(tourn.description, updated_desc)
        self.assertEqual(tourn.game_info, "Tennis")
        self.assertEqual(tourn.payment_upi_id, "tennisorg@okhdfcbank")

        # Verify rendered as bullet points on overview page
        view_resp = self.client.get(f"/tournaments/{tourn.url_slug}")
        self.assertIn(b"Boys Under 12 Singles", view_resp.data)
        self.assertIn(b"Boys Under 14 Singles", view_resp.data)
        self.assertIn(b"Matches start at 9:00 AM sharp", view_resp.data)

    # -------------------------------------------------------------------------
    # 25. Edit Tournament Description via Direct Route (Modal endpoint)
    # -------------------------------------------------------------------------
    def test_25_edit_tournament_description_via_direct_route(self):
        self._login("organizer1")
        tourn, _, _ = self._create_sample_tournament()

        new_desc = "Reporting time: 8:30 AM\nStrict white dress code required"
        resp = self.client.post(
            f"/tournaments/{tourn.url_slug}/edit-description",
            data={"description": new_desc},
            follow_redirects=True,
        )
        self.assertEqual(resp.status_code, 200)

        db.session.refresh(tourn)
        self.assertEqual(tourn.description, new_desc)

    # -------------------------------------------------------------------------
    # 26. Edit Tournament Description RBAC
    # -------------------------------------------------------------------------
    def test_26_edit_tournament_description_rbac(self):
        tourn, _, _ = self._create_sample_tournament()
        tourn.description = "Original Description"
        db.session.commit()

        # 1. Unauthenticated user
        self.client.get("/logout", follow_redirects=True)
        resp_unauth = self.client.post(
            f"/tournaments/{tourn.url_slug}/edit-description",
            data={"description": "Hacked description"},
        )
        self.assertIn(resp_unauth.status_code, [302, 401])
        db.session.refresh(tourn)
        self.assertEqual(tourn.description, "Original Description")

        # 2. Non-owner organizer (organizer2)
        self._login("organizer2")
        resp_other = self.client.post(
            f"/tournaments/{tourn.url_slug}/edit-description",
            data={"description": "Hacked description"},
        )
        self.assertEqual(resp_other.status_code, 403)
        db.session.refresh(tourn)
        self.assertEqual(tourn.description, "Original Description")

    # -------------------------------------------------------------------------
    # 27. Mandatory Date of Birth Derives Age and Validates Registration
    # -------------------------------------------------------------------------
    def test_27_mandatory_dob_derives_age_and_validates(self):
        tourn, cat_singles, _ = self._create_sample_tournament(reg_status="OPEN")
        tourn.status = "registration"
        db.session.commit()

        self.client.get("/logout", follow_redirects=True)
        resp_reg = self.client.get(f"/tournaments/{tourn.url_slug}/register")
        self.assertEqual(resp_reg.status_code, 200)

        # Confirm Date of Birth is mandatory and Actual age box is present
        self.assertIn(b"guest_dob", resp_reg.data)
        self.assertIn(b"Date of Birth *", resp_reg.data)
        self.assertIn(b"derived_age_box", resp_reg.data)
        # Confirm manual Age input option was removed from visible inputs
        self.assertNotIn(b'name="guest_age" class="form-input"', resp_reg.data)
        self.assertIn(b'name="guest_age" id="guest_age" value=""', resp_reg.data)

        # 1. Register with valid Date of Birth (2000-05-15)
        from datetime import date

        dob_str = "2000-05-15"
        expected_dob = date(2000, 5, 15)
        today = date.today()
        expected_age = today.year - 2000 - ((today.month, today.day) < (5, 15))

        post_data = {
            "category_id": [cat_singles.id],
            "guest_name": "Dob Verified Player",
            "guest_dob": dob_str,
            "guest_mobile": "9876500001",
            "guest_gender": "Male",
            "guest_email": "dob_player@example.com",
            "payment_method": "free",
            "tz_offset": "0",
        }
        resp_post = self.client.post(
            f"/tournaments/{tourn.url_slug}/register",
            data=post_data,
            follow_redirects=True,
        )
        self.assertEqual(resp_post.status_code, 200)
        self.assertIn(b"Registration Submitted as Guest!", resp_post.data)

        p = Player.query.filter_by(contact_number="9876500001").first()
        self.assertIsNotNone(p)
        self.assertEqual(p.dob, expected_dob)
        self.assertEqual(p.age, expected_age)

        # 2. Submitting without Date of Birth fails
        post_missing_dob = {
            "category_id": [cat_singles.id],
            "guest_name": "No Dob Player",
            "guest_mobile": "9876500002",
            "guest_gender": "Male",
            "guest_email": "nodob@example.com",
            "payment_method": "free",
            "tz_offset": "0",
        }
        resp_missing = self.client.post(
            f"/tournaments/{tourn.url_slug}/register",
            data=post_missing_dob,
            follow_redirects=True,
        )
        self.assertIn(b"Date of Birth is required.", resp_missing.data)

        # 3. Submitting future Date of Birth fails
        post_future_dob = {
            "category_id": [cat_singles.id],
            "guest_name": "Future Player",
            "guest_dob": f"{today.year + 1}-01-01",
            "guest_mobile": "9876500003",
            "guest_gender": "Male",
            "guest_email": "future@example.com",
            "payment_method": "free",
            "tz_offset": "0",
        }
        resp_future = self.client.post(
            f"/tournaments/{tourn.url_slug}/register",
            data=post_future_dob,
            follow_redirects=True,
        )
        self.assertIn(b"cannot be today or in the future", resp_future.data)

    # -------------------------------------------------------------------------
    # 28. Dynamic CSV Template per Category (with Mobile Number & Date of Birth)
    # -------------------------------------------------------------------------
    def test_28_dynamic_csv_template_with_mobile_and_dob(self):
        import csv as csv_mod
        from app.services.bulk_import_service import generate_csv_template, validate_and_parse_csv

        tourn, cat_singles, cat_doubles = self._create_sample_tournament()
        cat_team = Category(
            tournament_id=tourn.id,
            name="Surprise Team Doubles",
            format="team_doubles_championship",
            is_registration_open=True,
            registration_status="OPEN",
            entry_fee=500.0,
        )
        db.session.add(cat_team)
        db.session.commit()

        self._login("organizer1")
        manage_resp = self.client.get(f"/tournaments/{tourn.url_slug}/manage")
        self.assertEqual(manage_resp.status_code, 200)
        self.assertIn(b'import/template" data-turbo="false" download', manage_resp.data)

        resp = self.client.get(f"/tournaments/{tourn.url_slug}/import/template")
        self.assertEqual(resp.status_code, 200)

        rows = list(csv_mod.DictReader(io.StringIO(resp.data.decode("utf-8"))))
        self.assertEqual(len(rows), 3)

        # Verify Mobile Number and Date of Birth headers exist and are populated
        for r in rows:
            self.assertTrue(r.get("Mobile Number"))
            self.assertTrue(r.get("Date of Birth"))

        by_cat = {r["Tournament Category"]: r for r in rows}
        self.assertEqual(by_cat[cat_singles.name]["Registration Type"], "Singles")
        self.assertEqual(by_cat[cat_singles.name]["Doubles Partner Identifier"], "")

        self.assertEqual(by_cat[cat_doubles.name]["Registration Type"], "Doubles")
        self.assertTrue(by_cat[cat_doubles.name]["Doubles Partner Identifier"])

        self.assertEqual(by_cat[cat_team.name]["Registration Type"], "Singles")
        self.assertEqual(by_cat[cat_team.name]["Doubles Partner Identifier"], "")

        # Generated template itself should pass validation with 0 invalid/duplicate rows
        result = validate_and_parse_csv(
            tourn,
            resp.data,
            "template.csv",
            self.organizer.id,
        )
        self.assertEqual(result["valid_count"], 3, msg=result.get("preview_errors"))
        self.assertEqual(result["invalid_count"], 0)
        self.assertEqual(result["duplicate_count"], 0)

        # Fallback when tournament has 0 categories
        fallback_rows = list(csv_mod.DictReader(io.StringIO(generate_csv_template(None))))
        self.assertEqual(len(fallback_rows), 2)
        self.assertIn("Mobile Number", fallback_rows[0])
        self.assertIn("Date of Birth", fallback_rows[0])

    # -------------------------------------------------------------------------
    # 29. Bulk Import Mobile Number & Date of Birth Validation & Persistence
    # -------------------------------------------------------------------------
    def test_29_bulk_import_mobile_and_dob_validation_and_persistence(self):
        from datetime import date
        from app.services.bulk_import_service import validate_and_parse_csv, execute_import_batch

        tourn, cat_singles, _ = self._create_sample_tournament()
        csv_content = (
            "First Name,Last Name,Email,Mobile Number,Date of Birth,Gender,Academy,Tournament Category,Registration Type\n"
            f"Aarav,Mehta,aarav@example.com,9876540001,1998-04-15,Male,Independent,{cat_singles.name},Singles\n"
            f"Vivaan,Shah,vivaan@example.com,9876540002,20/05/1996,Male,Independent,{cat_singles.name},Singles\n"
            f"Bad,Dob,bad@example.com,9876540003,not-a-date,Male,Independent,{cat_singles.name},Singles\n"
            f"Future,Dob,future@example.com,9876540004,2099-01-01,Male,Independent,{cat_singles.name},Singles\n"
        )
        result = validate_and_parse_csv(
            tourn,
            csv_content.encode("utf-8"),
            "mobile_dob.csv",
            self.organizer.id,
        )
        self.assertEqual(result["valid_count"], 2)
        self.assertEqual(result["invalid_count"], 2)

        ok, msg, imported = execute_import_batch(result["batch_id"], self.organizer.id)
        self.assertTrue(ok, msg)
        self.assertEqual(imported, 2)

        p1 = Participant.query.filter_by(tournament_id=tourn.id, mobile="9876540001").first()
        self.assertIsNotNone(p1)
        self.assertEqual(p1.dob, date(1998, 4, 15))
        self.assertEqual(p1.player.dob, date(1998, 4, 15))

        p2 = Participant.query.filter_by(tournament_id=tourn.id, mobile="9876540002").first()
        self.assertIsNotNone(p2)
        self.assertEqual(p2.dob, date(1996, 5, 20))
        self.assertEqual(p2.player.dob, date(1996, 5, 20))

    # -------------------------------------------------------------------------
    # 30. Duplicate Category Registration Blocked Across Self-Reg & Manual Add
    # -------------------------------------------------------------------------
    def test_30_duplicate_category_registration_blocked_with_message(self):
        tourn, cat_singles, _ = self._create_sample_tournament()
        tourn.is_published = True
        db.session.commit()

        # 1) Guest registers for cat_singles (free category -> auto-approved)
        guest_payload = {
            "category_id": str(cat_singles.id),
            "guest_name": "Karan Patel",
            "guest_mobile": "9876599999",
            "guest_email": "karan@example.com",
            "guest_gender": "Male",
            "guest_dob": "1999-03-10",
            "payment_method": "free",
            "academy_choice": "other",
            "other_academy_name": "Ace Club",
        }
        resp1 = self.client.post(
            f"/t/{tourn.url_slug}/register", data=guest_payload, follow_redirects=True
        )
        self.assertEqual(resp1.status_code, 200)
        self.assertEqual(
            Participant.query.filter_by(tournament_id=tourn.id, category_id=cat_singles.id).count(),
            1,
        )

        # 2) Guest attempts to register again for the same category -> blocked with message
        resp2 = self.client.post(
            f"/t/{tourn.url_slug}/register", data=guest_payload, follow_redirects=True
        )
        self.assertEqual(resp2.status_code, 200)
        import html as html_lib

        html2 = html_lib.unescape(resp2.get_data(as_text=True))
        self.assertIn(
            "The player has already registered for one or more selected categories", html2
        )
        self.assertIn(cat_singles.name, html2)
        self.assertEqual(
            Participant.query.filter_by(tournament_id=tourn.id, category_id=cat_singles.id).count(),
            1,
        )

        # 3) Organizer attempts manual add_participant for same player & category -> blocked
        self._login(self.organizer.username)
        resp3 = self.client.post(
            f"/t/{tourn.url_slug}/manage",
            data={
                "action": "add_participant",
                "participant_name": "Karan Patel",
                "participant_mobile": "9876599999",
                "participant_dob": "1999-03-10",
                "participant_gender": "Male",
                "participant_academy_choice": "independent",
                "category_id": str(cat_singles.id),
            },
            follow_redirects=True,
        )
        self.assertEqual(resp3.status_code, 200)
        html3 = resp3.get_data(as_text=True)
        self.assertIn("The player has already registered for", html3)
        self.assertEqual(
            Participant.query.filter_by(tournament_id=tourn.id, category_id=cat_singles.id).count(),
            1,
        )

    def test_31_standardized_mandatory_fields_enforced(self):
        from datetime import date
        from app.services.bulk_import_service import validate_and_parse_csv

        tourn, cat_singles, _ = self._create_sample_tournament(format_status="FINALIZED")
        self._login(self.organizer.username)

        # 1. Category manage add_participant rejects missing DOB / Academy
        bad_cat_resp = self.client.post(
            f"/t/{tourn.url_slug}/categories/{cat_singles.id}/manage",
            data={
                "action": "add_participant",
                "participant_name": "Rohan Verma",
                "participant_mobile": "9876501111",
                "participant_gender": "Male",
            },
            follow_redirects=True,
        )
        self.assertEqual(bad_cat_resp.status_code, 200)
        self.assertIsNone(
            Participant.query.filter_by(category_id=cat_singles.id, mobile="9876501111").first()
        )

        # 2. Category manage add_participant succeeds with all 5 mandatory fields and derives age_category
        ok_cat_resp = self.client.post(
            f"/t/{tourn.url_slug}/categories/{cat_singles.id}/manage",
            data={
                "action": "add_participant",
                "participant_name": "Rohan Verma",
                "participant_mobile": "9876501111",
                "participant_dob": "2012-06-15",
                "participant_gender": "Male",
                "participant_academy_choice": "other",
                "participant_other_academy_name": "Baseline Academy",
            },
            follow_redirects=True,
        )
        self.assertEqual(ok_cat_resp.status_code, 200)
        part = Participant.query.filter_by(category_id=cat_singles.id, mobile="9876501111").first()
        self.assertIsNotNone(part)
        self.assertEqual(part.dob, date(2012, 6, 15))
        self.assertEqual(part.player.academy, "Baseline Academy")

        # 3. Bulk CSV import rejects missing Gender / Academy columns
        bad_csv = (
            "First Name,Last Name,Email,Mobile Number,Date of Birth,Tournament Category\n"
            f"Test,Player,test@example.com,9876502222,2000-01-01,{cat_singles.name}\n"
        )
        with self.assertRaises(ValueError):
            validate_and_parse_csv(tourn, bad_csv.encode("utf-8"), "missing_cols.csv", self.organizer.id)
