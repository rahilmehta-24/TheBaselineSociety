import os
import tempfile
import unittest

from app import create_app
from app.domain.models import Category, Registration, Tournament, User, db
from app.services.utils.validation import validate_partner_name


def test_empty_partner_when_required():
    """Empty or None partner name should be rejected when required."""
    ok, err = validate_partner_name(None, required=True)
    assert not ok
    assert "required" in err.lower()

    ok, err = validate_partner_name("", required=True)
    assert not ok
    assert "required" in err.lower()

    ok, err = validate_partner_name("   ", required=True)
    assert not ok
    assert "required" in err.lower()


def test_empty_partner_when_optional():
    """Empty or None partner name is allowed when not required."""
    ok, res = validate_partner_name(None, required=False)
    assert ok
    assert res is None

    ok, res = validate_partner_name("", required=False)
    assert ok
    assert res is None


def test_placeholder_rejection():
    """Common placeholders and evasive strings must be rejected."""
    placeholders = [
        "TBD",
        "tba",
        "tbc",
        "T.B.D.",
        "To Be Decided",
        "to be announced",
        "N/A",
        "na",
        "None",
        "no partner",
        "no one",
        "nobody",
        "nil",
        "null",
        "not yet",
        "dont know",
        "don't know",
        "Later",
        "will confirm",
        "will update",
        "will tell later",
        "pending",
        "self",
        "myself",
        "same",
        "me",
        "alone",
        "solo",
        "looking for partner",
        "need partner",
        "find partner",
        "random",
        "any",
        "anyone",
        "player 2",
        "partner",
        "dummy",
        "test",
        "asdf",
        "xyz",
        "anonymous",
        "unknown",
    ]
    for p in placeholders:
        ok, err = validate_partner_name(p, primary_player_name="Vatsal Parikh", required=True)
        assert not ok, f"Expected placeholder '{p}' to be rejected, but it was accepted."
        assert "valid doubles partner name" in err.lower() or "placeholders" in err.lower()


def test_symbol_and_gibberish_rejection():
    """Symbols, punctuation, and single character inputs must be rejected."""
    bad_inputs = ["-", "--", "...", "???", ",,", "123", "a", "x", "   -   ", "!!!"]
    for b in bad_inputs:
        ok, err = validate_partner_name(b, required=True)
        assert not ok, f"Expected '{b}' to be rejected, but it was accepted."


def test_self_partner_rejection():
    """Partner cannot be the same as the primary registering player."""
    ok, err = validate_partner_name(
        "Vatsal Parikh", primary_player_name="Vatsal Parikh", required=True
    )
    assert not ok
    assert "cannot be the same" in err.lower()

    # Case insensitive self check
    ok, err = validate_partner_name(
        "vatsal parikh", primary_player_name="Vatsal Parikh", required=True
    )
    assert not ok
    assert "cannot be the same" in err.lower()


def test_smart_bracketed_noise_extraction():
    """System smartly extracts real partner name from bracketed noise."""
    ok, clean_name = validate_partner_name(
        "Rohit Sharma (TBD)", primary_player_name="Vatsal Parikh", required=True
    )
    assert ok
    assert clean_name == "Rohit Sharma"

    ok, clean_name = validate_partner_name(
        "Aarav Mehta [Looking for partner]", primary_player_name="Vatsal Parikh", required=True
    )
    assert ok
    assert clean_name == "Aarav Mehta"


def test_smart_prefix_suffix_noise_extraction():
    """System smartly extracts real name from noise prefixes and suffixes."""
    ok, clean_name = validate_partner_name(
        "TBD - Rohit Sharma", primary_player_name="Vatsal Parikh", required=True
    )
    assert ok
    assert clean_name == "Rohit Sharma"

    ok, clean_name = validate_partner_name(
        "Partner: Rohit Sharma", primary_player_name="Vatsal Parikh", required=True
    )
    assert ok
    assert clean_name == "Rohit Sharma"


def test_smart_compound_pair_extraction():
    """When both players are entered in the partner field, smartly isolate the real partner."""
    # Primary player is first: "Vatsal Parikh & Rohit Sharma"
    ok, clean_name = validate_partner_name(
        "Vatsal Parikh & Rohit Sharma", primary_player_name="Vatsal Parikh", required=True
    )
    assert ok
    assert clean_name == "Rohit Sharma"

    # Primary player is second: "Rohit Sharma / Vatsal Parikh"
    ok, clean_name = validate_partner_name(
        "Rohit Sharma / Vatsal Parikh", primary_player_name="Vatsal Parikh", required=True
    )
    assert ok
    assert clean_name == "Rohit Sharma"

    # With commas: "Vatsal Parikh, Rohit Sharma"
    ok, clean_name = validate_partner_name(
        "Vatsal Parikh, Rohit Sharma", primary_player_name="Vatsal Parikh", required=True
    )
    assert ok
    assert clean_name == "Rohit Sharma"

    # Discard placeholder in compound: "Rohit Sharma & TBD"
    ok, clean_name = validate_partner_name(
        "Rohit Sharma & TBD", primary_player_name="Vatsal Parikh", required=True
    )
    assert ok
    assert clean_name == "Rohit Sharma"


def test_valid_partner_names():
    """Standard legitimate names are accepted and cleaned."""
    valid_names = [
        "Rohit Sharma",
        "Jean-Luc Picard",
        "Mohd. Shami",
        "Mary Jane Watson",
        "Aditi Rao",
    ]
    for name in valid_names:
        ok, clean_name = validate_partner_name(
            name, primary_player_name="Vatsal Parikh", required=True
        )
        assert ok, f"Expected '{name}' to be accepted."
        assert len(clean_name) >= 2


class PartnerValidationIntegrationTestCase(unittest.TestCase):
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
        from app.domain.models import Participant, Player

        self.client = self.app.test_client()
        Participant.query.delete()
        Registration.query.delete()
        Category.query.delete()
        Tournament.query.delete()
        Player.query.delete()
        User.query.delete()
        db.session.commit()

        # Create organizer user
        self.org_user = User(username="organizer", email="org@example.com", role="tournament_admin")
        self.org_user.set_password("pass123")
        db.session.add(self.org_user)
        db.session.flush()

        # Create tournament
        self.tournament = Tournament(
            name="Mumbai Open",
            url_slug="mumbai-open",
            user_id=self.org_user.id,
            status="registration",
            registration_status="OPEN",
            is_published=True,
            payment_upi_id="org@upi",
        )
        db.session.add(self.tournament)
        db.session.flush()

        # Create doubles category
        self.doubles_cat = Category(
            tournament_id=self.tournament.id,
            name="Men's DOUBLES - Knock Out",
            gender="Mens",
            format="single_elimination",
            entry_fee=500.0,
            max_players_per_team=2,
            registration_status="OPEN",
            is_registration_open=True,
        )
        db.session.add(self.doubles_cat)
        db.session.commit()

    def test_registration_denied_when_doubles_partner_missing(self):
        """Public registration for doubles must be denied if partner name is missing."""
        payload = {
            "category_id": [self.doubles_cat.id],
            "guest_name": "Vatsal Parikh",
            "guest_mobile": "9876543210",
            "guest_email": "vatsal@example.com",
            "guest_age": "24",
            "guest_gender": "Male",
            "payment_method": "online",
            "transaction_id": "UTR9876543210",
            # No partner_name_{cat.id} provided
        }
        res = self.client.post("/t/mumbai-open/register", data=payload, follow_redirects=True)
        assert res.status_code == 200
        # Check flash error
        assert "required" in res.get_data(as_text=True).lower()
        # Ensure no registration was created
        assert Registration.query.count() == 0

    def test_registration_denied_when_doubles_partner_is_placeholder(self):
        """Public registration for doubles must be denied if partner name is 'TBD' or 'N/A'."""
        payload = {
            "category_id": [self.doubles_cat.id],
            "guest_name": "Vatsal Parikh",
            "guest_mobile": "9876543210",
            "guest_email": "vatsal@example.com",
            "guest_age": "24",
            "guest_gender": "Male",
            "payment_method": "online",
            "transaction_id": "UTR9876543210",
            f"partner_name_{self.doubles_cat.id}": "TBD",
            f"partner_dob_{self.doubles_cat.id}": "2001-05-10",
            f"partner_mobile_{self.doubles_cat.id}": "9123456780",
            f"partner_gender_{self.doubles_cat.id}": "Male",
            f"partner_academy_choice_{self.doubles_cat.id}": "independent",
        }
        res = self.client.post("/t/mumbai-open/register", data=payload, follow_redirects=True)
        assert res.status_code == 200
        html = res.get_data(as_text=True).lower()
        assert "placeholders such as" in html or "tbd" in html
        assert Registration.query.count() == 0

    def test_registration_accepted_and_smart_name_cleaned(self):
        """Public registration accepts valid partner name and smartly cleans noise."""
        payload = {
            "category_id": [self.doubles_cat.id],
            "guest_name": "Vatsal Parikh",
            "guest_mobile": "9876543210",
            "guest_email": "vatsal@example.com",
            "guest_age": "24",
            "guest_gender": "Male",
            "payment_method": "online",
            "transaction_id": "UTR9876543210",
            f"partner_name_{self.doubles_cat.id}": "Rohit Sharma (TBD)",
            f"partner_dob_{self.doubles_cat.id}": "2000-05-10",
            f"partner_mobile_{self.doubles_cat.id}": "9123456780",
            f"partner_gender_{self.doubles_cat.id}": "Male",
            f"partner_academy_choice_{self.doubles_cat.id}": "independent",
        }
        res = self.client.post("/t/mumbai-open/register", data=payload, follow_redirects=True)
        assert res.status_code == 200
        reg = Registration.query.filter_by(category_id=self.doubles_cat.id).first()
        assert reg is not None
        assert reg.partner_name == "ROHIT SHARMA"

    def test_grouped_approval_does_not_leak_partner_into_surprise_doubles(self):
        """Grouped approval must not copy doubles partner into individual-entry Surprise Doubles."""
        from app.domain.models import Participant, Player

        surprise_cat = Category(
            tournament_id=self.tournament.id,
            name="Surprise Doubles - Team Game",
            gender="Open",
            format="single_elimination",
            entry_fee=500.0,
            require_partner_on_registration=False,
            registration_status="OPEN",
            is_registration_open=True,
        )
        self.org_user.role = "admin"
        player = Player(name="Rahil Mehta", contact_number="9876543210", gender="Male")
        db.session.add_all([surprise_cat, player])
        db.session.flush()

        reg_doubles = Registration(
            tournament_id=self.tournament.id,
            category_id=self.doubles_cat.id,
            user_id=self.org_user.id,
            player_id=player.id,
            status="pending",
            amount_due=500.0,
        )
        reg_surprise = Registration(
            tournament_id=self.tournament.id,
            category_id=surprise_cat.id,
            user_id=self.org_user.id,
            player_id=player.id,
            status="pending",
            amount_due=500.0,
        )
        db.session.add_all([reg_doubles, reg_surprise])
        db.session.commit()

        with self.client.session_transaction() as sess:
            sess["user_id"] = self.org_user.id
            sess["_user_id"] = str(self.org_user.id)

        res = self.client.post(
            "/tournaments/mumbai-open/manage",
            data={
                "action": "approve_registration",
                "registration_ids": f"{reg_doubles.id},{reg_surprise.id}",
                "approval_mode": "approve_entry",
                "partner_name": "Tapan Patel",
                "partner_mobile": "9601833746",
            },
            follow_redirects=True,
        )
        assert res.status_code == 200

        p_doubles = Participant.query.filter_by(category_id=self.doubles_cat.id).first()
        p_surprise = Participant.query.filter_by(category_id=surprise_cat.id).first()
        assert p_doubles is not None
        assert p_doubles.name == "RAHIL MEHTA / TAPAN PATEL"
        assert p_doubles.partner_name == "TAPAN PATEL"
        assert p_doubles.player2_id is not None

        assert p_surprise is not None
        assert p_surprise.name == "RAHIL MEHTA"
        assert p_surprise.partner_name is None
        assert p_surprise.player2_id is None
        db.session.refresh(reg_surprise)
        assert reg_surprise.player2_id is None
        assert reg_surprise.partner_name is None

    def test_delete_participant_cancels_registration_allowing_reregistration(self):
        """Removing a Participant must cancel its approved Registration so player/partner can re-register."""
        from app.domain.models import Participant, Player

        surprise_cat = Category(
            tournament_id=self.tournament.id,
            name="Surprise Doubles - Team Game",
            gender="Open",
            format="single_elimination",
            entry_fee=500.0,
            require_partner_on_registration=False,
            registration_status="OPEN",
            is_registration_open=True,
        )
        self.org_user.role = "admin"
        p1 = Player(name="Rahil Mehta", contact_number="9876543210", gender="Male")
        p2 = Player(name="Tapan Patel", contact_number="9601833746", gender="Male")
        db.session.add_all([surprise_cat, p1, p2])
        db.session.flush()

        reg = Registration(
            tournament_id=self.tournament.id,
            category_id=surprise_cat.id,
            user_id=self.org_user.id,
            player_id=p1.id,
            player2_id=p2.id,
            partner_name="Tapan Patel",
            status="approved",
            amount_due=500.0,
        )
        part = Participant(
            tournament_id=self.tournament.id,
            category_id=surprise_cat.id,
            player_id=p1.id,
            player2_id=p2.id,
            partner_name="Tapan Patel",
            name="Rahil Mehta / Tapan Patel",
        )
        db.session.add_all([reg, part])
        db.session.commit()

        with self.client.session_transaction() as sess:
            sess["user_id"] = self.org_user.id
            sess["_user_id"] = str(self.org_user.id)

        del_res = self.client.post(
            "/tournaments/mumbai-open/manage",
            data={
                "action": "delete_participant",
                "participant_id": part.id,
                "audit_reason": "Wrong pair entry",
            },
            follow_redirects=True,
        )
        assert del_res.status_code == 200
        db.session.refresh(reg)
        assert reg.status == "cancelled"

        # Now Tapan Patel can register on /register as a guest for Surprise Doubles - Team Game
        with self.client.session_transaction() as sess:
            sess.clear()
        reg_res = self.client.post(
            "/t/mumbai-open/register",
            data={
                "category_id": [surprise_cat.id],
                "guest_name": "Tapan Patel",
                "guest_mobile": "9601833746",
                "guest_email": "1812tapanp@gmail.com",
                "guest_age": "28",
                "guest_gender": "Male",
                "payment_method": "cash",
            },
            follow_redirects=True,
        )
        assert reg_res.status_code == 200
        assert "Duplicate entry is not allowed" not in reg_res.get_data(as_text=True)
        new_reg = Registration.query.filter_by(
            category_id=surprise_cat.id, player_id=p2.id, status="pending"
        ).first()
        assert new_reg is not None

    def test_same_person_can_register_for_different_category(self):
        """Same person (name + mobile) can register for Category A and then Category B, reusing the same Player."""
        from app.domain.models import Player

        singles_cat = Category(
            tournament_id=self.tournament.id,
            name="Men's Singles",
            gender="Male",
            format="single_elimination",
            entry_fee=600.0,
            registration_status="OPEN",
            is_registration_open=True,
        )
        surprise_cat = Category(
            tournament_id=self.tournament.id,
            name="Surprise Doubles - Team Game",
            gender="Open",
            format="single_elimination",
            entry_fee=500.0,
            require_partner_on_registration=False,
            registration_status="OPEN",
            is_registration_open=True,
        )
        db.session.add_all([singles_cat, surprise_cat])
        db.session.commit()

        base_payload = {
            "guest_name": "Tapan Patel",
            "guest_mobile": "9601833746",
            "guest_email": "1812tapanp@gmail.com",
            "guest_age": "28",
            "guest_gender": "Male",
            "payment_method": "cash",
        }
        res1 = self.client.post(
            "/t/mumbai-open/register",
            data={**base_payload, "category_id": [singles_cat.id]},
            follow_redirects=True,
        )
        assert res1.status_code == 200

        res2 = self.client.post(
            "/t/mumbai-open/register",
            data={**base_payload, "category_id": [surprise_cat.id]},
            follow_redirects=True,
        )
        assert res2.status_code == 200
        assert "Duplicate entry is not allowed" not in res2.get_data(as_text=True)

        matching_players = Player.query.filter_by(contact_number="9601833746").all()
        assert len(matching_players) == 1
        regs = Registration.query.filter_by(player_id=matching_players[0].id).all()
        assert {r.category_id for r in regs} == {singles_cat.id, surprise_cat.id}

    def test_partner_sibling_shared_phone_does_not_collide(self):
        """Partner lookup must match (contact_number, lower(name)) so siblings sharing a phone stay distinct."""
        from app.domain.models import Player

        sibling = Player(name="Shruti Vaidya", contact_number="9904808886", gender="Female")
        db.session.add(sibling)
        db.session.commit()

        res = self.client.post(
            "/t/mumbai-open/register",
            data={
                "category_id": [self.doubles_cat.id],
                "guest_name": "Rahil Mehta",
                "guest_mobile": "9876543210",
                "guest_email": "rahil@example.com",
                "guest_age": "25",
                "guest_gender": "Male",
                "payment_method": "cash",
                f"partner_name_{self.doubles_cat.id}": "Hridhyah Vaidya",
                f"partner_dob_{self.doubles_cat.id}": "2015-05-10",
                f"partner_mobile_{self.doubles_cat.id}": "9904808886",
                f"partner_gender_{self.doubles_cat.id}": "Male",
                f"partner_academy_choice_{self.doubles_cat.id}": "independent",
            },
            follow_redirects=True,
        )
        assert res.status_code == 200
        reg = Registration.query.filter_by(category_id=self.doubles_cat.id).first()
        assert reg is not None
        assert reg.partner_name == "HRIDHYAH VAIDYA"
        assert reg.player2_id != sibling.id

    def test_register_rejects_when_doubles_partner_already_in_category(self):
        """Public /register must reject when the chosen doubles partner is already registered in that category."""
        from app.domain.models import Participant, Player

        existing_partner = Player(name="Tapan Patel", contact_number="9601833746", gender="Male")
        db.session.add(existing_partner)
        db.session.flush()
        db.session.add(
            Participant(
                tournament_id=self.tournament.id,
                category_id=self.doubles_cat.id,
                player_id=existing_partner.id,
                name="Tapan Patel / Someone Else",
            )
        )
        db.session.commit()

        res = self.client.post(
            "/t/mumbai-open/register",
            data={
                "category_id": [self.doubles_cat.id],
                "guest_name": "Rahil Mehta",
                "guest_mobile": "9876543210",
                "guest_email": "rahil@example.com",
                "guest_age": "25",
                "guest_gender": "Male",
                "payment_method": "cash",
                f"partner_name_{self.doubles_cat.id}": "Tapan Patel",
                f"partner_dob_{self.doubles_cat.id}": "1998-05-10",
                f"partner_mobile_{self.doubles_cat.id}": "9601833746",
                f"partner_gender_{self.doubles_cat.id}": "Male",
                f"partner_academy_choice_{self.doubles_cat.id}": "independent",
            },
            follow_redirects=True,
        )
        assert res.status_code == 200
        assert "Doubles partner is already registered" in res.get_data(as_text=True)
        assert Registration.query.count() == 0

    def test_approve_registration_skips_duplicate_participant(self):
        """approve_registration must not create a duplicate Participant if player/partner is already in category."""
        from app.domain.models import Participant, Player

        self.org_user.role = "admin"
        p1 = Player(name="Rahil Mehta", contact_number="9876543210", gender="Male")
        p2 = Player(name="Tapan Patel", contact_number="9601833746", gender="Male")
        db.session.add_all([p1, p2])
        db.session.flush()

        db.session.add(
            Participant(
                tournament_id=self.tournament.id,
                category_id=self.doubles_cat.id,
                player_id=p2.id,
                name="Tapan Patel / Partner",
            )
        )
        reg = Registration(
            tournament_id=self.tournament.id,
            category_id=self.doubles_cat.id,
            user_id=self.org_user.id,
            player_id=p1.id,
            player2_id=p2.id,
            partner_name="Tapan Patel",
            status="pending",
            amount_due=500.0,
        )
        db.session.add(reg)
        db.session.commit()

        with self.client.session_transaction() as sess:
            sess["user_id"] = self.org_user.id
            sess["_user_id"] = str(self.org_user.id)

        res = self.client.post(
            "/tournaments/mumbai-open/manage",
            data={
                "action": "approve_registration",
                "registration_ids": str(reg.id),
                "approval_mode": "approve_entry",
            },
            follow_redirects=True,
        )
        assert res.status_code == 200
        assert "already in this category" in res.get_data(as_text=True)
        db.session.refresh(reg)
        assert reg.status == "pending"
        assert Participant.query.filter_by(category_id=self.doubles_cat.id).count() == 1

    def test_add_participant_strips_partner_for_singles_category(self):
        """add_participant must ignore leftover partner fields when target category does not require a partner."""
        from app.domain.models import Participant

        singles_cat = Category(
            tournament_id=self.tournament.id,
            name="Men's Singles",
            gender="Male",
            format="single_elimination",
            entry_fee=600.0,
        )
        self.org_user.role = "admin"
        db.session.add(singles_cat)
        db.session.commit()

        with self.client.session_transaction() as sess:
            sess["user_id"] = self.org_user.id
            sess["_user_id"] = str(self.org_user.id)

        res = self.client.post(
            "/tournaments/mumbai-open/manage",
            data={
                "action": "add_participant",
                "category_id": singles_cat.id,
                "participant_name": "Rahil Mehta",
                "participant_dob": "1999-05-10",
                "participant_mobile": "9876543210",
                "participant_gender": "Male",
                "participant_academy_choice": "independent",
                "partner_name": "Tapan Patel",
                "partner_mobile": "9601833746",
            },
            follow_redirects=True,
        )
        assert res.status_code == 200
        part = Participant.query.filter_by(category_id=singles_cat.id).first()
        assert part is not None
        assert part.name == "RAHIL MEHTA"
        assert part.partner_name is None
        assert part.player2_id is None

    def test_category_manage_displays_both_ages_for_doubles_and_dash_for_missing(self):
        """Registered Entrants shows 'age1 / age2' for doubles and '-' when age is missing."""
        from datetime import date
        from app.domain.models import Participant, Player

        self.org_user.role = "admin"
        today = date.today()
        p1 = Player(name="Rahil Mehta", contact_number="9876543210", gender="Male", dob=date(today.year - 25, 1, 1))
        p2 = Player(name="Tapan Patel", contact_number="9601833746", gender="Male", dob=date(today.year - 28, 1, 1))
        p3 = Player(name="No Age Player", contact_number="9111111111", gender="Male")
        db.session.add_all([p1, p2, p3])
        db.session.flush()

        db.session.add_all([
            Participant(
                tournament_id=self.tournament.id,
                category_id=self.doubles_cat.id,
                player_id=p1.id,
                player2_id=p2.id,
                partner_name="Tapan Patel",
                name="Rahil Mehta / Tapan Patel",
                mobile="9876543210",
            ),
            Participant(
                tournament_id=self.tournament.id,
                category_id=self.doubles_cat.id,
                player_id=p1.id,
                player2_id=p3.id,
                partner_name="No Age Player",
                name="Rahil Mehta / No Age Player",
                mobile="9876543210",
            ),
            Participant(
                tournament_id=self.tournament.id,
                category_id=self.doubles_cat.id,
                player_id=p3.id,
                name="No Age Player",
                mobile="9111111111",
            ),
        ])
        db.session.commit()

        with self.client.session_transaction() as sess:
            sess["user_id"] = self.org_user.id
            sess["_user_id"] = str(self.org_user.id)

        res = self.client.get(f"/tournaments/{self.tournament.url_slug}/categories/{self.doubles_cat.id}/manage")
        assert res.status_code == 200
        html = res.get_data(as_text=True)
        assert "25 / 28" in html
        assert "25 / -" in html
        assert ">-<" in html

    def test_manage_tournament_displays_category_start_and_end_ist(self):
        """Category card displays naive IST start and end datetimes without double +05:30 shift."""
        from datetime import date, datetime

        self.org_user.role = "admin"
        self.doubles_cat.start_date = date(2026, 12, 18)
        self.doubles_cat.end_date = date(2026, 12, 20)
        self.doubles_cat.start_time = "06:00"
        self.doubles_cat.end_time = "19:00"
        self.doubles_cat.start_date_time = datetime(2026, 12, 18, 6, 0)
        db.session.commit()

        with self.client.session_transaction() as sess:
            sess["user_id"] = self.org_user.id
            sess["_user_id"] = str(self.org_user.id)

        res = self.client.get(f"/tournaments/{self.tournament.url_slug}/manage")
        assert res.status_code == 200
        html = res.get_data(as_text=True)
        assert "Dec 18 06:00 - 19:00" in html
        assert "Dec 19 06:00 - 19:00" in html
        assert "Dec 20 06:00 - 19:00 IST" in html
        assert "Dec 18, 11:30" not in html

    def test_setup_preview_bracket_is_deterministic_across_requests(self):
        """Repeated GET requests for a setup category must render the exact same preview bracket."""
        import re
        from app.domain.models import Participant

        singles_cat = Category(
            tournament_id=self.tournament.id,
            name="Boys U10 Singles",
            gender="Male",
            format="single_elimination",
            status="setup",
        )
        self.org_user.role = "admin"
        db.session.add(singles_cat)
        db.session.flush()

        for i in range(1, 7):
            db.session.add(
                Participant(
                    tournament_id=self.tournament.id,
                    category_id=singles_cat.id,
                    name=f"Preview Player {i}",
                )
            )
        db.session.commit()

        with self.client.session_transaction() as sess:
            sess["user_id"] = self.org_user.id
            sess["_user_id"] = str(self.org_user.id)

        url = f"/tournaments/{self.tournament.url_slug}/categories/{singles_cat.id}"
        html1 = self.client.get(url).get_data(as_text=True)
        html2 = self.client.get(url).get_data(as_text=True)

        order1 = re.findall(r"PREVIEW PLAYER \d+", html1)
        order2 = re.findall(r"PREVIEW PLAYER \d+", html2)
        assert len(order1) >= 6
        assert order1 == order2

    def test_enrolled_players_sorted_alphabetically_with_gender_column(self):
        """Enrolled Players table renders names in alphabetical order and shows Gender next to Player Name."""
        from app.domain.models import Participant, Player

        self.org_user.role = "admin"
        p_zoya = Player(name="Zoya Khan", contact_number="9111111111", gender="Female")
        p_arjun = Player(name="arjun Mehta", contact_number="9222222222", gender="Male")
        p_aarav = Player(name="Aarav Shah", contact_number="9333333333", gender="Male")
        db.session.add_all([p_zoya, p_arjun, p_aarav])
        db.session.flush()

        for p in (p_zoya, p_arjun, p_aarav):
            db.session.add(
                Participant(
                    tournament_id=self.tournament.id,
                    category_id=self.doubles_cat.id,
                    player_id=p.id,
                    name=p.name,
                    gender=p.gender,
                )
            )
        db.session.commit()

        with self.client.session_transaction() as sess:
            sess["user_id"] = self.org_user.id
            sess["_user_id"] = str(self.org_user.id)

        res = self.client.get(f"/tournaments/{self.tournament.url_slug}/manage")
        assert res.status_code == 200
        html = res.get_data(as_text=True)

        assert ">Gender<" in html
        assert ">Female<" in html
        assert ">Male<" in html
        idx_aarav = html.index("AARAV SHAH")
        idx_arjun = html.index("ARJUN MEHTA")
        idx_zoya = html.index("ZOYA KHAN")
        assert idx_aarav < idx_arjun < idx_zoya

    def test_duplicate_add_participant_does_not_flash_empty_success(self):
        """Duplicate add_participant must flash error only, without empty 'Added participant(s):'."""
        surprise_cat = Category(
            tournament_id=self.tournament.id,
            name="Surprise Doubles - Team Game",
            gender="Open",
            format="single_elimination",
            entry_fee=500.0,
            require_partner_on_registration=False,
        )
        self.org_user.role = "admin"
        db.session.add(surprise_cat)
        db.session.commit()

        with self.client.session_transaction() as sess:
            sess["user_id"] = self.org_user.id
            sess["_user_id"] = str(self.org_user.id)

        payload = {
            "action": "add_participant",
            "category_id": surprise_cat.id,
            "participant_name": "Tapan Patel",
            "participant_dob": "1998-05-10",
            "participant_mobile": "9601833746",
            "participant_gender": "Male",
            "participant_academy_choice": "independent",
        }
        res1 = self.client.post("/tournaments/mumbai-open/manage", data=payload, follow_redirects=True)
        assert res1.status_code == 200
        assert "Added participant(s): Tapan Patel" in res1.get_data(as_text=True)

        res2 = self.client.post("/tournaments/mumbai-open/manage", data=payload, follow_redirects=True)
        assert res2.status_code == 200
        html2 = res2.get_data(as_text=True)
        assert "Duplicate entry is not allowed" in html2
        assert "Added participant(s):" not in html2
