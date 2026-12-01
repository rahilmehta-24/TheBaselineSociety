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
        self.client = self.app.test_client()
        Registration.query.delete()
        Category.query.delete()
        Tournament.query.delete()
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
            f"partner_age_{self.doubles_cat.id}": "24",
            f"partner_mobile_{self.doubles_cat.id}": "9123456780",
            f"partner_gender_{self.doubles_cat.id}": "Male",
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
            f"partner_age_{self.doubles_cat.id}": "25",
            f"partner_mobile_{self.doubles_cat.id}": "9123456780",
            f"partner_gender_{self.doubles_cat.id}": "Male",
        }
        res = self.client.post("/t/mumbai-open/register", data=payload, follow_redirects=True)
        assert res.status_code == 200
        reg = Registration.query.filter_by(category_id=self.doubles_cat.id).first()
        assert reg is not None
        assert reg.partner_name == "Rohit Sharma"
