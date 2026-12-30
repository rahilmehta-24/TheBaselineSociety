import unittest
import os
import tempfile
from flask_jwt_extended import create_access_token
from app import create_app
from app.domain.models import db, User, Tournament, Category, Match, Participant


class SecurityRemediationTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.db_fd, cls.db_path = tempfile.mkstemp(suffix=".db")
        os.close(cls.db_fd)

        class TestConfig:
            TESTING = True
            SECRET_KEY = "test-secret"
            JWT_SECRET_KEY = "jwt-test-secret-key-minimum-32-bytes-long"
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
        with self.app.app_context():
            Match.query.delete()
            Participant.query.delete()
            Category.query.delete()
            Tournament.query.delete()
            User.query.delete()
            db.session.commit()

            # Admin 1 (Owner)
            self.admin1 = User(
                username="admin1",
                email="admin1@test.com",
                role="admin",
                profile_completed=True,
                completion_percentage=100,
            )
            self.admin1.set_password("pass1")
            db.session.add(self.admin1)

            # Admin 2 (Attacker / Different Tournament Owner)
            self.admin2 = User(username="admin2", email="admin2@test.com", role="admin")
            self.admin2.set_password("pass2")
            db.session.add(self.admin2)
            db.session.flush()

            # Tournament owned by Admin 1
            self.tourn = Tournament(
                name="Admin 1 Tournament", url_slug="admin-1-tourn", user_id=self.admin1.id
            )
            db.session.add(self.tourn)
            db.session.flush()

            self.cat = Category(
                tournament_id=self.tourn.id, name="Open", format="single_elimination"
            )
            db.session.add(self.cat)
            db.session.flush()

            self.match = Match(
                tournament_id=self.tourn.id,
                category_id=self.cat.id,
                round=1,
                match_number=1,
                status="scheduled",
            )
            db.session.add(self.match)
            db.session.commit()

            self.match_id = self.match.id
            self.cat_id = self.cat.id
            self.admin1_id = self.admin1.id
            self.admin2_id = self.admin2.id
            self.tourn_slug = self.tourn.url_slug

    def test_api_report_match_bola_protection(self):
        """Verify that Admin 2 cannot report or modify matches in Admin 1's tournament (BOLA prevention)"""
        with self.app.app_context():
            token_admin2 = create_access_token(identity=str(self.admin2_id))

        client = self.app.test_client()
        headers = {"Authorization": f"Bearer {token_admin2}", "Content-Type": "application/json"}
        res = client.post(
            f"/api/v1/matches/{self.match_id}/report",
            json={"action_type": "live_score", "score1": "4", "score2": "2", "lock_version": 1},
            headers=headers,
        )
        self.assertEqual(res.status_code, 403)
        self.assertIn("Forbidden", res.get_json()["message"])

    def test_api_report_match_owner_success(self):
        """Verify that Admin 1 (tournament owner) can successfully report score"""
        with self.app.app_context():
            token_admin1 = create_access_token(identity=str(self.admin1_id))

        client = self.app.test_client()
        headers = {"Authorization": f"Bearer {token_admin1}", "Content-Type": "application/json"}
        res = client.post(
            f"/api/v1/matches/{self.match_id}/report",
            json={"action_type": "live_score", "score1": "4", "score2": "2", "lock_version": 1},
            headers=headers,
        )
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.get_json()["success"])

    def test_allot_lineup_ownership_protection(self):
        """Verify that Admin 2 cannot allot lineup for Admin 1's tournament"""
        client = self.app.test_client()
        # Login as admin2
        with client.session_transaction() as sess:
            sess["user_id"] = self.admin2_id
            sess["role"] = "admin"

        res = client.post(
            f"/t/admin-1-tourn/categories/{self.cat_id}/fixtures/{self.match_id}/lineup",
            data={"r1_p1_player1": 1, "r1_p2_player1": 2},
        )
        # Should be 403 Forbidden due to check_tournament_ownership
        self.assertEqual(res.status_code, 403)

    def test_admin_create_user_superadmin_forbidden(self):
        """Verify that an admin cannot create a superadmin user via API"""
        with self.app.app_context():
            token_admin2 = create_access_token(identity=str(self.admin2_id))

        client = self.app.test_client()
        headers = {"Authorization": f"Bearer {token_admin2}", "Content-Type": "application/json"}
        res = client.post(
            "/api/v1/admin/users",
            json={
                "username": "hacked_super",
                "email": "hacked@test.com",
                "password": "Password123!",
                "role": "superadmin",
            },
            headers=headers,
        )
        self.assertEqual(res.status_code, 403)
        self.assertIn("Superadmin privileges required", res.get_json()["message"])

    def test_anonymous_registrations_account_login_rejected(self):
        """Verify that anonymous proxy user cannot be authenticated"""
        with self.app.app_context():
            anon_user = User(
                username="anonymous_registrations", email="anonymous@tourneypro.com", role="user"
            )
            anon_user.password_hash = "*disabled*"
            db.session.add(anon_user)
            db.session.commit()

        client = self.app.test_client()
        res = client.post(
            "/api/v1/auth/login",
            json={"username": "anonymous_registrations", "password": "random_unused_password_1234"},
        )
        self.assertEqual(res.status_code, 401)

    def test_payment_method_free_rejected_on_paid_category(self):
        """Verify that free payment method is rejected when category entry fee > 0"""
        with self.app.app_context():
            cat = Category.query.get(self.cat_id)
            cat.entry_fee = 150.0
            from app.domain.models import Player

            player = Player(
                user_id=self.admin1_id, name="Test Player", gender="Male", age_category="Open"
            )
            db.session.add(player)
            db.session.commit()
            player_id = player.id
            token_admin1 = create_access_token(identity=str(self.admin1_id))

        client = self.app.test_client()
        res = client.post(
            f"/api/v1/tournaments/{self.tourn_slug}/register",
            headers={"Authorization": f"Bearer {token_admin1}"},
            json={"category_id": self.cat_id, "player_id": player_id, "payment_method": "free"},
        )
        self.assertEqual(res.status_code, 400)
        self.assertIn("requires an entry fee", res.get_json()["message"])

    def test_bola_player_registration_prevented(self):
        """Verify that user cannot register a player profile owned by another user"""
        with self.app.app_context():
            from app.domain.models import Player

            victim_player = Player(
                user_id=self.admin1_id, name="Victim Player", gender="Male", age_category="Open"
            )
            db.session.add(victim_player)
            db.session.commit()
            victim_player_id = victim_player.id
            token_admin2 = create_access_token(identity=str(self.admin2_id))

        client = self.app.test_client()
        res = client.post(
            f"/api/v1/tournaments/{self.tourn_slug}/register",
            headers={"Authorization": f"Bearer {token_admin2}"},
            json={
                "category_id": self.cat_id,
                "player_id": victim_player_id,
                "payment_method": "online",
                "transaction_id": "UTR9876543210",
            },
        )
        self.assertEqual(res.status_code, 403)
        self.assertIn(
            "You may only register player profiles associated with your account",
            res.get_json()["message"],
        )

    def test_match_score_filter_xss_escaped(self):
        """Verify that match score template filters escape raw HTML/script tags"""
        with self.app.app_context():
            filt_tennis = self.app.jinja_env.filters["format_tennis_score"]
            filt_display = self.app.jinja_env.filters["display_match_score"]

            res1 = filt_tennis("<script>alert(1)</script>")
            self.assertNotIn("<script>", res1)
            self.assertIn("&lt;script&gt;", res1)

            res2 = filt_display({"score1": "<script>alert(1)</script>", "score2": "4"})
            self.assertNotIn("<script>", res2)
            self.assertIn("&lt;script&gt;", res2)

    def test_pdf_generator_safe_link_callback(self):
        """Verify that safe_pdf_link_callback blocks unsafe external or file URIs"""
        with self.app.app_context():
            from app.services.pdf.pdf_generator import safe_pdf_link_callback

            self.assertIsNone(
                safe_pdf_link_callback("http://169.254.169.254/latest/meta-data", None)
            )
            self.assertIsNone(safe_pdf_link_callback("https://malicious.test/exploit.png", None))
            self.assertIsNone(safe_pdf_link_callback("file:///etc/passwd", None))
            self.assertIsNone(safe_pdf_link_callback("../../../config.py", None))

    def test_mobile_tournament_creation_import_fixed(self):
        """Verify that POST /api/v1/tournaments imports cleanly and creates tournament"""
        with self.app.app_context():
            token_admin1 = create_access_token(identity=str(self.admin1_id))

        client = self.app.test_client()
        res = client.post(
            "/api/v1/tournaments",
            headers={"Authorization": f"Bearer {token_admin1}"},
            json={"name": "Spring Security Open"},
        )
        self.assertEqual(res.status_code, 201)
        self.assertTrue(res.get_json()["success"])

    def test_deleted_owner_account_cannot_login(self):
        """Deleted tournament owners get random passwords, deleted role, DEACTIVATED status, and cannot login."""
        with self.app.app_context():
            owner = User(username="owner_to_delete", email="own_del@test.com", role="admin")
            owner.set_password("secret123")
            owner.full_name = "Owner Name"
            owner.phone_number = "9876543210"
            db.session.add(owner)
            db.session.flush()
            owned_t = Tournament(
                name="Owned Tourney", url_slug="owned-tourney-del", user_id=owner.id
            )
            db.session.add(owned_t)
            db.session.commit()
            owner_id = owner.id
            token = create_access_token(identity=str(owner_id))

        client = self.app.test_client()
        res = client.post(
            "/api/v1/users/delete_account",
            json={"password": "secret123"},
            headers={"Authorization": f"Bearer {token}"},
        )
        self.assertEqual(res.status_code, 200)

        with self.app.app_context():
            scrubbed = db.session.get(User, owner_id)
            self.assertEqual(scrubbed.role, "deleted")
            self.assertEqual(scrubbed.account_status, "DEACTIVATED")
            self.assertIsNone(scrubbed.full_name)
            self.assertIsNone(scrubbed.phone_number)
            self.assertFalse(scrubbed.check_password("DELETED_ACCOUNT_SECURE_TOKEN_STUB"))

        # Neither old password nor legacy stub password can log in
        for pwd in ("DELETED_ACCOUNT_SECURE_TOKEN_STUB", "secret123"):
            login_res = client.post(
                "/api/v1/auth/login",
                json={"username": f"deleted_user_{owner_id}", "password": pwd},
            )
            self.assertEqual(login_res.status_code, 401)

    def test_court_login_requires_tournament_and_rate_limits(self):
        """court_login requires valid tournament slug/id and enforces rate limiting."""
        from app.domain.models import TournamentStaff
        from app.services.utils.rate_limiter import reset_rate_limit

        with self.app.app_context():
            t = db.session.get(Tournament, self.tourn.id)
            slug = t.url_slug
            staff = TournamentStaff(
                tournament_id=t.id,
                user_id=None,
                role="scorer",
                access_pin="654321",
                assigned_court="Court 1",
            )
            db.session.add(staff)
            db.session.commit()

        client = self.app.test_client()
        reset_rate_limit("api_court_login_127.0.0.1")
        try:
            # Web global score-login page tells the user to select a tournament
            web_get = client.get("/score-login")
            self.assertEqual(web_get.status_code, 200)
            self.assertIn(b"Select Tournament", web_get.data)

            # Missing slug / tournament_id -> 400
            res_missing = client.post("/api/v1/auth/court-login", json={"pin": "654321"})
            self.assertEqual(res_missing.status_code, 400)

            # Wrong slug -> 404 (never searches across other tournaments)
            res_wrong_slug = client.post(
                "/api/v1/auth/court-login",
                json={"pin": "654321", "slug": "non-existent-slug"},
            )
            self.assertEqual(res_wrong_slug.status_code, 404)

            # Brute-force attempts -> 429 after 10 total requests (2 above + 8 here)
            for _ in range(8):
                r = client.post(
                    "/api/v1/auth/court-login", json={"pin": "000000", "slug": slug}
                )
                self.assertEqual(r.status_code, 401)
            r_blocked = client.post(
                "/api/v1/auth/court-login", json={"pin": "000000", "slug": slug}
            )
            self.assertEqual(r_blocked.status_code, 429)
        finally:
            reset_rate_limit("api_court_login_127.0.0.1")

    def test_check_academy_access_active_and_admin_roles(self):
        """check_academy_access filters on ACTIVE membership and allows head_coach (not coach) for admin."""
        from werkzeug.exceptions import Forbidden
        from app.core.security import check_academy_access
        from app.domain.models import Academy, AcademyMember

        with self.app.app_context():
            owner = User(username="acad_owner_sec", email="acad_owner_sec@test.com", role="user")
            owner.set_password("pw")
            head_coach = User(username="acad_hc_sec", email="acad_hc_sec@test.com", role="user")
            head_coach.set_password("pw")
            coach = User(username="acad_coach_sec", email="acad_coach_sec@test.com", role="user")
            coach.set_password("pw")
            removed = User(username="acad_rem_sec", email="acad_rem_sec@test.com", role="user")
            removed.set_password("pw")
            db.session.add_all([owner, head_coach, coach, removed])
            db.session.flush()

            acad = Academy(name="Sec Academy", url_slug="sec-academy", owner_id=owner.id, status="ACTIVE")
            db.session.add(acad)
            db.session.flush()

            db.session.add_all(
                [
                    AcademyMember(
                        academy_id=acad.id, user_id=head_coach.id, role="manager", membership_status="ACTIVE"
                    ),
                    AcademyMember(
                        academy_id=acad.id, user_id=coach.id, role="coach", membership_status="ACTIVE"
                    ),
                    AcademyMember(
                        academy_id=acad.id, user_id=removed.id, role="admin", membership_status="TRANSFERRED"
                    ),
                ]
            )
            db.session.commit()
            acad_id, hc_id, coach_id, rem_id = acad.id, head_coach.id, coach.id, removed.id

        with self.app.test_request_context("/"):
            from flask import g, session

            acad = db.session.get(Academy, acad_id)

            g.pop("current_user", None)
            session["user_id"] = hc_id
            self.assertTrue(check_academy_access(acad, require_admin=True))

            g.pop("current_user", None)
            session["user_id"] = coach_id
            self.assertTrue(check_academy_access(acad, require_admin=False))
            with self.assertRaises(Forbidden):
                check_academy_access(acad, require_admin=True)

            g.pop("current_user", None)
            session["user_id"] = rem_id
            with self.assertRaises(Forbidden):
                check_academy_access(acad, require_admin=False)

    def test_api_report_match_rejects_invalid_winner_id(self):
        """POST /api/v1/matches/<id>/report rejects winner_id not in match participants."""
        with self.app.app_context():
            token_admin1 = create_access_token(identity=str(self.admin1_id))

        client = self.app.test_client()
        for bad_winner in (999999, "not-an-int"):
            res = client.post(
                f"/api/v1/matches/{self.match_id}/report",
                headers={"Authorization": f"Bearer {token_admin1}"},
                json={
                    "action_type": "complete_match",
                    "score1": "6",
                    "score2": "4",
                    "winner_id": bad_winner,
                },
            )
            self.assertEqual(res.status_code, 400)

    def test_revoked_jwt_blocked_centrally_and_match_score_revision_history(self):
        """Deleted/deactivated JWTs are blocked centrally; MatchScoreRevision stores previous score."""
        from app.domain.models import MatchScoreRevision

        with self.app.app_context():
            u = User(username="revoked_jwt_u", email="revoked_jwt@test.com", role="user")
            u.set_password("pw")
            db.session.add(u)
            p1 = Participant(tournament_id=self.tourn.id, category_id=self.cat.id, name="P1 REV")
            p2 = Participant(tournament_id=self.tourn.id, category_id=self.cat.id, name="P2 REV")
            db.session.add_all([p1, p2])
            db.session.flush()
            m = db.session.get(Match, self.match_id)
            m.participant1_id = p1.id
            m.participant2_id = p2.id
            db.session.commit()
            uid = u.id
            tok = create_access_token(identity=str(uid))
            token_admin1 = create_access_token(identity=str(self.admin1_id))
            p1_id = p1.id

        client = self.app.test_client()
        # Deactivate user -> existing JWT must be rejected on /tournaments POST
        with self.app.app_context():
            u = db.session.get(User, uid)
            u.role = "deleted"
            u.account_status = "DEACTIVATED"
            db.session.commit()

        res_revoked = client.post(
            "/api/v1/tournaments",
            headers={"Authorization": f"Bearer {tok}"},
            json={"name": "Revoked Should Fail"},
        )
        self.assertEqual(res_revoked.status_code, 401)

        # Unknown action_type -> 400 (not 500)
        res_bad_action = client.post(
            f"/api/v1/matches/{self.match_id}/report",
            headers={"Authorization": f"Bearer {token_admin1}"},
            json={"action_type": "non_existent_action"},
        )
        self.assertEqual(res_bad_action.status_code, 400)

        # Complete match, then revise score -> MatchScoreRevision keeps old score
        res_complete = client.post(
            f"/api/v1/matches/{self.match_id}/report",
            headers={"Authorization": f"Bearer {token_admin1}"},
            json={
                "action_type": "complete_match",
                "score1": "6",
                "score2": "2",
                "winner_id": p1_id,
                "lock_version": 1,
            },
        )
        self.assertEqual(res_complete.status_code, 200)

        res_revise = client.post(
            f"/api/v1/matches/{self.match_id}/report",
            headers={"Authorization": f"Bearer {token_admin1}"},
            json={
                "action_type": "complete_match",
                "score1": "6",
                "score2": "4",
                "winner_id": p1_id,
                "lock_version": 2,
            },
        )
        self.assertEqual(res_revise.status_code, 200)

        with self.app.app_context():
            rev = (
                MatchScoreRevision.query.filter_by(match_id=self.match_id)
                .order_by(MatchScoreRevision.id.desc())
                .first()
            )
            self.assertIsNotNone(rev)
            self.assertEqual(rev.previous_score1, "6")
            self.assertEqual(rev.previous_score2, "2")
            self.assertEqual(rev.new_score1, "6")
            self.assertEqual(rev.new_score2, "4")

    def test_csv_import_partial_blocked_and_player_pii_scrubbed_on_delete(self):
        """PARTIAL CSV batches cannot be re-confirmed; delete_account scrubs Player PII and keeps FKs intact."""
        from datetime import date
        from app.domain.models import AcademyApplication, ParticipantImportBatch, Player
        from app.services.bulk_import_service import execute_import_batch

        with self.app.app_context():
            batch = ParticipantImportBatch(
                tournament_id=self.tourn.id,
                user_id=self.admin1_id,
                filename="test.csv",
                file_hash="abc123",
                total_rows=1,
                valid_rows=1,
                invalid_rows=0,
                duplicate_rows=0,
                imported_rows=0,
                status="PARTIAL",
            )
            db.session.add(batch)

            u = User(username="del_fk_user", email="delfk@test.com", role="user")
            u.set_password("pw")
            db.session.add(u)
            db.session.flush()
            pl = Player(
                user_id=u.id,
                name="REAL PLAYER NAME",
                email="delfk@test.com",
                contact_number="9876543210",
                dob=date(1998, 5, 12),
                emergency_contact_name="Emergency Contact",
                emergency_contact_phone="9123456789",
            )
            app_req = AcademyApplication(
                applicant_id=u.id,
                name="My Academy",
                contact_email="acad@test.com",
            )
            db.session.add_all([pl, app_req])
            db.session.commit()
            batch_id, uid, pid = batch.id, u.id, pl.id
            tok = create_access_token(identity=str(uid))

            ok, msg, count = execute_import_batch(batch_id, self.admin1_id)
            self.assertFalse(ok)
            self.assertEqual(count, 0)

        client = self.app.test_client()
        res_del = client.post(
            "/api/v1/users/delete_account",
            json={"password": "pw"},
            headers={"Authorization": f"Bearer {tok}"},
        )
        self.assertEqual(res_del.status_code, 200)

        with self.app.app_context():
            p_reloaded = db.session.get(Player, pid)
            self.assertNotIn("REAL PLAYER", p_reloaded.name)
            self.assertIsNone(p_reloaded.contact_number)
            self.assertIsNone(p_reloaded.dob)
            self.assertIsNone(p_reloaded.emergency_contact_name)
            self.assertIsNone(p_reloaded.emergency_contact_phone)

    def test_tournament_fee_zero_courts_format_and_superadmin_activate(self):
        """Free tournaments keep entry_fee=0, venue != court_names, invalid format rejected, superadmin not demoted."""
        with self.app.app_context():
            sa = User(username="sa_keep_role", email="sa_keep@test.com", role="superadmin")
            sa.set_password("pw")
            db.session.add(sa)
            db.session.commit()
            sa_id = sa.id
            sa_tok = create_access_token(identity=str(sa_id))
            admin_tok = create_access_token(identity=str(self.admin1_id))

        client = self.app.test_client()
        # Free tournament with venue
        res_create = client.post(
            "/api/v1/tournaments",
            headers={"Authorization": f"Bearer {admin_tok}"},
            json={"name": "Free Open", "entry_fee": 0, "venue": "Central Club", "num_courts": 3},
        )
        self.assertEqual(res_create.status_code, 201)
        slug = res_create.get_json()["tournament"]["slug"]

        with self.app.app_context():
            t = Tournament.query.filter_by(url_slug=slug).first()
            self.assertEqual(t.categories[0].entry_fee, 0.0)
            self.assertNotEqual(t.court_names, "Central Club")
            self.assertIn("Court 1", t.court_names)
            cat_id = t.categories[0].id

        # Invalid format rejected
        res_bad_fmt = client.post(
            f"/api/v1/tournaments/{slug}/categories/{cat_id}/format",
            headers={"Authorization": f"Bearer {admin_tok}"},
            json={"format": "bogus_format"},
        )
        self.assertEqual(res_bad_fmt.status_code, 400)

        # Superadmin calling /organizer/activate stays superadmin
        res_act = client.post(
            "/api/v1/organizer/activate",
            headers={"Authorization": f"Bearer {sa_tok}"},
            json={"organization_name": "SA Club", "agreed_terms": True},
        )
        self.assertEqual(res_act.status_code, 200)
        with self.app.app_context():
            self.assertEqual(db.session.get(User, sa_id).role, "superadmin")

    def test_registration_player2_auth_rejection_cleanup_and_missing_organizer_email(self):
        """player2_id ownership enforced, rejecting approved reg removes participant, missing organizer email doesn't crash."""
        from app.domain.models import Player, Registration
        from app.services.email_service import notify_registration_created, notify_registration_status_update

        with self.app.app_context():
            u1 = User(username="reg_u1", email="reg_u1@test.com", role="user")
            u1.set_password("pw")
            u2 = User(username="reg_u2", email="reg_u2@test.com", role="user")
            u2.set_password("pw")
            db.session.add_all([u1, u2])
            db.session.flush()

            p_u1 = Player(user_id=u1.id, name="USER ONE PLAYER", email="reg_u1@test.com", contact_number="9876543210")
            p_u2 = Player(user_id=u2.id, name="USER TWO PLAYER", email="reg_u2@test.com", contact_number="9876543211")
            db.session.add_all([p_u1, p_u2])

            orphan_t = Tournament(name="Orphan Tourney", url_slug="orphan-tourney-email", user_id=None)
            db.session.add(orphan_t)
            db.session.flush()
            orphan_cat = Category(tournament_id=orphan_t.id, name="Singles", format="single_elimination", entry_fee=0.0)
            db.session.add(orphan_cat)
            db.session.flush()

            reg_orphan = Registration(
                tournament_id=orphan_t.id,
                category_id=orphan_cat.id,
                user_id=u1.id,
                player_id=p_u1.id,
                status="pending",
                payment_method="free",
                payment_status="paid",
            )
            db.session.add(reg_orphan)
            db.session.commit()

            u1_tok = create_access_token(identity=str(u1.id))
            admin_tok = create_access_token(identity=str(self.admin1_id))
            p_u1_id, p_u2_id, reg_orphan_id = p_u1.id, p_u2.id, reg_orphan.id

            # Missing organizer email notifications should not raise AttributeError
            notify_registration_created(reg_orphan_id)
            notify_registration_status_update(reg_orphan_id, "approved")

        client = self.app.test_client()
        # Attaching someone else's player2_id -> 403
        res_p2 = client.post(
            f"/api/v1/tournaments/{self.tourn.url_slug}/register",
            headers={"Authorization": f"Bearer {u1_tok}"},
            json={
                "category_id": self.cat.id,
                "player_id": p_u1_id,
                "player2_id": p_u2_id,
                "payment_method": "free",
            },
        )
        self.assertEqual(res_p2.status_code, 403)

        # Approving then rejecting removes Participant from category
        with self.app.app_context():
            t = db.session.get(Tournament, self.tourn.id)
            reg_own = Registration(
                tournament_id=t.id,
                category_id=self.cat.id,
                user_id=db.session.get(Player, p_u1_id).user_id,
                player_id=p_u1_id,
                status="pending",
                payment_method="free",
                payment_status="paid",
            )
            db.session.add(reg_own)
            db.session.commit()
            reg_own_id = reg_own.id

        res_app = client.post(
            f"/api/v1/registrations/{reg_own_id}/review",
            headers={"Authorization": f"Bearer {admin_tok}"},
            json={"status": "approved"},
        )
        self.assertEqual(res_app.status_code, 200)

        res_rej = client.post(
            f"/api/v1/registrations/{reg_own_id}/review",
            headers={"Authorization": f"Bearer {admin_tok}"},
            json={"status": "rejected", "reason": "Withdrawn"},
        )
        self.assertEqual(res_rej.status_code, 200)
        with self.app.app_context():
            self.assertIsNone(
                Participant.query.filter_by(
                    tournament_id=self.tourn.id, category_id=self.cat.id, player_id=p_u1_id
                ).first()
            )

    def test_court_pin_scoped_token_venue_name_deletion_tokens_and_unowned_partner(self):
        """PIN tokens cannot impersonate staff.user_id or hit non-scoring endpoints; venue_name saved; tokens/Participant scrubbed; unowned player2_id rejected."""
        from datetime import date
        from flask_jwt_extended import decode_token
        from app.domain.models import Player, Registration, TournamentStaff

        with self.app.app_context():
            staff_user = User(
                username="pin_linked_staff",
                email="pin_linked@test.com",
                role="user",
                email_verification_token="verify-tok-123",
                password_reset_token="reset-tok-123",
            )
            staff_user.set_password("pw")
            db.session.add(staff_user)
            db.session.flush()

            staff_player = Player(
                user_id=staff_user.id,
                name="PIN STAFF PLAYER",
                email="pin_linked@test.com",
                contact_number="9876543210",
                dob=date(1995, 3, 15),
            )
            guest_player = Player(
                user_id=None,
                name="UNOWNED GUEST PARTNER",
                email="guest_p2@test.com",
                contact_number="9876543212",
            )
            db.session.add_all([staff_player, guest_player])
            db.session.flush()

            t = db.session.get(Tournament, self.tourn.id)
            staff = TournamentStaff(
                tournament_id=t.id,
                user_id=staff_user.id,
                role="scorer",
                access_pin="778899",
                assigned_court="Court 1",
            )
            part_staff = Participant(
                tournament_id=t.id,
                category_id=self.cat.id,
                player_id=staff_player.id,
                name="PIN STAFF PLAYER",
                email="pin_linked@test.com",
                mobile="9876543210",
                dob=date(1995, 3, 15),
            )
            db.session.add_all([staff, part_staff])
            db.session.commit()

            slug = t.url_slug
            staff_id = staff.id
            staff_uid = staff_user.id
            staff_pid = staff_player.id
            guest_pid = guest_player.id
            part_staff_id = part_staff.id
            staff_user_tok = create_access_token(identity=str(staff_uid))
            admin_tok = create_access_token(identity=str(self.admin1_id))

        client = self.app.test_client()
        # 1. PIN login for staff with user_id issues court_staff_<id> (never user_id)
        pin_res = client.post(
            "/api/v1/auth/court-login",
            json={"pin": "778899", "slug": slug},
        )
        self.assertEqual(pin_res.status_code, 200)
        pin_tok = pin_res.get_json()["access_token"]
        with self.app.app_context():
            decoded = decode_token(pin_tok)
            self.assertEqual(decoded["sub"], f"court_staff_{staff_id}")

        # PIN token blocked on delete_account and tournaments
        self.assertEqual(
            client.post(
                "/api/v1/users/delete_account",
                headers={"Authorization": f"Bearer {pin_tok}"},
            ).status_code,
            401,
        )
        self.assertEqual(
            client.post(
                "/api/v1/tournaments",
                headers={"Authorization": f"Bearer {pin_tok}"},
                json={"name": "Should Fail"},
            ).status_code,
            401,
        )

        # PIN token allowed on report_match when staff.user_id is not in match
        with self.app.app_context():
            m = db.session.get(Match, self.match_id)
            m.court_name = "Court 1"
            db.session.commit()
        self.assertEqual(
            client.post(
                f"/api/v1/matches/{self.match_id}/report",
                headers={"Authorization": f"Bearer {pin_tok}"},
                json={"action_type": "live_score", "score1": "2", "score2": "1", "lock_version": 1},
            ).status_code,
            200,
        )

        # Conflict of interest still enforced when staff.user_id is a participant in the match
        with self.app.app_context():
            m = db.session.get(Match, self.match_id)
            m.participant1_id = part_staff_id
            db.session.commit()
        self.assertEqual(
            client.post(
                f"/api/v1/matches/{self.match_id}/report",
                headers={"Authorization": f"Bearer {pin_tok}"},
                json={"action_type": "live_score", "score1": "3", "score2": "1", "lock_version": 2},
            ).status_code,
            403,
        )

        # 2. Unowned player2_id (user_id=None) rejected -> 403
        self.assertEqual(
            client.post(
                f"/api/v1/tournaments/{slug}/register",
                headers={"Authorization": f"Bearer {staff_user_tok}"},
                json={
                    "category_id": self.cat.id,
                    "player_id": staff_pid,
                    "player2_id": guest_pid,
                    "payment_method": "free",
                },
            ).status_code,
            403,
        )

        # 3. Venue saved as venue_name and returned by GET /tournaments (no court_names fallback)
        res_v = client.post(
            "/api/v1/tournaments",
            headers={"Authorization": f"Bearer {admin_tok}"},
            json={"name": "Venue Test Open", "venue": "Grand Slam Arena", "num_courts": 2},
        )
        self.assertEqual(res_v.status_code, 201)
        list_res = client.get("/api/v1/tournaments")
        self.assertEqual(list_res.status_code, 200)
        venues = {item["name"]: item["venue"] for item in list_res.get_json()["tournaments"]}
        self.assertEqual(venues["Venue Test Open"], "Grand Slam Arena")
        self.assertNotEqual(venues["Admin 1 Tournament"], "Court 1, Court 2")

        # 4. Account deletion scrubs Participant PII and User tokens
        with self.app.app_context():
            db.session.add(
                Registration(
                    tournament_id=self.tourn.id,
                    category_id=self.cat.id,
                    user_id=staff_uid,
                    player_id=staff_pid,
                    status="approved",
                    payment_method="free",
                    payment_status="paid",
                )
            )
            db.session.commit()

        self.assertEqual(
            client.post(
                "/api/v1/users/delete_account",
                json={"password": "pw"},
                headers={"Authorization": f"Bearer {staff_user_tok}"},
            ).status_code,
            200,
        )
        with self.app.app_context():
            u_del = db.session.get(User, staff_uid)
            self.assertIsNone(u_del.email_verification_token)
            self.assertIsNone(u_del.password_reset_token)
            p_del = db.session.get(Participant, part_staff_id)
            self.assertNotIn("PIN STAFF PLAYER", p_del.name)
            self.assertIsNone(p_del.email)
            self.assertIsNone(p_del.mobile)
            self.assertIsNone(p_del.dob)

    def test_doubles_partner_deletion_private_api_reopen_match_pin_editor_csv_siblings_age_cors(self):
        """Regression tests for doubles partner scrub, private/unpublished API gating, 409 reopen, PIN editor, CSV siblings, age <= limit, and CORS PATCH."""
        from datetime import date
        from app.domain.constants import get_eligible_age_categories
        from app.domain.models import (
            MatchScoreRevision,
            ParticipantImportBatch,
            Player,
            Registration,
            TournamentStaff,
        )
        from app.services.bulk_import_service import execute_import_batch

        with self.app.app_context():
            # 1. Junior age <= limit
            dob_12 = date(date.today().year - 12, 1, 1)
            self.assertIn("Under 12", get_eligible_age_categories(dob_12))

            # 2. Doubles partner deletion scrubs Participant.name and Registration partner fields
            p_main_u = User(username="dbl_main", email="dbl_main@test.com", role="user")
            p_main_u.set_password("pw")
            p_part_u = User(username="dbl_part", email="dbl_part@test.com", role="user")
            p_part_u.set_password("pw")
            db.session.add_all([p_main_u, p_part_u])
            db.session.flush()

            pl_main = Player(user_id=p_main_u.id, name="ALICE MAIN", email="dbl_main@test.com")
            pl_part = Player(user_id=p_part_u.id, name="BOB PARTNER", email="dbl_part@test.com")
            db.session.add_all([pl_main, pl_part])
            db.session.flush()

            dbl_part = Participant(
                tournament_id=self.tourn.id,
                category_id=self.cat.id,
                player_id=pl_main.id,
                player2_id=pl_part.id,
                name="ALICE MAIN / BOB PARTNER",
                partner_name="BOB PARTNER",
                partner_mobile="9876543210",
            )
            dbl_reg = Registration(
                tournament_id=self.tourn.id,
                category_id=self.cat.id,
                user_id=p_main_u.id,
                player_id=pl_main.id,
                player2_id=pl_part.id,
                partner_name="BOB PARTNER",
                partner_mobile="9876543210",
                status="approved",
                payment_method="free",
                payment_status="paid",
            )
            db.session.add_all([dbl_part, dbl_reg])

            # 3. Private & unpublished tournaments
            priv_t = Tournament(
                name="Secret Tourney",
                url_slug="secret-tourney-api",
                user_id=self.admin1_id,
                is_private=True,
                is_published=False,
            )
            db.session.add(priv_t)
            db.session.flush()
            priv_cat = Category(
                tournament_id=priv_t.id, name="Secret Cat", format="single_elimination"
            )
            db.session.add(priv_cat)

            # 4. CSV siblings sharing parent phone/email
            import json

            batch = ParticipantImportBatch(
                tournament_id=self.tourn.id,
                user_id=self.admin1_id,
                filename="siblings.csv",
                file_hash="sib123",
                total_rows=2,
                valid_rows=2,
                invalid_rows=0,
                duplicate_rows=0,
                imported_rows=0,
                status="PENDING_CONFIRMATION",
                error_data=json.dumps(
                    {
                        "errors": [],
                        "valid": [
                            {
                                "category_id": self.cat.id,
                                "full_name": "SIBLING ONE",
                                "email": "parent@test.com",
                                "phone": "9998887776",
                                "dob": "2012-05-01",
                                "gender": "Male",
                                "academy": "Test Acad",
                            },
                            {
                                "category_id": self.cat.id,
                                "full_name": "SIBLING TWO",
                                "email": "parent@test.com",
                                "phone": "9998887776",
                                "dob": "2014-08-01",
                                "gender": "Female",
                                "academy": "Test Acad",
                            },
                        ],
                    }
                ),
            )
            db.session.add(batch)
            db.session.commit()

            ok, _, count = execute_import_batch(batch.id, self.admin1_id)
            self.assertTrue(ok)
            self.assertEqual(count, 2)
            self.assertEqual(Player.query.filter_by(email="parent@test.com").count(), 2)

            part_u_tok = create_access_token(identity=str(p_part_u.id))
            admin_tok = create_access_token(identity=str(self.admin1_id))
            dbl_part_id, dbl_reg_id, priv_cat_id = dbl_part.id, dbl_reg.id, priv_cat.id

        client = self.app.test_client()
        # Delete partner -> Participant.name reverts to primary player, Registration partner cleared
        self.assertEqual(
            client.post(
                "/api/v1/users/delete_account",
                json={"password": "pw"},
                headers={"Authorization": f"Bearer {part_u_tok}"},
            ).status_code,
            200,
        )
        with self.app.app_context():
            dp = db.session.get(Participant, dbl_part_id)
            dr = db.session.get(Registration, dbl_reg_id)
            self.assertEqual(dp.name, "ALICE MAIN")
            self.assertIsNone(dp.partner_name)
            self.assertIsNone(dp.partner_mobile)
            self.assertIsNone(dr.partner_name)
            self.assertIsNone(dr.partner_mobile)

        # Private tournament hidden from public list & endpoints, visible to owner
        pub_list = client.get("/api/v1/tournaments").get_json()["tournaments"]
        self.assertNotIn("Secret Tourney", [x["name"] for x in pub_list])
        self.assertEqual(client.get("/api/v1/tournaments/secret-tourney-api").status_code, 403)
        self.assertEqual(
            client.get(f"/api/v1/tournaments/secret-tourney-api/categories/{priv_cat_id}").status_code,
            403,
        )
        self.assertEqual(
            client.get("/api/v1/tournaments/secret-tourney-api/order-of-play").status_code, 403
        )
        self.assertEqual(
            client.get(f"/api/v1/categories/{priv_cat_id}/standings").status_code, 403
        )
        self.assertEqual(
            client.get(f"/api/v1/matches/category/{priv_cat_id}").status_code, 403
        )
        self.assertEqual(client.get("/api/v1/live/secret-tourney-api/scores").status_code, 403)
        self.assertEqual(
            client.get(
                "/api/v1/tournaments/secret-tourney-api",
                headers={"Authorization": f"Bearer {admin_tok}"},
            ).status_code,
            200,
        )

        # CORS includes PATCH
        cors_res = client.options(
            "/api/v1/tournaments",
            headers={"Origin": "http://localhost:3000"},
        )
        self.assertIn("PATCH", cors_res.headers.get("Access-Control-Allow-Methods", ""))

        # Complete match -> reopening with pending/live_score returns 409; PIN edit records edited_by_id
        with self.app.app_context():
            m = db.session.get(Match, self.match_id)
            p1 = Participant(tournament_id=self.tourn.id, category_id=self.cat.id, name="M P1")
            p2 = Participant(tournament_id=self.tourn.id, category_id=self.cat.id, name="M P2")
            db.session.add_all([p1, p2])
            db.session.flush()
            m.participant1_id = p1.id
            m.participant2_id = p2.id
            pin_staff = TournamentStaff(
                tournament_id=self.tourn.id,
                user_id=self.admin1_id,
                role="official",
                access_pin="889900",
            )
            db.session.add(pin_staff)
            db.session.commit()
            p1_id = p1.id

        pin_tok = client.post(
            "/api/v1/auth/court-login",
            json={"pin": "889900", "slug": "admin-1-tourn"},
        ).get_json()["access_token"]

        self.assertEqual(
            client.post(
                f"/api/v1/matches/{self.match_id}/report",
                headers={"Authorization": f"Bearer {pin_tok}"},
                json={"action_type": "complete_match", "score1": "6", "score2": "1", "winner_id": p1_id, "lock_version": 1},
            ).status_code,
            200,
        )
        self.assertEqual(
            client.post(
                f"/api/v1/matches/{self.match_id}/report",
                headers={"Authorization": f"Bearer {pin_tok}"},
                json={"action_type": "pending", "lock_version": 2},
            ).status_code,
            409,
        )
        self.assertEqual(
            client.post(
                f"/api/v1/matches/{self.match_id}/report",
                headers={"Authorization": f"Bearer {pin_tok}"},
                json={"action_type": "live_score", "score1": "6", "score2": "2", "lock_version": 2},
            ).status_code,
            409,
        )
        self.assertEqual(
            client.post(
                f"/api/v1/matches/{self.match_id}/report",
                headers={"Authorization": f"Bearer {pin_tok}"},
                json={"action_type": "complete_match", "score1": "6", "score2": "3", "winner_id": p1_id, "lock_version": 2},
            ).status_code,
            200,
        )
        with self.app.app_context():
            rev = (
                MatchScoreRevision.query.filter_by(match_id=self.match_id)
                .order_by(MatchScoreRevision.id.desc())
                .first()
            )
            self.assertEqual(rev.edited_by_id, self.admin1_id)

    def test_csv_dob_fallback_pin_private_read_stats_no_double_count_and_unpublished_draw(self):
        """Regression tests for CSV name+DOB matching, PIN read access on private tournaments, no stats double-counting on edit, and draw_published gating."""
        import json
        from datetime import date
        from app.domain.models import ParticipantImportBatch, Player, TournamentStaff
        from app.services.bulk_import_service import execute_import_batch

        with self.app.app_context():
            # 1. Two different RAHUL SHAHs with different DOBs -> 2 Player records
            batch = ParticipantImportBatch(
                tournament_id=self.tourn.id,
                user_id=self.admin1_id,
                filename="namesakes.csv",
                file_hash="name123",
                total_rows=2,
                valid_rows=2,
                invalid_rows=0,
                duplicate_rows=0,
                imported_rows=0,
                status="PENDING_CONFIRMATION",
                error_data=json.dumps(
                    {
                        "errors": [],
                        "valid": [
                            {
                                "category_id": self.cat.id,
                                "full_name": "RAHUL SHAH",
                                "email": "",
                                "phone": "",
                                "dob": "1995-01-10",
                                "gender": "Male",
                                "academy": "Acad A",
                            },
                            {
                                "category_id": self.cat.id,
                                "full_name": "RAHUL SHAH",
                                "email": "",
                                "phone": "",
                                "dob": "2002-07-20",
                                "gender": "Male",
                                "academy": "Acad B",
                            },
                        ],
                    }
                ),
            )
            db.session.add(batch)
            db.session.commit()
            ok, _, count = execute_import_batch(batch.id, self.admin1_id)
            self.assertTrue(ok)
            self.assertEqual(count, 2)
            self.assertEqual(Player.query.filter_by(name="RAHUL SHAH").count(), 2)

            # 2. Private tournament + PIN token
            priv_t = Tournament(
                name="PIN Private Open",
                url_slug="pin-private-open",
                user_id=self.admin1_id,
                is_private=True,
                is_published=False,
            )
            db.session.add(priv_t)
            db.session.flush()
            priv_cat = Category(
                tournament_id=priv_t.id,
                name="Priv Cat",
                format="single_elimination",
                draw_published=False,
            )
            db.session.add(priv_cat)
            db.session.flush()
            priv_staff = TournamentStaff(
                tournament_id=priv_t.id,
                user_id=None,
                role="scorer",
                access_pin="112233",
            )
            db.session.add(priv_staff)

            # 3. Match with real players for stats double-count test
            pl1 = Player(name="STAT P1", email="sp1@test.com", dob=date(1999, 1, 1))
            pl2 = Player(name="STAT P2", email="sp2@test.com", dob=date(1999, 2, 2))
            db.session.add_all([pl1, pl2])
            db.session.flush()
            pt1 = Participant(
                tournament_id=self.tourn.id, category_id=self.cat.id, player_id=pl1.id, name="STAT P1"
            )
            pt2 = Participant(
                tournament_id=self.tourn.id, category_id=self.cat.id, player_id=pl2.id, name="STAT P2"
            )
            db.session.add_all([pt1, pt2])
            db.session.flush()
            m = db.session.get(Match, self.match_id)
            m.participant1_id = pt1.id
            m.participant2_id = pt2.id
            m.status = "pending"
            m.winner_id = None
            db.session.commit()

            priv_cat_id = priv_cat.id
            pt1_id, pt2_id = pt1.id, pt2.id
            pl1_id, pl2_id = pl1.id, pl2.id
            admin_tok = create_access_token(identity=str(self.admin1_id))

        client = self.app.test_client()
        pin_tok = client.post(
            "/api/v1/auth/court-login",
            json={"pin": "112233", "slug": "pin-private-open"},
        ).get_json()["access_token"]

        # PIN token allowed on its own private tournament's OOP, matches, and live scores
        self.assertEqual(
            client.get(
                "/api/v1/tournaments/pin-private-open/order-of-play",
                headers={"Authorization": f"Bearer {pin_tok}"},
            ).status_code,
            200,
        )
        self.assertEqual(
            client.get(
                f"/api/v1/matches/category/{priv_cat_id}",
                headers={"Authorization": f"Bearer {pin_tok}"},
            ).status_code,
            200,
        )
        self.assertEqual(
            client.get(
                "/api/v1/live/pin-private-open/scores",
                headers={"Authorization": f"Bearer {pin_tok}"},
            ).status_code,
            200,
        )
        # PIN token still blocked on other endpoints and unpublished public draws
        self.assertEqual(
            client.post(
                "/api/v1/users/delete_account",
                headers={"Authorization": f"Bearer {pin_tok}"},
            ).status_code,
            401,
        )
        self.assertEqual(client.get(f"/api/v1/matches/category/{self.cat.id}").status_code, 403)

        # Complete match -> edit score & flip winner -> matches_played stays 1, win/loss flips
        self.assertEqual(
            client.post(
                f"/api/v1/matches/{self.match_id}/report",
                headers={"Authorization": f"Bearer {admin_tok}"},
                json={"action_type": "complete_match", "score1": "6", "score2": "2", "winner_id": pt1_id, "lock_version": 1},
            ).status_code,
            200,
        )
        self.assertEqual(
            client.post(
                f"/api/v1/matches/{self.match_id}/report",
                headers={"Authorization": f"Bearer {admin_tok}"},
                json={"action_type": "complete_match", "score1": "2", "score2": "6", "winner_id": pt2_id, "lock_version": 2},
            ).status_code,
            200,
        )
        with self.app.app_context():
            p1_db = db.session.get(Player, pl1_id)
            p2_db = db.session.get(Player, pl2_id)
            self.assertEqual(p1_db.matches_played, 1)
            self.assertEqual(p1_db.matches_won, 0)
            self.assertEqual(p1_db.matches_lost, 1)
            self.assertEqual(p2_db.matches_played, 1)
            self.assertEqual(p2_db.matches_won, 1)
            self.assertEqual(p2_db.matches_lost, 0)


if __name__ == "__main__":
    unittest.main()
