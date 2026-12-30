import unittest
from datetime import date
from unittest.mock import patch

from app import create_app, db
from app.domain.models import (
    Category,
    Match,
    Participant,
    Player,
    Registration,
    Tournament,
    TournamentStaff,
    User,
)
from app.services.user_service import register_user, verify_user_email
from config import TestingConfig, validate_production_config


class SecurityAuditRemediationTestCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestingConfig)
        self.client = self.app.test_client()
        self.ctx = self.app.app_context()
        self.ctx.push()
        db.create_all()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.ctx.pop()

    def _api_login(self, username, password):
        u = User.query.filter(
            db.or_(
                db.func.lower(User.username) == username.lower(),
                db.func.lower(User.email) == username.lower(),
            )
        ).first()
        if u and not u.is_email_verified:
            u.is_email_verified = True
            db.session.commit()
        return self.client.post(
            "/api/v1/auth/login",
            json={"username": username, "password": password},
        )

    # ------------------------------------------------------------------
    # Critical 1: Self-promotion & Player PII exposure
    # ------------------------------------------------------------------
    def test_c1_organizer_activation_does_not_promote_to_admin_and_hides_pii(self):
        reg = register_user("org_host", "org_host@test.com", "StrongPass123!", "StrongPass123!")
        org_user = reg.user
        res = self._api_login("org_host", "StrongPass123!")
        token = res.get_json()["access_token"]

        act = self.client.post(
            "/api/v1/organizer/activate",
            json={"organization_name": "Ace Club", "agreed_terms": True},
            headers={"Authorization": f"Bearer {token}"},
        )
        self.assertEqual(act.status_code, 200)
        self.assertEqual(act.get_json()["user"]["role"], "organizer")
        self.assertEqual(db.session.get(User, org_user.id).role, "organizer")

        # Create another player with PII
        victim_reg = register_user("victim_p", "victim_p@test.com", "StrongPass123!", "StrongPass123!")
        victim_player = Player.query.filter_by(user_id=victim_reg.user.id).first()
        victim_player.dob = date(2000, 1, 15)
        victim_player.blood_group = "O+"
        victim_player.contact_number = "9876543210"
        victim_player.address = "42 Secret Lane"
        db.session.commit()

        # Admin (non-superadmin) and organizer must NOT see PII on player/view.html
        admin_reg = register_user("plain_admin", "plain_admin@test.com", "StrongPass123!", "StrongPass123!")
        admin_reg.user.role = "admin"
        db.session.commit()

        for viewer_id in (org_user.id, admin_reg.user.id):
            with self.client.session_transaction() as sess:
                sess["user_id"] = viewer_id
            page = self.client.get(f"/player/{victim_player.id}")
            self.assertEqual(page.status_code, 200)
            html = page.get_data(as_text=True)
            self.assertNotIn("42 Secret Lane", html)
            self.assertNotIn("9876543210", html)
            self.assertNotIn("O+", html)

        # Superadmin CAN see PII
        sa_reg = register_user("sa_viewer", "sa_viewer@test.com", "StrongPass123!", "StrongPass123!")
        sa_reg.user.role = "superadmin"
        db.session.commit()
        with self.client.session_transaction() as sess:
            sess["user_id"] = sa_reg.user.id
        sa_page = self.client.get(f"/player/{victim_player.id}")
        self.assertIn("42 Secret Lane", sa_page.get_data(as_text=True))

    def test_c1_api_create_tournament_promotes_to_organizer_not_admin(self):
        reg = register_user("api_host", "api_host@test.com", "StrongPass123!", "StrongPass123!")
        token = self._api_login("api_host", "StrongPass123!").get_json()["access_token"]
        res = self.client.post(
            "/api/v1/tournaments",
            json={"name": "Host Open 2026"},
            headers={"Authorization": f"Bearer {token}"},
        )
        self.assertEqual(res.status_code, 201)
        self.assertEqual(db.session.get(User, reg.user.id).role, "organizer")

    # ------------------------------------------------------------------
    # Critical 2: Profile takeover & ilike wildcard
    # ------------------------------------------------------------------
    def test_c2_unverified_registration_does_not_claim_player_and_ilike_wildcard_blocked(self):
        victim_player = Player(
            name="Real Victim",
            email="victim1@example.com",
            gender="Male",
            matches_played=5,
        )
        db.session.add(victim_player)
        db.session.commit()

        # Attacker uses '_' wildcard in email
        res_wild = register_user(
            "attacker_wild",
            "victim_@example.com",
            "StrongPass123!",
            "StrongPass123!",
            full_name="Real Victim",
        )
        self.assertTrue(res_wild.success)
        verify_user_email(res_wild.user.email_verification_token)
        db.session.refresh(victim_player)
        self.assertIsNone(victim_player.user_id)

        # Attacker registers with exact victim email but never verifies
        res_exact = register_user(
            "attacker_exact",
            "victim1@example.com",
            "StrongPass123!",
            "StrongPass123!",
        )
        self.assertTrue(res_exact.success)
        db.session.refresh(victim_player)
        self.assertIsNone(victim_player.user_id)

    # ------------------------------------------------------------------
    # Critical 3: Login rate limit bypass
    # ------------------------------------------------------------------
    def test_c3_successful_login_does_not_reset_ip_rate_limit(self):
        register_user("attacker_own", "own@test.com", "OwnPass123!", "OwnPass123!")
        register_user("target_acct", "target@test.com", "TargetPass123!", "TargetPass123!")

        for _ in range(9):
            r = self._api_login("target_acct", "WrongPass!")
            self.assertEqual(r.status_code, 401)

        # Log into own account -> must NOT reset IP counter
        r_good = self._api_login("attacker_own", "OwnPass123!")
        self.assertEqual(r_good.status_code, 200)

        # 11th request from same IP must be rate-limited (429)
        r_blocked = self._api_login("target_acct", "WrongPass!")
        self.assertEqual(r_blocked.status_code, 429)

    # ------------------------------------------------------------------
    # High 4 & 5: Private CSV exports & unpublished draws
    # ------------------------------------------------------------------
    def test_h4_h5_private_csv_and_unpublished_draw_blocked(self):
        org = register_user("priv_org", "priv@test.com", "StrongPass123!", "StrongPass123!").user
        t = Tournament(
            user_id=org.id,
            name="Private Event",
            url_slug="private-event",
            is_private=True,
            is_published=False,
            start_date=date(2026, 6, 1),
            end_date=date(2026, 6, 3),
        )
        db.session.add(t)
        db.session.flush()
        cat = Category(
            tournament_id=t.id,
            name="Mens Singles",
            format="round_robin",
            draw_published=False,
            start_date=date(2026, 6, 1),
            start_time="09:00",
        )
        db.session.add(cat)
        db.session.commit()

        self.assertEqual(
            self.client.get(f"/t/{t.url_slug}/categories/{cat.id}/export_matches_csv").status_code,
            401,
        )
        self.assertEqual(
            self.client.get(f"/t/{t.url_slug}/categories/{cat.id}/export_standings_csv").status_code,
            401,
        )

        # Make tournament public, keep draw unpublished
        t.is_private = False
        t.is_published = True
        db.session.commit()
        res_cat = self.client.get(f"/api/v1/tournaments/{t.url_slug}/categories/{cat.id}")
        self.assertEqual(res_cat.status_code, 403)

    # ------------------------------------------------------------------
    # High 6: Deactivated account & password reset token revocation
    # ------------------------------------------------------------------
    def test_h6_deactivated_web_session_and_password_reset_revoke_tokens(self):
        from app.services.user_service import request_password_reset, reset_password_with_token

        u = register_user("sess_user", "sess@test.com", "StrongPass123!", "StrongPass123!").user
        u.profile_completed = True
        u.is_email_verified = True
        db.session.commit()
        api_login = self._api_login("sess_user", "StrongPass123!").get_json()
        access_tok = api_login["access_token"]

        # Web session login
        self.client.post("/login", data={"username": "sess_user", "password": "StrongPass123!"})
        self.assertEqual(self.client.get("/player/dashboard").status_code, 200)

        # Password reset invalidates both web session and JWT
        reset_req = request_password_reset("sess@test.com")
        reset_password_with_token(reset_req["token"], "NewStrongPass123!", "NewStrongPass123!")

        self.assertEqual(self.client.get("/player/dashboard").status_code, 302)
        me_res = self.client.post(
            "/api/v1/auth/profile/complete",
            json={"full_name": "Should Fail"},
            headers={"Authorization": f"Bearer {access_tok}"},
        )
        self.assertEqual(me_res.status_code, 401)

        # Deactivation also logs out active web session
        u.account_status = "DEACTIVATED"
        db.session.commit()
        with self.client.session_transaction() as sess:
            sess["user_id"] = u.id
        self.assertEqual(self.client.get("/player/dashboard").status_code, 302)

    # ------------------------------------------------------------------
    # High 7, E5, E6, E7: Court PIN scope, lock_version, score validation, transaction
    # ------------------------------------------------------------------
    def test_h7_e5_e6_court_pin_scope_lock_version_and_score_validation(self):
        org = register_user("pin_org", "pin_org@test.com", "StrongPass123!", "StrongPass123!").user
        t = Tournament(
            user_id=org.id,
            name="PIN Open",
            url_slug="pin-open",
            start_date=date(2026, 7, 1),
            end_date=date(2026, 7, 3),
        )
        db.session.add(t)
        db.session.flush()
        cat = Category(tournament_id=t.id, name="Open", format="knockout", status="in_progress")
        db.session.add(cat)
        db.session.flush()
        p1 = Participant(tournament_id=t.id, category_id=cat.id, name="Alice")
        p2 = Participant(tournament_id=t.id, category_id=cat.id, name="Bob")
        db.session.add_all([p1, p2])
        db.session.flush()
        m_c2 = Match(
            tournament_id=t.id,
            category_id=cat.id,
            round=1,
            match_number=1,
            participant1_id=p1.id,
            participant2_id=p2.id,
            court_name="Court 2",
        )
        m_c1 = Match(
            tournament_id=t.id,
            category_id=cat.id,
            round=1,
            match_number=2,
            participant1_id=p1.id,
            participant2_id=p2.id,
            court_name="Court 1",
        )
        staff_c1 = TournamentStaff(
            tournament_id=t.id,
            role="scorer",
            assigned_court="Court 1",
            access_pin="123456",
        )
        db.session.add_all([m_c2, m_c1, staff_c1])
        db.session.commit()

        pin_tok = self.client.post(
            "/api/v1/auth/court-login",
            json={"tournament_id": t.id, "pin": "123456"},
        ).get_json()["access_token"]

        # Court 1 PIN cannot score Court 2 match
        r_wrong_court = self.client.post(
            f"/api/v1/matches/{m_c2.id}/report",
            headers={"Authorization": f"Bearer {pin_tok}"},
            json={
                "action_type": "complete_match",
                "winner_id": p1.id,
                "score1": "6, 6",
                "score2": "4, 3",
                "lock_version": 1,
            },
        )
        self.assertEqual(r_wrong_court.status_code, 403)

        # Court PIN cannot modify scheduled_time
        r_sched = self.client.post(
            f"/api/v1/matches/{m_c1.id}/report",
            headers={"Authorization": f"Bearer {pin_tok}"},
            json={
                "action_type": "live_score",
                "score1": "3",
                "score2": "2",
                "lock_version": 1,
                "scheduled_time": "2026-07-01T10:00:00Z",
            },
        )
        self.assertEqual(r_sched.status_code, 403)

        # E5: Missing lock_version rejected with 400
        r_no_lock = self.client.post(
            f"/api/v1/matches/{m_c1.id}/report",
            headers={"Authorization": f"Bearer {pin_tok}"},
            json={"action_type": "live_score", "score1": "3", "score2": "2"},
        )
        self.assertEqual(r_no_lock.status_code, 400)

        # E6: Invalid score text ("banana") rejected with 400
        r_banana = self.client.post(
            f"/api/v1/matches/{m_c1.id}/report",
            headers={"Authorization": f"Bearer {pin_tok}"},
            json={
                "action_type": "complete_match",
                "winner_id": p1.id,
                "score1": "banana",
                "score2": "apple",
                "lock_version": 1,
            },
        )
        self.assertEqual(r_banana.status_code, 400)

    # ------------------------------------------------------------------
    # E1 & E2: Auth API forgot-password / reset-password / verify-email
    # ------------------------------------------------------------------
    def test_e1_e2_auth_api_safe_responses(self):
        reg = register_user("e1_user", "e1_user@test.com", "StrongPass123!", "StrongPass123!")
        r_known = self.client.post("/api/v1/auth/forgot-password", json={"email": "e1_user@test.com"})
        self.assertEqual(r_known.status_code, 200)
        d_known = r_known.get_json()
        self.assertEqual(set(d_known.keys()), {"success", "message"})
        self.assertNotIn("token", d_known)
        self.assertNotIn("user", d_known)

        r_unknown = self.client.post("/api/v1/auth/forgot-password", json={"email": "nope@test.com"})
        self.assertEqual(r_unknown.status_code, 200)
        self.assertEqual(r_known.get_json(), r_unknown.get_json())

        r_verify = self.client.post(
            "/api/v1/auth/verify-email",
            json={"token": reg.user.email_verification_token},
        )
        self.assertEqual(r_verify.status_code, 200)
        self.assertEqual(set(r_verify.get_json().keys()), {"success", "message"})

    # ------------------------------------------------------------------
    # E8, E9, E10: Capacity, duplicate partner/reapply, payment_status
    # ------------------------------------------------------------------
    def test_e8_e9_e10_registration_capacity_duplicates_and_payment_status(self):
        org = register_user("reg_org", "reg_org@test.com", "StrongPass123!", "StrongPass123!").user
        org_tok = self._api_login("reg_org", "StrongPass123!").get_json()["access_token"]
        t = Tournament(
            user_id=org.id,
            name="Cap Open",
            url_slug="cap-open",
            status="registration",
            registration_status="OPEN",
            start_date=date(2026, 8, 1),
            end_date=date(2026, 8, 2),
        )
        db.session.add(t)
        db.session.flush()
        cat = Category(
            tournament_id=t.id,
            name="Singles",
            format="knockout",
            entry_fee=0.0,
            max_participants=2,
            registration_status="OPEN",
            is_registration_open=True,
        )
        db.session.add(cat)
        db.session.flush()

        u1 = register_user("p_one", "p1@test.com", "StrongPass123!", "StrongPass123!").user
        u2 = register_user("p_two", "p2@test.com", "StrongPass123!", "StrongPass123!").user
        u3 = register_user("p_three", "p3@test.com", "StrongPass123!", "StrongPass123!").user
        p1 = Player.query.filter_by(user_id=u1.id).first()
        p2 = Player.query.filter_by(user_id=u2.id).first()
        p3 = Player.query.filter_by(user_id=u3.id).first()

        # Fill capacity with 2 pending registrations
        for u_name, pl in (("p_one", p1), ("p_two", p2)):
            tok = self._api_login(u_name, "StrongPass123!").get_json()["access_token"]
            res = self.client.post(
                f"/api/v1/tournaments/{t.url_slug}/register",
                headers={"Authorization": f"Bearer {tok}"},
                json={"category_id": cat.id, "player_id": pl.id, "payment_method": "free", "mobile": "9876543210"},
            )
            self.assertEqual(res.status_code, 201)

        # 3rd registration blocked because pending entries count toward capacity (E8)
        tok3 = self._api_login("p_three", "StrongPass123!").get_json()["access_token"]
        res3 = self.client.post(
            f"/api/v1/tournaments/{t.url_slug}/register",
            headers={"Authorization": f"Bearer {tok3}"},
            json={"category_id": cat.id, "player_id": p3.id, "payment_method": "free", "mobile": "9876543211"},
        )
        self.assertEqual(res3.status_code, 400)

        # E10: payment_status null or invalid rejected with 400
        reg1 = Registration.query.filter_by(player_id=p1.id).first()
        r_null = self.client.post(
            f"/api/v1/registrations/{reg1.id}/review",
            headers={"Authorization": f"Bearer {org_tok}"},
            json={"status": "approved", "payment_status": None},
        )
        self.assertEqual(r_null.status_code, 400)

        r_bad = self.client.post(
            f"/api/v1/registrations/{reg1.id}/review",
            headers={"Authorization": f"Bearer {org_tok}"},
            json={"status": "approved", "payment_status": "banana"},
        )
        self.assertEqual(r_bad.status_code, 400)

        # Reject reg1 -> p1 can reapply (E9)
        r_rej = self.client.post(
            f"/api/v1/registrations/{reg1.id}/review",
            headers={"Authorization": f"Bearer {org_tok}"},
            json={"status": "rejected"},
        )
        self.assertEqual(r_rej.status_code, 200)
        tok1 = self._api_login("p_one", "StrongPass123!").get_json()["access_token"]
        r_reapply = self.client.post(
            f"/api/v1/tournaments/{t.url_slug}/register",
            headers={"Authorization": f"Bearer {tok1}"},
            json={"category_id": cat.id, "player_id": p1.id, "payment_method": "free", "mobile": "9876543210"},
        )
        self.assertEqual(r_reapply.status_code, 201)

    # ------------------------------------------------------------------
    # Medium: CSV formula injection, UAT secret check, public tournament fields
    # ------------------------------------------------------------------
    def test_medium_csv_injection_and_public_tournament_fields(self):
        org = register_user("med_org", "med@test.com", "StrongPass123!", "StrongPass123!").user
        t = Tournament(
            user_id=org.id,
            name="Med Open",
            url_slug="med-open",
            payment_upi_id="secret@upi",
            start_date=date(2026, 9, 1),
            end_date=date(2026, 9, 2),
        )
        db.session.add(t)
        db.session.flush()
        cat = Category(
            tournament_id=t.id,
            name="Open",
            format="knockout",
            status="in_progress",
            draw_published=True,
        )
        db.session.add(cat)
        db.session.flush()
        p1 = Participant(tournament_id=t.id, category_id=cat.id, name="=CMD('calc')")
        p2 = Participant(tournament_id=t.id, category_id=cat.id, name="+SUM(1,2)")
        db.session.add_all([p1, p2])
        db.session.flush()
        m = Match(
            tournament_id=t.id,
            category_id=cat.id,
            round=1,
            match_number=1,
            participant1_id=p1.id,
            participant2_id=p2.id,
        )
        db.session.add(m)
        db.session.commit()

        csv_res = self.client.get(f"/t/{t.url_slug}/categories/{cat.id}/export_matches_csv")
        self.assertEqual(csv_res.status_code, 200)
        csv_text = csv_res.get_data(as_text=True)
        self.assertIn("'=CMD('CALC')", csv_text)
        self.assertIn("'+SUM(1,2)", csv_text)

        # Public tournament API hides payment_upi_id and user_id
        pub_res = self.client.get(f"/api/v1/tournaments/{t.url_slug}").get_json()
        self.assertNotIn("payment_upi_id", pub_res["tournament"])
        self.assertNotIn("user_id", pub_res["tournament"])

        # UAT placeholder secret check
        class UatApp:
            config = {"TESTING": False, "SECRET_KEY": "uat-secret-placeholder-1234567890", "JWT_SECRET_KEY": "x" * 40}
        with patch.dict("os.environ", {"APP_ENV": "uat"}):
            with self.assertRaises(RuntimeError):
                validate_production_config(UatApp())

    # ------------------------------------------------------------------
    # E3, E4, E7: SE/DE downstream edit confirmation, stats reversal, single transaction
    # ------------------------------------------------------------------
    def test_e3_e4_e7_bracket_edit_confirmation_stats_reversal_and_atomicity(self):
        org = register_user("br_org", "br_org@test.com", "StrongPass123!", "StrongPass123!").user
        org_tok = self._api_login("br_org", "StrongPass123!").get_json()["access_token"]
        t = Tournament(
            user_id=org.id,
            name="Bracket Open",
            url_slug="bracket-open",
            start_date=date(2026, 10, 1),
            end_date=date(2026, 10, 3),
        )
        db.session.add(t)
        db.session.flush()
        cat = Category(tournament_id=t.id, name="SE4", format="single_elimination", status="in_progress")
        db.session.add(cat)
        db.session.flush()

        players = []
        parts = []
        for idx in range(4):
            pl = Player(name=f"Player {idx+1}", gender="Male")
            db.session.add(pl)
            db.session.flush()
            pt = Participant(tournament_id=t.id, category_id=cat.id, player_id=pl.id, name=pl.name)
            db.session.add(pt)
            db.session.flush()
            players.append(pl)
            parts.append(pt)

        sf1 = Match(
            tournament_id=t.id, category_id=cat.id, round=1, match_number=1,
            participant1_id=parts[0].id, participant2_id=parts[1].id, bracket_type="main",
        )
        sf2 = Match(
            tournament_id=t.id, category_id=cat.id, round=1, match_number=2,
            participant1_id=parts[2].id, participant2_id=parts[3].id, bracket_type="main",
        )
        final = Match(
            tournament_id=t.id, category_id=cat.id, round=2, match_number=1,
            bracket_type="main",
        )
        db.session.add_all([sf1, sf2, final])
        db.session.commit()

        # E7: If advance_match raises, match must NOT be committed as completed
        with patch(
            "app.services.format_engine.single_elimination.logic.SingleEliminationFormat.advance_match",
            side_effect=RuntimeError("boom"),
        ):
            r_fail = self.client.post(
                f"/api/v1/matches/{sf1.id}/report",
                headers={"Authorization": f"Bearer {org_tok}"},
                json={
                    "action_type": "complete_match",
                    "winner_id": parts[0].id,
                    "score1": "6, 6",
                    "score2": "2, 2",
                    "lock_version": 1,
                },
            )
            self.assertEqual(r_fail.status_code, 500)
            self.assertNotIn("boom", r_fail.get_json()["message"])
        self.assertEqual(db.session.get(Match, sf1.id).status, "pending")

        # Complete SF1, SF2, Final normally (note: failed transaction rolled back lock_version to 1)
        for m_obj, w_id in ((sf1, parts[0].id), (sf2, parts[2].id)):
            r = self.client.post(
                f"/api/v1/matches/{m_obj.id}/report",
                headers={"Authorization": f"Bearer {org_tok}"},
                json={
                    "action_type": "complete_match",
                    "winner_id": w_id,
                    "score1": "6, 6",
                    "score2": "3, 3",
                    "lock_version": 1,
                },
            )
            self.assertEqual(r.status_code, 200)

        r_fin = self.client.post(
            f"/api/v1/matches/{final.id}/report",
            headers={"Authorization": f"Bearer {org_tok}"},
            json={
                "action_type": "complete_match",
                "winner_id": parts[0].id,
                "score1": "6, 6",
                "score2": "4, 4",
                "lock_version": 1,
            },
        )
        self.assertEqual(r_fin.status_code, 200)
        self.assertEqual(db.session.get(Player, players[0].id).matches_played, 2)
        self.assertEqual(db.session.get(Player, players[0].id).matches_won, 2)

        # E4: Editing SF1 winner without confirm_downstream_reset is rejected (409)
        r_no_conf = self.client.post(
            f"/api/v1/matches/{sf1.id}/report",
            headers={"Authorization": f"Bearer {org_tok}"},
            json={
                "action_type": "complete_match",
                "winner_id": parts[1].id,
                "score1": "3, 3",
                "score2": "6, 6",
                "lock_version": 2,
            },
        )
        self.assertEqual(r_no_conf.status_code, 409)

        # With confirm_downstream_reset=True, Final is reset and Player 1/3 stats from Final are reversed
        r_conf = self.client.post(
            f"/api/v1/matches/{sf1.id}/report",
            headers={"Authorization": f"Bearer {org_tok}"},
            json={
                "action_type": "complete_match",
                "winner_id": parts[1].id,
                "score1": "3, 3",
                "score2": "6, 6",
                "lock_version": 2,
                "confirm_downstream_reset": True,
            },
        )
        self.assertEqual(r_conf.status_code, 200)
        fin_reloaded = db.session.get(Match, final.id)
        self.assertEqual(fin_reloaded.status, "pending")
        self.assertEqual(fin_reloaded.participant1_id, parts[1].id)
        p1_stats = db.session.get(Player, players[0].id)
        self.assertEqual(p1_stats.matches_played, 1)
        self.assertEqual(p1_stats.matches_won, 0)
        self.assertEqual(p1_stats.matches_lost, 1)


if __name__ == "__main__":
    unittest.main()
