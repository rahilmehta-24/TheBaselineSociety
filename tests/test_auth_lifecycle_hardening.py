import unittest
from unittest.mock import patch

import pyotp

from app import create_app, db
from app.domain.models import RefreshToken, User
from app.services.user_service import register_user
from config import TestingConfig


class AuthLifecycleHardeningTestCase(unittest.TestCase):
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

    def _create_verified_user(self, username="alice", email="alice@test.com", password="StrongPass123!", role="user"):
        res = register_user(username, email, password, password)
        self.assertTrue(res.success)
        u = res.user
        u.is_email_verified = True
        u.role = role
        u.profile_completed = True
        db.session.commit()
        return u

    def test_01_verification_email_sent_and_unverified_login_blocked(self):
        with patch("app.services.email_service.send_verification_email") as mock_send:
            res = self.client.post(
                "/api/v1/auth/register",
                json={
                    "username": "new_player",
                    "email": "new_player@test.com",
                    "password": "StrongPass123!",
                    "password_confirm": "StrongPass123!",
                },
            )
            self.assertEqual(res.status_code, 201)
            self.assertTrue(res.get_json()["requires_email_verification"])
            self.assertIsNone(res.get_json().get("access_token"))
            mock_send.assert_called_once()

        # Unverified user blocked on API and web login
        api_login = self.client.post(
            "/api/v1/auth/login",
            json={"username": "new_player", "password": "StrongPass123!"},
        )
        self.assertEqual(api_login.status_code, 403)
        self.assertEqual(api_login.get_json()["error_code"], "EMAIL_NOT_VERIFIED")

        web_login = self.client.post(
            "/login",
            data={"username": "new_player", "password": "StrongPass123!"},
        )
        self.assertEqual(web_login.status_code, 403)

        # Verify email unlocks login
        u = User.query.filter_by(username="new_player").first()
        v_res = self.client.post(
            "/api/v1/auth/verify-email", json={"token": u.email_verification_token}
        )
        self.assertEqual(v_res.status_code, 200)

        api_login_ok = self.client.post(
            "/api/v1/auth/login",
            json={"username": "new_player", "password": "StrongPass123!"},
        )
        self.assertEqual(api_login_ok.status_code, 200)
        self.assertIn("access_token", api_login_ok.get_json())

    def test_02_post_logout_revokes_copied_cookie_and_jwt(self):
        self._create_verified_user("bob", "bob@test.com", "StrongPass123!")

        # GET /logout must be rejected
        self.assertEqual(self.client.get("/logout").status_code, 405)

        # Web login and copy session cookie
        self.client.post("/login", data={"username": "bob", "password": "StrongPass123!"})
        self.assertEqual(self.client.get("/player/dashboard").status_code, 200)
        copied_cookie = self.client.get_cookie("session")

        # POST /logout revokes server-side token_version
        logout_res = self.client.post("/logout")
        self.assertEqual(logout_res.status_code, 302)

        # Replay copied cookie -> must be rejected
        attacker_client = self.app.test_client()
        attacker_client.set_cookie("session", copied_cookie.value)
        replay_res = attacker_client.get("/player/dashboard", follow_redirects=False)
        self.assertEqual(replay_res.status_code, 302)
        self.assertIn("/login", replay_res.location)

        # API login + ordinary logout revokes ONLY current token, leaving second device active
        api_login_1 = self.client.post(
            "/api/v1/auth/login", json={"username": "bob", "password": "StrongPass123!"}
        ).get_json()
        api_login_2 = self.client.post(
            "/api/v1/auth/login", json={"username": "bob", "password": "StrongPass123!"}
        ).get_json()
        access_1 = api_login_1["access_token"]
        access_2 = api_login_2["access_token"]
        refresh_1 = api_login_1["refresh_token"]

        api_logout = self.client.post(
            "/api/v1/auth/logout",
            json={"refresh_token": refresh_1},
            headers={"Authorization": f"Bearer {access_1}"},
        )
        self.assertEqual(api_logout.status_code, 200)

        self.assertEqual(
            self.client.get("/api/v1/users/me", headers={"Authorization": f"Bearer {access_1}"}).status_code,
            401,
        )
        # Second device remains signed in after ordinary logout of device 1
        self.assertEqual(
            self.client.get("/api/v1/users/me", headers={"Authorization": f"Bearer {access_2}"}).status_code,
            200,
        )

        # Logout everywhere revokes second device too
        self.assertEqual(
            self.client.post(
                "/api/v1/auth/logout-everywhere", headers={"Authorization": f"Bearer {access_2}"}
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.get("/api/v1/users/me", headers={"Authorization": f"Bearer {access_2}"}).status_code,
            401,
        )
        # Logged-out refresh token is also rejected
        self.assertEqual(
            self.client.post("/api/v1/auth/refresh", headers={"Authorization": f"Bearer {refresh_1}"}).status_code,
            401,
        )

    def test_03_change_password_while_logged_in_revokes_other_sessions(self):
        self._create_verified_user("carol", "carol@test.com", "OldPass123!")

        api_login = self.client.post(
            "/api/v1/auth/login", json={"username": "carol", "password": "OldPass123!"}
        ).get_json()
        old_access = api_login["access_token"]

        # Wrong current password rejected
        bad_cp = self.client.post(
            "/api/v1/auth/change-password",
            json={"current_password": "Wrong", "new_password": "NewPass123!", "password_confirm": "NewPass123!"},
            headers={"Authorization": f"Bearer {old_access}"},
        )
        self.assertEqual(bad_cp.status_code, 400)

        # Valid change password succeeds and returns fresh tokens
        ok_cp = self.client.post(
            "/api/v1/auth/change-password",
            json={"current_password": "OldPass123!", "new_password": "NewPass123!", "password_confirm": "NewPass123!"},
            headers={"Authorization": f"Bearer {old_access}"},
        )
        self.assertEqual(ok_cp.status_code, 200)
        new_access = ok_cp.get_json()["access_token"]

        # Old access token is revoked; new access token works
        self.assertEqual(
            self.client.get("/api/v1/users/me", headers={"Authorization": f"Bearer {old_access}"}).status_code,
            401,
        )
        self.assertEqual(
            self.client.get("/api/v1/users/me", headers={"Authorization": f"Bearer {new_access}"}).status_code,
            200,
        )

    def test_04_suspended_user_blocked_on_web_and_api_login(self):
        u = self._create_verified_user("susp", "susp@test.com", "StrongPass123!")
        u.account_status = "SUSPENDED"
        db.session.commit()

        api_res = self.client.post(
            "/api/v1/auth/login", json={"username": "susp", "password": "StrongPass123!"}
        )
        self.assertEqual(api_res.status_code, 403)
        self.assertEqual(api_res.get_json()["error_code"], "ACCOUNT_SUSPENDED")

        web_res = self.client.post(
            "/login", data={"username": "susp", "password": "StrongPass123!"}
        )
        self.assertEqual(web_res.status_code, 403)

    def test_05_wrong_json_types_return_400_not_500(self):
        endpoints_payloads = [
            ("/api/v1/auth/login", [1, 2, 3]),
            ("/api/v1/auth/login", {"username": ["a"], "password": 123}),
            ("/api/v1/auth/register", "not-a-dict"),
            ("/api/v1/auth/register", {"username": 123, "email": {}, "password": []}),
            ("/api/v1/auth/verify-email", ["bad"]),
            ("/api/v1/auth/verify-email", {"token": 12345}),
            ("/api/v1/auth/forgot-password", {"email": ["a@b.com"]}),
            ("/api/v1/auth/reset-password", {"token": 123, "password": ["abc"]}),
        ]
        for path, payload in endpoints_payloads:
            res = self.client.post(path, json=payload)
            self.assertEqual(res.status_code, 400, f"Expected 400 for {path} with {payload}, got {res.status_code}")

    def test_06_refresh_token_rotation_and_reuse_detection(self):
        u = self._create_verified_user("rot", "rot@test.com", "StrongPass123!")
        login_data = self.client.post(
            "/api/v1/auth/login", json={"username": "rot", "password": "StrongPass123!"}
        ).get_json()
        refresh_1 = login_data["refresh_token"]

        # First refresh rotates token
        r1 = self.client.post("/api/v1/auth/refresh", headers={"Authorization": f"Bearer {refresh_1}"})
        self.assertEqual(r1.status_code, 200)
        refresh_2 = r1.get_json()["refresh_token"]
        self.assertNotEqual(refresh_1, refresh_2)

        # Reusing refresh_1 triggers reuse detection and revokes refresh_2 as well
        reuse_res = self.client.post("/api/v1/auth/refresh", headers={"Authorization": f"Bearer {refresh_1}"})
        self.assertEqual(reuse_res.status_code, 401)

        r2_after_reuse = self.client.post("/api/v1/auth/refresh", headers={"Authorization": f"Bearer {refresh_2}"})
        self.assertEqual(r2_after_reuse.status_code, 401)
        self.assertEqual(RefreshToken.query.filter_by(user_id=u.id, is_revoked=False).count(), 0)

    def test_07_delete_account_requires_password(self):
        self._create_verified_user("delpw", "delpw@test.com", "StrongPass123!")
        tok = self.client.post(
            "/api/v1/auth/login", json={"username": "delpw", "password": "StrongPass123!"}
        ).get_json()["access_token"]

        self.assertEqual(
            self.client.post(
                "/api/v1/users/delete_account",
                json={"password": "WrongPassword!"},
                headers={"Authorization": f"Bearer {tok}"},
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(
                "/api/v1/users/delete_account",
                json={"password": "StrongPass123!"},
                headers={"Authorization": f"Bearer {tok}"},
            ).status_code,
            200,
        )

    def test_08_two_factor_auth_for_organizer_and_superadmin(self):
        self._create_verified_user("org2fa", "org2fa@test.com", "StrongPass123!", role="organizer")
        tok = self.client.post(
            "/api/v1/auth/login", json={"username": "org2fa", "password": "StrongPass123!"}
        ).get_json()["access_token"]

        # Setup & enable 2FA
        setup_res = self.client.post(
            "/api/v1/auth/2fa/setup", headers={"Authorization": f"Bearer {tok}"}
        ).get_json()
        secret = setup_res["secret"]
        setup_token = setup_res["setup_token"]
        self.assertTrue(setup_res["qr_svg_data_uri"].startswith("data:image/svg+xml;base64,"))
        code = pyotp.TOTP(secret).now()

        en_res = self.client.post(
            "/api/v1/auth/2fa/enable",
            json={"code": code, "setup_token": setup_token, "password": "StrongPass123!"},
            headers={"Authorization": f"Bearer {tok}"},
        )
        self.assertEqual(en_res.status_code, 200)
        backup_code = en_res.get_json()["backup_codes"][0]
        org_u = User.query.filter_by(username="org2fa").first()
        self.assertTrue(org_u.totp_secret.startswith("enc:"))

        # Calling /2fa/setup while 2FA is enabled must NOT disable or overwrite it
        re_setup = self.client.post(
            "/api/v1/auth/2fa/setup", headers={"Authorization": f"Bearer {tok}"}
        )
        self.assertEqual(re_setup.status_code, 400)
        self.assertTrue(User.query.filter_by(username="org2fa").first().is_2fa_enabled)

        # Calling /2fa/disable with password alone (no code) must fail
        dis_no_code = self.client.post(
            "/api/v1/auth/2fa/disable",
            json={"password": "StrongPass123!"},
            headers={"Authorization": f"Bearer {tok}"},
        )
        self.assertEqual(dis_no_code.status_code, 400)

        # Login now requires 2FA
        login_res = self.client.post(
            "/api/v1/auth/login", json={"username": "org2fa", "password": "StrongPass123!"}
        ).get_json()
        self.assertTrue(login_res["requires_2fa"])
        two_fa_tok = login_res["two_factor_token"]

        # Partial 2FA token cannot access protected APIs
        self.assertEqual(
            self.client.get("/api/v1/users/me", headers={"Authorization": f"Bearer {two_fa_tok}"}).status_code,
            401,
        )

        # Complete 2FA with backup code
        v_res = self.client.post(
            "/api/v1/auth/2fa/verify",
            json={"two_factor_token": two_fa_tok, "code": backup_code},
        )
        self.assertEqual(v_res.status_code, 200)
        self.assertIn("access_token", v_res.get_json())

    def test_09_2fa_verify_rate_limited_and_not_reset_by_password_login(self):
        u = self._create_verified_user("brute2fa", "brute2fa@test.com", "StrongPass123!", role="organizer")
        secret = pyotp.random_base32()
        u.totp_secret = secret
        u.is_2fa_enabled = True
        db.session.commit()

        login_res = self.client.post(
            "/api/v1/auth/login", json={"username": "brute2fa", "password": "StrongPass123!"}
        ).get_json()
        tok = login_res["two_factor_token"]

        for _ in range(5):
            r = self.client.post(
                "/api/v1/auth/2fa/verify", json={"two_factor_token": tok, "code": "000000"}
            )
            self.assertEqual(r.status_code, 401)

        # Re-doing password login must NOT reset the 2FA verify rate limit
        login_res_2 = self.client.post(
            "/api/v1/auth/login", json={"username": "brute2fa", "password": "StrongPass123!"}
        ).get_json()
        tok2 = login_res_2["two_factor_token"]
        r_blocked = self.client.post(
            "/api/v1/auth/2fa/verify", json={"two_factor_token": tok2, "code": "000000"}
        )
        self.assertEqual(r_blocked.status_code, 429)

    def test_10_account_linking_requires_2fa_and_email_confirmation_and_rate_limits(self):
        from app.domain.models import AccountLinkRequest

        self._create_verified_user("primary_u", "primary_u@test.com", "PrimaryPass123!")
        sec = self._create_verified_user("sec_u", "sec_u@test.com", "SecondaryPass123!")
        sec_secret = pyotp.random_base32()
        sec.totp_secret = sec_secret
        sec.is_2fa_enabled = True
        db.session.commit()

        self.client.post("/login", data={"username": "primary_u", "password": "PrimaryPass123!"})

        # Missing 2FA code for 2FA-protected secondary account must fail
        res_no_2fa = self.client.post(
            "/profile/link-account",
            data={"identifier": "sec_u", "password": "SecondaryPass123!"},
        )
        self.assertEqual(res_no_2fa.status_code, 302)
        db.session.refresh(sec)
        self.assertEqual(sec.account_status, "ACTIVE")

        # Valid password + 2FA creates confirmation request without immediately deactivating sec
        with patch("app.services.email_service.send_account_link_confirmation_email") as mock_mail:
            res_req = self.client.post(
                "/profile/link-account",
                data={
                    "identifier": "sec_u",
                    "password": "SecondaryPass123!",
                    "totp_code": pyotp.TOTP(sec_secret).now(),
                },
            )
            self.assertEqual(res_req.status_code, 302)
            mock_mail.assert_called_once()

        db.session.refresh(sec)
        self.assertEqual(sec.account_status, "ACTIVE")
        link_req = AccountLinkRequest.query.filter_by(secondary_user_id=sec.id).first()
        self.assertIsNotNone(link_req)

        # GET on confirm-link shows confirmation page without merging yet
        confirm_get = self.client.get(f"/profile/confirm-link/{link_req.token}")
        self.assertEqual(confirm_get.status_code, 200)
        db.session.refresh(sec)
        self.assertEqual(sec.account_status, "ACTIVE")

        # POST on confirm-link completes merge and deactivates secondary
        confirm_res = self.client.post(f"/profile/confirm-link/{link_req.token}")
        self.assertEqual(confirm_res.status_code, 302)
        db.session.refresh(sec)
        self.assertEqual(sec.account_status, "DEACTIVATED")

        # Rate limit blocks >5 link attempts
        for _ in range(3):
            self.client.post("/profile/link-account", data={"identifier": "sec_u", "password": "bad"})
        res_rl = self.client.post("/profile/link-account", data={"identifier": "sec_u", "password": "bad"})
        self.assertEqual(res_rl.status_code, 429)

    def test_11_cross_ip_failed_logins_do_not_lock_out_legitimate_user(self):
        self._create_verified_user("victim_u", "victim_u@test.com", "StrongPass123!")

        # Attacker on IP 1.2.3.4 fails 10 times -> IP 1.2.3.4 gets 429
        for _ in range(10):
            self.client.post(
                "/api/v1/auth/login",
                json={"username": "victim_u", "password": "WrongPassword!"},
                environ_base={"REMOTE_ADDR": "1.2.3.4"},
            )

        # Real user on another IP (5.6.7.8) can still log in cleanly!
        ok_res = self.client.post(
            "/api/v1/auth/login",
            json={"username": "victim_u", "password": "StrongPass123!"},
            environ_base={"REMOTE_ADDR": "5.6.7.8"},
        )
        self.assertEqual(ok_res.status_code, 200)
        self.assertIn("access_token", ok_res.get_json())

    def test_12_enforce_privileged_2fa_when_enabled(self):
        self._create_verified_user("priv_org2", "priv_org2@test.com", "StrongPass123!", role="organizer")
        self.app.config["ENFORCE_PRIVILEGED_2FA"] = True

        res = self.client.post(
            "/api/v1/auth/login", json={"username": "priv_org2", "password": "StrongPass123!"}
        )
        self.assertEqual(res.status_code, 200)
        data = res.get_json()
        self.assertTrue(data["requires_2fa_setup"])
        setup_only_tok = data["two_factor_setup_token"]

        # Scoped setup token cannot access normal endpoints
        self.assertEqual(
            self.client.get("/api/v1/users/me", headers={"Authorization": f"Bearer {setup_only_tok}"}).status_code,
            401,
        )

        # Can complete 2FA setup & enable to receive full tokens
        s_res = self.client.post(
            "/api/v1/auth/2fa/setup", headers={"Authorization": f"Bearer {setup_only_tok}"}
        ).get_json()
        en_res = self.client.post(
            "/api/v1/auth/2fa/enable",
            json={"code": pyotp.TOTP(s_res["secret"]).now(), "setup_token": s_res["setup_token"]},
            headers={"Authorization": f"Bearer {setup_only_tok}"},
        )
        self.assertEqual(en_res.status_code, 200)
        self.assertIn("access_token", en_res.get_json())

    def test_13_web_2fa_verify_shows_authenticated_and_redirects_to_homepage(self):
        u = self._create_verified_user("web2fa", "web2fa@test.com", "StrongPass123!", role="organizer")
        secret = pyotp.random_base32()
        u.totp_secret = secret
        u.is_2fa_enabled = True
        db.session.commit()

        login_res = self.client.post(
            "/login",
            data={"username": "web2fa", "password": "StrongPass123!"},
            follow_redirects=False,
        )
        self.assertEqual(login_res.status_code, 302)
        self.assertIn("/2fa/verify", login_res.location)

        verify_res = self.client.post(
            "/2fa/verify",
            data={"code": pyotp.TOTP(secret).now()},
            follow_redirects=False,
        )
        self.assertEqual(verify_res.status_code, 302)
        self.assertTrue(verify_res.location.endswith("/"))

        home_html = self.client.get("/", follow_redirects=True).get_data(as_text=True)
        self.assertIn("Authenticated", home_html)

    def test_14_app_verify_rejects_pending_2fa_and_totp_setup_secret_tokens(self):
        u = self._create_verified_user("appv2fa", "appv2fa@test.com", "StrongPass123!", role="organizer")
        u.totp_secret = pyotp.random_base32()
        u.is_2fa_enabled = True
        db.session.commit()

        login_res = self.client.post(
            "/api/v1/auth/login", json={"username": "appv2fa", "password": "StrongPass123!"}
        ).get_json()
        pending_tok = login_res["two_factor_token"]

        # Must reject pending_2fa token on /security/app-verify
        av_res = self.client.get(
            "/api/v1/security/app-verify",
            headers={"Authorization": f"Bearer {pending_tok}"},
        )
        self.assertEqual(av_res.status_code, 401)
        self.assertIsNone(av_res.get_json().get("user"))

        # Must reject totp_setup_secret token on /users/me and /security/app-verify
        self._create_verified_user("setuptok", "setuptok@test.com", "StrongPass123!")
        full_tok = self.client.post(
            "/api/v1/auth/login", json={"username": "setuptok", "password": "StrongPass123!"}
        ).get_json()["access_token"]
        setup_tok = self.client.post(
            "/api/v1/auth/2fa/setup", headers={"Authorization": f"Bearer {full_tok}"}
        ).get_json()["setup_token"]

        self.assertEqual(
            self.client.get("/api/v1/users/me", headers={"Authorization": f"Bearer {setup_tok}"}).status_code,
            401,
        )
        self.assertEqual(
            self.client.get(
                "/api/v1/security/app-verify", headers={"Authorization": f"Bearer {setup_tok}"}
            ).status_code,
            401,
        )

    def test_15_mobile_logout_with_empty_body_revokes_refresh_family(self):
        self._create_verified_user("mob_out", "mob_out@test.com", "StrongPass123!")
        login_data = self.client.post(
            "/api/v1/auth/login", json={"username": "mob_out", "password": "StrongPass123!"}
        ).get_json()
        access_tok = login_data["access_token"]
        refresh_tok = login_data["refresh_token"]

        # Mobile sends {} (no refresh_token in body)
        out_res = self.client.post(
            "/api/v1/auth/logout",
            json={},
            headers={"Authorization": f"Bearer {access_tok}"},
        )
        self.assertEqual(out_res.status_code, 200)

        # Refresh token from that family must now be rejected
        self.assertEqual(
            self.client.post(
                "/api/v1/auth/refresh", headers={"Authorization": f"Bearer {refresh_tok}"}
            ).status_code,
            401,
        )

    def test_16_minor_cannot_join_academy_via_add_academy_member_without_consent(self):
        from datetime import date
        from app.domain.models import Academy, Player
        from app.services.academy_service import add_academy_member

        owner = self._create_verified_user("acad_own", "acad_own@test.com", "StrongPass123!", role="organizer")
        minor = self._create_verified_user("minor_u", "minor_u@test.com", "StrongPass123!")
        p = Player.query.filter_by(user_id=minor.id).first()
        p.dob = date(date.today().year - 10, 1, 1)

        acad = Academy(name="Ace Academy", url_slug="ace-academy", owner_id=owner.id, status="ACTIVE")
        db.session.add(acad)
        db.session.commit()

        with self.assertRaises(PermissionError):
            add_academy_member(acad.id, minor.id, acting_user=owner)

    def test_17_enforced_2fa_blocks_web_routes_via_before_request_and_blocks_refresh(self):
        from datetime import date
        from app.domain.models import Tournament

        org = self._create_verified_user("enf_org", "enf_org@test.com", "StrongPass123!", role="organizer")
        t = Tournament(
            name="Private Tourney",
            url_slug="private-tourney-2fa",
            user_id=org.id,
            is_private=True,
            start_date=date(2026, 7, 1),
            end_date=date(2026, 7, 3),
        )
        db.session.add(t)
        db.session.commit()

        # Refresh token blocked when ENFORCE_PRIVILEGED_2FA=True and 2FA not enabled
        login_before = self.client.post(
            "/api/v1/auth/login", json={"username": "enf_org", "password": "StrongPass123!"}
        ).get_json()
        refresh_tok = login_before["refresh_token"]

        self.app.config["ENFORCE_PRIVILEGED_2FA"] = True
        r_ref = self.client.post(
            "/api/v1/auth/refresh", headers={"Authorization": f"Bearer {refresh_tok}"}
        )
        self.assertEqual(r_ref.status_code, 403)
        self.assertEqual(r_ref.get_json()["error_code"], "TWO_FACTOR_SETUP_REQUIRED")

        # Web login sets setup_2fa_required and before_request blocks non-setup routes
        self.client.post("/login", data={"username": "enf_org", "password": "StrongPass123!"})
        r_export = self.client.get("/export/tournaments", follow_redirects=False)
        self.assertEqual(r_export.status_code, 302)
        self.assertIn("/2fa/setup", r_export.location)

    def test_18_csv_template_requires_manager_and_change_me_placeholder_rejected(self):
        from datetime import date
        from app.domain.models import Tournament
        from config import _is_placeholder_secret

        self.assertTrue(_is_placeholder_secret("uat-change-me-to-a-secure-random-32-byte-hex-string"))

        owner = self._create_verified_user("csv_own", "csv_own@test.com", "StrongPass123!", role="organizer")
        self._create_verified_user("csv_oth", "csv_oth@test.com", "StrongPass123!")
        t = Tournament(
            name="CSV Open",
            url_slug="csv-open",
            user_id=owner.id,
            start_date=date(2026, 7, 1),
            end_date=date(2026, 7, 3),
        )
        db.session.add(t)
        db.session.commit()

        other_tok = self.client.post(
            "/api/v1/auth/login", json={"username": "csv_oth", "password": "StrongPass123!"}
        ).get_json()["access_token"]
        self.assertEqual(
            self.client.get(
                "/api/v1/tournaments/csv-open/import/template",
                headers={"Authorization": f"Bearer {other_tok}"},
            ).status_code,
            403,
        )

    def test_19_totp_replay_blocked_and_password_required_to_enable(self):
        from app.services.two_factor_service import encrypt_totp_secret

        u = self._create_verified_user("rep_u", "rep_u@test.com", "StrongPass123!")
        tok = self.client.post(
            "/api/v1/auth/login", json={"username": "rep_u", "password": "StrongPass123!"}
        ).get_json()["access_token"]

        s_res = self.client.post(
            "/api/v1/auth/2fa/setup", headers={"Authorization": f"Bearer {tok}"}
        ).get_json()
        secret = s_res["secret"]
        setup_tok = s_res["setup_token"]
        code = pyotp.TOTP(secret).now()

        # Enable without password must fail
        no_pw = self.client.post(
            "/api/v1/auth/2fa/enable",
            json={"code": code, "setup_token": setup_tok},
            headers={"Authorization": f"Bearer {tok}"},
        )
        self.assertEqual(no_pw.status_code, 400)

        # Enable with password succeeds
        ok_en = self.client.post(
            "/api/v1/auth/2fa/enable",
            json={"code": code, "setup_token": setup_tok, "password": "StrongPass123!"},
            headers={"Authorization": f"Bearer {tok}"},
        )
        self.assertEqual(ok_en.status_code, 200)

        # Set a known encrypted secret and test replay within the same timestep
        u = User.query.filter_by(username="rep_u").first()
        u.totp_secret = encrypt_totp_secret(secret)
        u.last_totp_timestep = None
        db.session.commit()

        l1 = self.client.post(
            "/api/v1/auth/login", json={"username": "rep_u", "password": "StrongPass123!"}
        ).get_json()["two_factor_token"]
        l2 = self.client.post(
            "/api/v1/auth/login", json={"username": "rep_u", "password": "StrongPass123!"}
        ).get_json()["two_factor_token"]

        replay_code = pyotp.TOTP(secret).now()
        self.assertEqual(
            self.client.post(
                "/api/v1/auth/2fa/verify", json={"two_factor_token": l1, "code": replay_code}
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.post(
                "/api/v1/auth/2fa/verify", json={"two_factor_token": l2, "code": replay_code}
            ).status_code,
            401,
        )
