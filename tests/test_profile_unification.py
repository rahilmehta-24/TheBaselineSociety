import os
import tempfile
import unittest
from datetime import date

from app import create_app
from app.domain.models import (
    AuditLog,
    Category,
    Match,
    Participant,
    Player,
    Registration,
    Tournament,
    User,
    db,
)
from app.services.profile_unification_service import (
    find_claimable_guest_players,
    link_secondary_user_account,
)
from app.services.user_service import register_user
from config import Config


class _ProfileUnifyTestConfig(Config):
    TESTING = True
    WTF_CSRF_ENABLED = False
    MAIL_SUPPRESS_SEND = True
    SQLALCHEMY_ENGINE_OPTIONS = {}
    JWT_SECRET_KEY = "profile-unify-test-jwt-secret-key-min-32"


class ProfileUnificationTestCase(unittest.TestCase):
    def setUp(self):
        self.db_fd, self.db_path = tempfile.mkstemp(suffix=".db")

        class LocalConfig(_ProfileUnifyTestConfig):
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

    def _login(self, username: str, password: str):
        resp = self.client.post(
            "/login",
            data={"username": username, "password": password},
            follow_redirects=False,
        )
        self.assertIn(resp.status_code, (200, 302))

    def test_claim_guest_player_by_name_and_dob(self):
        user = User(
            username="advait_pabani",
            full_name="Advait Pabani",
            email="advaitpabani75@gmail.com",
            role="player",
            is_email_verified=True,
            profile_completed=True,
            completion_percentage=100,
        )
        user.set_password("StrongPass123!")
        db.session.add(user)
        db.session.flush()

        primary = Player(
            user_id=user.id,
            name="Advait Pabani",
            email="advaitpabani75@gmail.com",
            contact_number="9978990986",
            dob=date(2012, 1, 30),
            gender="Male",
            skill_level="Intermediate",
        )
        guest_match = Player(
            user_id=None,
            name="Advait pabani",
            email="jayshreepabani@gmail.com",
            contact_number="9978990986",
            dob=date(2012, 1, 30),
            gender="Male",
            academy="Navrang Sports Academy",
        )
        guest_diff_dob = Player(
            user_id=None,
            name="Advait Pabani",
            dob=date(2011, 5, 10),
            gender="Male",
        )
        db.session.add_all([primary, guest_match, guest_diff_dob])
        db.session.flush()

        tourn = Tournament(
            name="Blossom Cup",
            url_slug="blossom-cup",
            user_id=user.id,
            status="registration",
            start_date=date(2026, 12, 24),
            end_date=date(2026, 12, 27),
        )
        db.session.add(tourn)
        db.session.flush()

        cat = Category(tournament_id=tourn.id, name="Boys U14", format="knockout")
        db.session.add(cat)
        db.session.flush()

        part = Participant(
            tournament_id=tourn.id,
            category_id=cat.id,
            player_id=guest_match.id,
            name=guest_match.name,
        )
        reg = Registration(
            tournament_id=tourn.id,
            category_id=cat.id,
            user_id=user.id,
            player_id=guest_match.id,
            status="approved",
        )
        match = Match(
            tournament_id=tourn.id,
            category_id=cat.id,
            round=1,
            match_number=1,
            p1_player1_id=guest_match.id,
        )
        db.session.add_all([part, reg, match])
        db.session.commit()

        candidates = find_claimable_guest_players(user)
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]["player"].id, guest_match.id)

        self._login("advait_pabani", "StrongPass123!")
        resp = self.client.post(
            "/profile/claim-player",
            data={"source_player_id": guest_match.id},
            follow_redirects=False,
        )
        self.assertEqual(resp.status_code, 302)

        self.assertIsNone(db.session.get(Player, guest_match.id))
        self.assertEqual(db.session.get(Participant, part.id).player_id, primary.id)
        self.assertEqual(db.session.get(Registration, reg.id).player_id, primary.id)
        self.assertEqual(db.session.get(Match, match.id).p1_player1_id, primary.id)
        self.assertEqual(db.session.get(Player, primary.id).academy, "Navrang Sports Academy")
        self.assertIsNotNone(
            AuditLog.query.filter_by(user_id=user.id, action_type="PROFILE_UNIFY_PLAYER").first()
        )

    def test_link_secondary_account_enforces_password_and_role_separation(self):
        u1 = User(
            username="pratham45",
            full_name="Pratham Patel",
            email="pratham1@example.com",
            role="player",
            is_email_verified=True,
            profile_completed=True,
        )
        u1.set_password("PassOne123!")
        u2 = User(
            username="pratham_45",
            full_name="Pratham Patel",
            email="pratham2@example.com",
            role="player",
            is_email_verified=True,
            profile_completed=True,
        )
        u2.set_password("PassTwo123!")
        admin_user = User(
            username="super_admin",
            full_name="Pratham Admin",
            email="admin@example.com",
            role="superadmin",
            is_email_verified=True,
        )
        admin_user.set_password("AdminPass123!")
        db.session.add_all([u1, u2, admin_user])
        db.session.flush()

        p1 = Player(user_id=u1.id, name="Pratham Patel", dob=date(2012, 5, 4), gender="Male")
        p2 = Player(user_id=u2.id, name="Pratham Patel", dob=date(2012, 5, 4), gender="Male")
        db.session.add_all([p1, p2])
        db.session.flush()

        tourn = Tournament(
            name="Winter Open",
            url_slug="winter-open",
            user_id=admin_user.id,
            status="registration",
            start_date=date(2026, 12, 24),
            end_date=date(2026, 12, 27),
        )
        db.session.add(tourn)
        db.session.flush()
        cat = Category(tournament_id=tourn.id, name="Boys U14", format="knockout")
        db.session.add(cat)
        db.session.flush()

        part = Participant(
            tournament_id=tourn.id, category_id=cat.id, player_id=p2.id, name=p2.name
        )
        db.session.add(part)
        db.session.commit()

        # Wrong password rejected
        ok, _ = link_secondary_user_account(u1, "pratham_45", "WrongPass!")
        self.assertFalse(ok)

        # Different role rejected
        ok, msg = link_secondary_user_account(u1, "super_admin", "AdminPass123!")
        self.assertFalse(ok)
        self.assertIn("separate", msg.lower())

        # Valid same-role link succeeds
        ok, _ = link_secondary_user_account(u1, "pratham_45", "PassTwo123!")
        self.assertTrue(ok)
        self.assertEqual(db.session.get(User, u2.id).account_status, "DEACTIVATED")
        self.assertIsNone(db.session.get(Player, p2.id))
        self.assertEqual(db.session.get(Participant, part.id).player_id, p1.id)

    def test_signup_auto_links_guest_by_name_and_dob(self):
        guest = Player(
            user_id=None,
            name="Guest Kid",
            email="parent@example.com",
            dob=date(2013, 3, 15),
            gender="Male",
        )
        db.session.add(guest)
        db.session.commit()

        res = register_user(
            username="guestkid",
            email="kid_personal@example.com",
            password="StrongPass123!",
            password_confirm="StrongPass123!",
            full_name="Guest Kid",
            dob=date(2013, 3, 15),
            registration_intent="player",
        )
        self.assertTrue(res.success)
        db.session.refresh(guest)
        self.assertEqual(guest.user_id, res.user.id)


if __name__ == "__main__":
    unittest.main()
