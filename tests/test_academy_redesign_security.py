"""
Comprehensive security, RBAC, batch, guardian consent, and registration tests
for the redesigned Academies module.
"""

import io
import unittest
from datetime import date, timedelta

from sqlalchemy.exc import IntegrityError

from app import create_app, db
from app.domain.constants import (
    ACADEMY_ROLE_COACH,
    ACADEMY_ROLE_MANAGER,
    ACADEMY_ROLE_MEMBER,
    ACADEMY_ROLE_OWNER,
    PERM_ACADEMY_MANAGERS_APPOINT,
    PERM_ACADEMY_MEMBERS_MANAGE,
    PERM_ACADEMY_OWNERSHIP_TRANSFER,
    PERM_TOURNAMENT_CREATE,
)
from app.domain.models import (
    Academy,
    AcademyBatch,
    AcademyMember,
    AuditLog,
    Category,
    GuardianConsent,
    Player,
    Registration,
    Tournament,
    User,
)
from app.services.academy_service import (
    commit_academy_csv,
    confirm_guardian_consent,
    create_academy_batch,
    create_academy_directly,
    escape_csv_cell,
    invite_academy_member,
    leave_academy_membership,
    merge_academies,
    onboard_academy_member,
    preview_academy_csv,
    remove_academy_member,
    resolve_registration_academy_choice,
    respond_to_academy_invitation,
    review_academy_application,
    review_pending_membership,
    submit_academy_application,
    transfer_academy_ownership,
    transfer_user_academy_membership,
    update_academy_member_hierarchy,
)
from app.services.rbac_service import can_view_member_pii, has_permission
from scripts.audit_academy_admins import apply_admin_downgrades, collect_admin_audit_report


class AcademyRedesignSecurityTestCase(unittest.TestCase):
    def setUp(self):
        class TestConfig:
            TESTING = True
            SECRET_KEY = "test-academy-redesign-secret"
            JWT_SECRET_KEY = "test-academy-redesign-jwt"
            SQLALCHEMY_DATABASE_URI = "sqlite:///:memory:"
            SQLALCHEMY_TRACK_MODIFICATIONS = False
            WTF_CSRF_ENABLED = False
            RATELIMIT_ENABLED = False

        self.app = create_app(TestConfig)
        self.ctx = self.app.app_context()
        self.ctx.push()
        db.create_all()

        self.superadmin = User(
            username="test_superadmin",
            email="test_super@example.com",
            full_name="Super Admin",
            role="superadmin",
            account_status="ACTIVE",
        )
        self.superadmin.set_password("StrongPass123!")

        self.support = User(
            username="support",
            email="support@example.com",
            full_name="Support User",
            role="support",
            account_status="ACTIVE",
        )
        self.support.set_password("StrongPass123!")

        self.owner_user = User(
            username="owner1",
            email="owner1@example.com",
            full_name="Owner One",
            role="user",
            account_status="ACTIVE",
        )
        self.owner_user.set_password("StrongPass123!")

        self.manager_user = User(
            username="mgr1",
            email="mgr1@example.com",
            full_name="Manager One",
            role="user",
            account_status="ACTIVE",
        )
        self.manager_user.set_password("StrongPass123!")

        self.coach_user = User(
            username="coach1",
            email="coach1@example.com",
            full_name="Coach One",
            role="player",
            account_status="ACTIVE",
        )
        self.coach_user.set_password("StrongPass123!")

        self.player_user = User(
            username="player1",
            email="player1@example.com",
            full_name="Player One",
            role="player",
            account_status="ACTIVE",
        )
        self.player_user.set_password("StrongPass123!")

        db.session.add_all(
            [
                self.superadmin,
                self.support,
                self.owner_user,
                self.manager_user,
                self.coach_user,
                self.player_user,
            ]
        )
        db.session.commit()

        self.academy = create_academy_directly(
            self.superadmin,
            {"name": "Baseline Elite Academy", "city": "Mumbai", "sports_offered": "Tennis"},
            head_coach_email=self.owner_user.email,
            owner_role=ACADEMY_ROLE_OWNER,
        )
        self.client = self.app.test_client()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.ctx.pop()

    def test_01_never_mutates_user_role_and_scoped_tournament_create(self):
        db.session.refresh(self.owner_user)
        self.assertEqual(self.owner_user.role, "user")

        other_acad = create_academy_directly(
            self.superadmin,
            {"name": "Other Academy", "city": "Pune"},
        )
        self.assertTrue(
            has_permission(self.owner_user, PERM_TOURNAMENT_CREATE, scope={"academy": self.academy})
        )
        self.assertFalse(
            has_permission(self.owner_user, PERM_TOURNAMENT_CREATE, scope={"academy": other_acad})
        )

    def test_02_role_rank_rule_and_rbac_matrix(self):
        from app.services.academy_service import add_academy_member

        mgr_mem = add_academy_member(
            self.academy.id, self.manager_user.id, role=ACADEMY_ROLE_MANAGER, acting_user=self.owner_user
        )
        coach_mem = add_academy_member(
            self.academy.id, self.coach_user.id, role=ACADEMY_ROLE_COACH, acting_user=self.manager_user
        )
        player_mem = add_academy_member(
            self.academy.id,
            self.player_user.id,
            role=ACADEMY_ROLE_MEMBER,
            acting_user=self.manager_user,
            assigned_coach_id=self.coach_user.id,
        )

        # Manager cannot appoint another manager or demote/remove owner
        with self.assertRaises(PermissionError):
            add_academy_member(
                self.academy.id, self.player_user.id, role=ACADEMY_ROLE_MANAGER, acting_user=self.manager_user
            )
        owner_mem = AcademyMember.query.filter_by(
            academy_id=self.academy.id, user_id=self.owner_user.id
        ).first()
        with self.assertRaises(PermissionError):
            update_academy_member_hierarchy(
                self.academy.id, owner_mem.id, self.manager_user, new_role=ACADEMY_ROLE_COACH
            )
        with self.assertRaises(PermissionError):
            remove_academy_member(self.academy.id, mgr_mem.id, self.manager_user)

        # Permissions matrix checks
        self.assertFalse(
            has_permission(self.manager_user, PERM_ACADEMY_MANAGERS_APPOINT, scope={"academy": self.academy})
        )
        self.assertFalse(
            has_permission(self.manager_user, PERM_ACADEMY_OWNERSHIP_TRANSFER, scope={"academy": self.academy})
        )
        self.assertTrue(
            has_permission(self.owner_user, PERM_ACADEMY_OWNERSHIP_TRANSFER, scope={"academy": self.academy})
        )

        # PII visibility: Coach sees assigned player, not unassigned manager
        self.assertTrue(can_view_member_pii(self.coach_user, self.academy, player_mem))
        self.assertFalse(can_view_member_pii(self.coach_user, self.academy, mgr_mem))
        self.assertTrue(can_view_member_pii(self.player_user, self.academy, player_mem))
        self.assertFalse(can_view_member_pii(self.player_user, self.academy, coach_mem))

    def test_03_invitations_for_existing_accounts(self):
        inv = invite_academy_member(
            self.academy.id, self.owner_user, email=self.player_user.email, role=ACADEMY_ROLE_MEMBER
        )
        self.assertEqual(inv.membership_status, "INVITED")
        respond_to_academy_invitation(self.academy.id, self.player_user.id, accept=True)
        db.session.refresh(inv)
        self.assertEqual(inv.membership_status, "ACTIVE")

    def test_04_owner_leave_and_transfer_blocked_until_handover(self):
        from app.services.academy_service import add_academy_member

        other_acad = create_academy_directly(self.superadmin, {"name": "Second Club"})
        with self.assertRaises(ValueError):
            leave_academy_membership(self.owner_user.id, self.academy.id)
        with self.assertRaises(ValueError):
            transfer_user_academy_membership(self.owner_user.id, other_acad.id)

        mgr_mem = add_academy_member(
            self.academy.id, self.manager_user.id, role=ACADEMY_ROLE_MANAGER, acting_user=self.owner_user
        )
        transfer_academy_ownership(self.academy.id, self.owner_user, mgr_mem.id)
        db.session.refresh(self.academy)
        self.assertEqual(self.academy.owner_id, self.manager_user.id)

        # Previous owner (now manager) can leave
        leave_academy_membership(self.owner_user.id, self.academy.id)

    def test_05_active_academy_required_for_writes(self):
        unverified = Academy(name="Unverified Club", url_slug="unverified-club", status="UNVERIFIED")
        db.session.add(unverified)
        db.session.commit()

        with self.assertRaises(ValueError):
            onboard_academy_member(
                unverified.id,
                self.superadmin,
                full_name="Test Kid",
                dob_val="2000-01-01",
                gender="Male",
            )

    def test_06_db_partial_unique_constraints(self):
        other_acad = create_academy_directly(self.superadmin, {"name": "Another Club"})
        m1 = AcademyMember(
            academy_id=self.academy.id, user_id=self.player_user.id, role="member", membership_status="ACTIVE"
        )
        m2 = AcademyMember(
            academy_id=other_acad.id, user_id=self.player_user.id, role="member", membership_status="ACTIVE"
        )
        db.session.add(m1)
        db.session.commit()
        db.session.add(m2)
        with self.assertRaises(IntegrityError):
            db.session.commit()
        db.session.rollback()

    def test_07_quick_add_profile_without_login_and_under18_guardian_consent(self):
        minor_dob = (date.today() - timedelta(days=365 * 14)).isoformat()
        with self.assertRaises(ValueError):
            onboard_academy_member(
                self.academy.id,
                self.owner_user,
                full_name="Junior Player",
                dob_val=minor_dob,
                gender="Female",
            )

        mem, player, created = onboard_academy_member(
            self.academy.id,
            self.owner_user,
            full_name="Junior Player",
            dob_val=minor_dob,
            gender="Female",
            guardian_name="Parent Name",
            guardian_relationship="Mother",
            guardian_phone="9876543210",
            consent_method="otp",
        )
        self.assertTrue(created)
        self.assertEqual(mem.membership_status, "PENDING")
        self.assertEqual(mem.user.account_status, "PROFILE_ONLY")
        self.assertFalse(mem.user.is_active)
        self.assertIsNotNone(getattr(mem, "_pending_consent_token", None))

        confirm_guardian_consent(mem._pending_consent_token)
        db.session.refresh(mem)
        self.assertEqual(mem.membership_status, "ACTIVE")
        consent = GuardianConsent.query.filter_by(player_id=player.id).first()
        self.assertIsNotNone(consent.consented_at)

    def test_08_csv_limits_preview_role_restriction_and_formula_escape(self):
        self.assertEqual(escape_csv_cell("=CMD()"), "'=CMD()")
        self.assertEqual(escape_csv_cell("+123"), "'+123")
        self.assertEqual(escape_csv_cell("Normal Name"), "Normal Name")

        csv_content = (
            "Name,Email,Mobile,DOB,Gender,Role,Coach\n"
            "Bad Role,bad@example.com,9876543210,1998-01-01,Male,manager,\n"
            "Existing User,player1@example.com,9876543211,1999-05-05,Male,member,\n"
            "New Adult,newadult@example.com,9876543212,1997-03-03,Female,coach,\n"
        ).encode("utf-8")
        preview = preview_academy_csv(self.academy.id, self.owner_user, csv_content)
        self.assertEqual(preview["error_count"], 1)
        self.assertEqual(preview["valid_count"], 2)

        added, skipped = commit_academy_csv(self.academy.id, self.owner_user, preview["rows"])
        self.assertEqual(added, 2)
        self.assertEqual(skipped, 1)

        invited = AcademyMember.query.filter_by(
            academy_id=self.academy.id, user_id=self.player_user.id
        ).first()
        self.assertEqual(invited.membership_status, "INVITED")
        self.assertEqual(invited.source, "csv_import")

    def test_09_batches_operating_hours_and_durations(self):
        batch = create_academy_batch(
            self.academy.id,
            self.owner_user,
            name="Morning Slot",
            start_time_str="06:00",
            duration_minutes=120,
            days_of_week="Mon, Wed, Fri",
        )
        self.assertEqual(batch.end_time.strftime("%H:%M"), "08:00")

        # Reject before 6 AM, after 9 PM, or invalid duration
        with self.assertRaises(ValueError):
            create_academy_batch(
                self.academy.id, self.owner_user, "Too Early", "05:00", 60
            )
        with self.assertRaises(ValueError):
            create_academy_batch(
                self.academy.id, self.owner_user, "Too Late", "20:00", 120
            )
        with self.assertRaises(ValueError):
            create_academy_batch(
                self.academy.id, self.owner_user, "Bad Dur", "10:00", 90
            )

    def test_10_registration_academy_picker_rules_and_merge(self):
        t = Tournament(
            name="Open Cup",
            url_slug="open-cup",
            user_id=self.superadmin.id,
            start_date=date.today(),
            status="registration",
            is_published=True,
        )
        db.session.add(t)
        db.session.flush()

        p = Player(user_id=self.player_user.id, name="Player One", dob=date(1998, 1, 1), gender="Male")
        db.session.add(p)
        db.session.commit()

        # New academy -> creates UNVERIFIED (no owner) + PENDING membership
        snap_id, snap_name, offer_transfer = resolve_registration_academy_choice(
            user_id=self.player_user.id,
            player=p,
            tournament=t,
            academy_choice="new",
            other_academy_name="Brand New Club",
            other_academy_city="Delhi",
        )
        self.assertFalse(offer_transfer)
        new_acad = db.session.get(Academy, snap_id)
        self.assertEqual(new_acad.status, "UNVERIFIED")
        self.assertIsNone(new_acad.owner_id)
        pending = AcademyMember.query.filter_by(
            academy_id=new_acad.id, user_id=self.player_user.id
        ).first()
        self.assertEqual(pending.membership_status, "PENDING")

        # Duplicate merge moves pending member into target academy
        merge_academies(new_acad.id, self.academy.id, self.superadmin)
        db.session.refresh(new_acad)
        self.assertEqual(new_acad.status, "MERGED")
        self.assertEqual(new_acad.merged_into_id, self.academy.id)

    def test_11_url_validation_and_admin_audit_script(self):
        with self.assertRaises(ValueError):
            Academy(name="Bad URL Club", url_slug="bad-url", website_url="javascript:alert(1)")

        legacy_admin = User(
            username="legacyadmin",
            email="legacy@example.com",
            role="admin",
            account_status="ACTIVE",
        )
        legacy_admin.set_password("Pass123!")
        db.session.add(legacy_admin)
        db.session.commit()

        report = collect_admin_audit_report()
        self.assertTrue(any(r["user"].id == legacy_admin.id for r in report))

        changed = apply_admin_downgrades([legacy_admin.id], actor_user_id=self.superadmin.id)
        self.assertEqual(len(changed), 1)
        db.session.refresh(legacy_admin)
        self.assertEqual(legacy_admin.role, "user")
        log = AuditLog.query.filter_by(action_type="ADMIN_ROLE_DOWNGRADED", target_id=legacy_admin.id).first()
        self.assertIsNotNone(log)

    def test_12_export_players_to_academies(self):
        from scripts.export_players_to_academies import export_players_to_academies

        p_adult = Player(
            name="Adult Player",
            dob=date(1996, 5, 10),
            gender="Male",
            academy="Baseline Elite Academy",
        )
        p_minor = Player(
            name="Minor Player",
            dob=date.today() - timedelta(days=365 * 13),
            gender="Female",
            academy="New Unverified Club",
        )
        p_ind = Player(
            name="Indie Player",
            dob=date(1995, 1, 1),
            gender="Male",
            academy="Independent",
        )
        db.session.add_all([p_adult, p_minor, p_ind])
        db.session.commit()

        dry = export_players_to_academies(apply=False)
        self.assertEqual(dry["skipped_independent"], 1)
        self.assertEqual(dry["skipped_unverified"], 1)
        self.assertEqual(dry["linked_active"], 1)

        res = export_players_to_academies(apply=True)
        self.assertEqual(res["linked_active"], 1)
        self.assertEqual(res["created_pending"], 0)
        self.assertEqual(res["skipped_unverified"], 1)
        self.assertEqual(res["skipped_independent"], 1)

        self.assertIsNone(Academy.query.filter_by(name="New Unverified Club").first())

    def test_13_canonical_case_insensitive_academy_matching(self):
        from scripts.export_players_to_academies import export_players_to_academies

        actf = create_academy_directly(self.superadmin, {"name": "Ahmedabad City Tennis Foundation"})
        nsa = create_academy_directly(self.superadmin, {"name": "Navrang Sports Academy"})
        esa = create_academy_directly(self.superadmin, {"name": "Eklavya Sports Academy"})

        p1 = Player(name="P One", dob=date(1995, 1, 1), gender="Male", academy="ahmedabad city tennis foundation")
        p2 = Player(name="P Two", dob=date(1996, 1, 1), gender="Female", academy="NAVRANG SPORTS ACADEMY")
        p3 = Player(name="P Three", dob=date(1997, 1, 1), gender="Male", academy="eklavya  Sports  Academy")
        db.session.add_all([p1, p2, p3])
        db.session.commit()

        res = export_players_to_academies(apply=True)
        self.assertEqual(res["linked_active"], 3)

        for player_obj, expected_acad in ((p1, actf), (p2, nsa), (p3, esa)):
            mem = AcademyMember.query.filter_by(
                academy_id=expected_acad.id, user_id=player_obj.user_id, membership_status="ACTIVE"
            ).first()
            self.assertIsNotNone(mem)

        # Also verify tournament registration "new" input in any case maps to existing academy
        t = Tournament(
            name="City Open",
            url_slug="city-open",
            user_id=self.superadmin.id,
            start_date=date.today(),
            status="registration",
            is_published=True,
        )
        db.session.add(t)
        db.session.commit()

        snap_id, snap_name, _ = resolve_registration_academy_choice(
            user_id=self.player_user.id,
            player=None,
            tournament=t,
            academy_choice="new",
            other_academy_name="AHMEDABAD CITY TENNIS FOUNDATION",
        )
        self.assertEqual(snap_id, actf.id)
        self.assertEqual(snap_name, "Ahmedabad City Tennis Foundation")
