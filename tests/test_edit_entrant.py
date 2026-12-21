import os
import tempfile
import unittest

from app import create_app
from app.domain.models import Category, Participant, Player, TeamMember, Tournament, User, db


class TestEditEntrant(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        db_fd, cls.db_path = tempfile.mkstemp(suffix=".db")
        os.close(db_fd)
        class TestConfig:
            TESTING = True
            SECRET_KEY = "test-secret"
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
        TeamMember.query.delete()
        Participant.query.delete()
        Category.query.delete()
        Tournament.query.delete()
        Player.query.delete()
        User.query.delete()
        db.session.commit()

        self.admin = User(username="org_edit", email="org_edit@example.com", role="admin")
        self.admin.set_password("pass123")
        db.session.add(self.admin)
        db.session.flush()

        self.tournament = Tournament(
            name="Edit Test Open",
            url_slug="edit-test-open",
            user_id=self.admin.id,
            status="registration",
            registration_status="OPEN",
            is_published=True,
        )
        db.session.add(self.tournament)
        db.session.flush()

        self.singles_cat = Category(
            tournament_id=self.tournament.id,
            name="Men's Singles",
            gender="Male",
            format="single_elimination",
            status="setup",
        )
        self.doubles_cat = Category(
            tournament_id=self.tournament.id,
            name="Men's Doubles",
            gender="Male",
            format="doubles_elimination",
            max_players_per_team=2,
            require_partner_on_registration=True,
            status="setup",
        )
        self.team_cat = Category(
            tournament_id=self.tournament.id,
            name="Team Championship",
            gender="Open",
            format="team_doubles_championship",
            max_players_per_team=5,
            status="setup",
        )
        db.session.add_all([self.singles_cat, self.doubles_cat, self.team_cat])
        db.session.commit()

        with self.client.session_transaction() as sess:
            sess["user_id"] = self.admin.id
            sess["_user_id"] = str(self.admin.id)

    def test_edit_singles_participant_updates_participant_and_player(self):
        player = Player(name="Old Name", contact_number="9876543210", email="old@example.com", gender="Male")
        db.session.add(player)
        db.session.flush()

        part = Participant(
            tournament_id=self.tournament.id,
            category_id=self.singles_cat.id,
            player_id=player.id,
            name="Old Name",
            mobile="9876543210",
            email="old@example.com",
        )
        db.session.add(part)
        db.session.commit()

        url = f"/tournaments/{self.tournament.url_slug}/categories/{self.singles_cat.id}/manage"
        res = self.client.post(
            url,
            data={
                "action": "edit_participant",
                "participant_id": part.id,
                "participant_name": "Updated Player",
                "participant_age": "24",
                "participant_mobile": "9123456789",
                "participant_email": "updated@example.com",
            },
            follow_redirects=True,
        )
        assert res.status_code == 200
        html = res.get_data(as_text=True)
        assert "UPDATED PLAYER" in html
        assert "edit-entrant-btn" in html

        db.session.refresh(part)
        db.session.refresh(player)
        assert part.name == "UPDATED PLAYER"
        assert part.mobile == "9123456789"
        assert part.email == "updated@example.com"
        assert part.age == 24
        assert player.name == "UPDATED PLAYER"
        assert player.contact_number == "9123456789"
        assert player.email == "updated@example.com"
        assert player.age == 24

    def test_edit_doubles_participant_updates_both_players(self):
        p1 = Player(name="Alice One", contact_number="9876543210", gender="Female")
        p2 = Player(name="Bob Two", contact_number="9876543211", gender="Male")
        db.session.add_all([p1, p2])
        db.session.flush()

        part = Participant(
            tournament_id=self.tournament.id,
            category_id=self.doubles_cat.id,
            player_id=p1.id,
            player2_id=p2.id,
            name="Alice One / Bob Two",
            mobile="9876543210",
            partner_name="Bob Two",
            partner_mobile="9876543211",
        )
        db.session.add(part)
        db.session.commit()

        url = f"/tournaments/{self.tournament.url_slug}/categories/{self.doubles_cat.id}/manage"
        res = self.client.post(
            url,
            data={
                "action": "edit_participant",
                "participant_id": part.id,
                "participant_name": "Alice Updated",
                "participant_age": "26",
                "participant_mobile": "9988776655",
                "participant_email": "alice@example.com",
                "partner_name": "Bob Updated",
                "partner_age": "28",
                "partner_mobile": "9988776644",
                "partner_email": "bob@example.com",
            },
            follow_redirects=True,
        )
        assert res.status_code == 200

        db.session.refresh(part)
        db.session.refresh(p1)
        db.session.refresh(p2)
        assert part.name == "ALICE UPDATED / BOB UPDATED"
        assert part.partner_name == "BOB UPDATED"
        assert part.partner_mobile == "9988776644"
        assert p1.name == "ALICE UPDATED"
        assert p1.age == 26
        assert p2.name == "BOB UPDATED"
        assert p2.contact_number == "9988776644"
        assert p2.email == "bob@example.com"
        assert p2.age == 28

    def test_edit_participant_invalid_input_does_not_persist(self):
        player = Player(name="Valid Name", contact_number="9876543210", gender="Male")
        db.session.add(player)
        db.session.flush()

        part = Participant(
            tournament_id=self.tournament.id,
            category_id=self.singles_cat.id,
            player_id=player.id,
            name="Valid Name",
            mobile="9876543210",
        )
        db.session.add(part)
        db.session.commit()

        url = f"/tournaments/{self.tournament.url_slug}/categories/{self.singles_cat.id}/manage"
        res = self.client.post(
            url,
            data={
                "action": "edit_participant",
                "participant_id": part.id,
                "participant_name": "Valid Name",
                "participant_mobile": "123",  # invalid
            },
            follow_redirects=True,
        )
        assert res.status_code == 200
        db.session.refresh(part)
        assert part.mobile == "9876543210"

    def test_edit_team_mode_rostered_player_without_participant_id(self):
        p1 = Player(name="Rostered Player", contact_number="9876500001", gender="Male")
        db.session.add(p1)
        db.session.flush()

        team_part = Participant(
            tournament_id=self.tournament.id,
            category_id=self.team_cat.id,
            name="Team Alpha",
        )
        db.session.add(team_part)
        db.session.flush()

        tm = TeamMember(participant_id=team_part.id, player_id=p1.id, role="player")
        db.session.add(tm)
        db.session.commit()

        url = f"/tournaments/{self.tournament.url_slug}/categories/{self.team_cat.id}/manage"
        res = self.client.post(
            url,
            data={
                "action": "edit_participant",
                "participant_id": "",
                "player_id": p1.id,
                "participant_name": "Rostered Fixed",
                "participant_age": "31",
                "participant_mobile": "9876500099",
                "participant_email": "rostered@example.com",
            },
            follow_redirects=True,
        )
        assert res.status_code == 200
        html = res.get_data(as_text=True)
        assert "ROSTERED FIXED" in html

        db.session.refresh(p1)
        assert p1.name == "ROSTERED FIXED"
        assert p1.contact_number == "9876500099"
        assert p1.email == "rostered@example.com"
        assert p1.age == 31
