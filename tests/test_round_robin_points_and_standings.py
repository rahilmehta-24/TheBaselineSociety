import os
import tempfile
import unittest

from app import create_app
from app.domain.models import Category, Group, Match, Participant, Player, Tournament, User, db
from app.services.format_engine.group_stage.logic import GroupStageFormat
from app.services.tennis_logic import validate_points_score


class RoundRobinPointsAndStandingsTestCase(unittest.TestCase):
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

    def tearDown(self):
        db.session.remove()

    def test_points_format_first_to_11_without_win_by_2(self):
        # 11-10 is valid (first to 11 wins, no win-by-2)
        s1, s2, winner = validate_points_score(
            10, 10, 20, "11", "10", points_to_win=11
        )
        self.assertEqual((s1, s2, winner), ("11", "10", 10))

        # 12-10 is invalid when first to 11 wins
        with self.assertRaises(ValueError):
            validate_points_score(10, 10, 20, "12", "10", points_to_win=11)

        # 10-9 is invalid (neither reached 11)
        with self.assertRaises(ValueError):
            validate_points_score(10, 10, 20, "10", "9", points_to_win=11)

    def test_standings_wins_losses_grid_live_score_and_swap_lock(self):
        Match.query.delete()
        Participant.query.delete()
        Group.query.delete()
        Category.query.delete()
        Tournament.query.delete()
        User.query.delete()
        db.session.commit()

        admin = User(
            username="rr_host",
            email="rrhost@example.com",
            role="admin",
            full_name="RR Host",
            account_status="ACTIVE",
        )
        admin.set_password("SecurePass123!")
        db.session.add(admin)
        db.session.flush()

        tourn = Tournament(
            user_id=admin.id,
            name="RR Cup",
            url_slug="rr-cup",
            status="in_progress",
            has_categories=True,
        )
        db.session.add(tourn)
        db.session.flush()

        cat = Category(
            tournament_id=tourn.id,
            name="U8 Feeding Point",
            format="round_robin",
            scoring_format="points",
            points_to_win=11,
            status="in_progress",
            draw_published=True,
        )
        db.session.add(cat)
        db.session.flush()

        g1 = Group(category_id=cat.id, name="Group A")
        g2 = Group(category_id=cat.id, name="Group B")
        db.session.add_all([g1, g2])
        db.session.flush()

        p1 = Participant(tournament_id=tourn.id, category_id=cat.id, group_id=g1.id, name="Hetansh")
        p2 = Participant(tournament_id=tourn.id, category_id=cat.id, group_id=g1.id, name="Pradyut")
        p3 = Participant(tournament_id=tourn.id, category_id=cat.id, group_id=g2.id, name="Samaira")
        db.session.add_all([p1, p2, p3])
        db.session.flush()

        # Completed match with winner_id=None (simulates score-only completion)
        m1 = Match(
            tournament_id=tourn.id,
            category_id=cat.id,
            group_id=g1.id,
            match_type="round_robin",
            round=1,
            match_number=1,
            participant1_id=p1.id,
            participant2_id=p2.id,
            score1="11",
            score2="2",
            winner_id=None,
            status="completed",
        )
        m2 = Match(
            tournament_id=tourn.id,
            category_id=cat.id,
            group_id=g2.id,
            match_type="round_robin",
            round=1,
            match_number=2,
            participant1_id=p3.id,
            participant2_id=p2.id,
            status="pending",
        )
        db.session.add_all([m1, m2])
        db.session.commit()

        # Standings must credit W=1, L=0 to Hetansh and W=0, L=1 to Pradyut
        standings = GroupStageFormat.calculate_group_standings(g1.id)
        by_name = {s.name: s for s in standings}
        self.assertEqual(by_name["HETANSH"].group_wins, 1)
        self.assertEqual(by_name["HETANSH"].group_losses, 0)
        self.assertEqual(by_name["PRADYUT"].group_wins, 0)
        self.assertEqual(by_name["PRADYUT"].group_losses, 1)

        client = self.app.test_client()
        client.post(
            "/login",
            data={"username": "rr_host", "password": "SecurePass123!"},
            follow_redirects=True,
        )

        # Swap UI must be hidden once matches have started
        view_resp = client.get(f"/tournaments/{tourn.url_slug}/categories/{cat.id}")
        self.assertEqual(view_resp.status_code, 200)
        view_html = view_resp.get_data(as_text=True)
        self.assertNotIn("Swap or Move Player Between Groups", view_html)
        self.assertNotIn('value="live_score"', view_html)
        self.assertNotIn("Save All Grid Scores", view_html)
        self.assertIn("Save Grid Scores", view_html)
        self.assertIn("<th>Played</th>", view_html.replace(' style="text-align: center;"', ""))
        self.assertIn('form="group-matrix-form"', view_html)

        # Server-side swap must be blocked once matches have started
        swap_resp = client.post(
            f"/tournaments/{tourn.url_slug}/categories/{cat.id}/swap-rr-players",
            data={"mode": "swap", "player_a_id": p1.id, "player_b_id": p3.id},
            follow_redirects=True,
        )
        self.assertIn("Cannot swap or move players once matches have started", swap_resp.get_data(as_text=True))

        # Save Live Score button updates m2 to in_progress without completing it
        live_resp = client.post(
            f"/tournaments/{tourn.url_slug}/categories/{cat.id}/update_grid",
            data={
                "action_type": "live_score",
                f"match_{m2.id}_p1": "7",
                f"match_{m2.id}_p2": "5",
            },
            follow_redirects=True,
        )
        self.assertEqual(live_resp.status_code, 200)
        m2_refreshed = db.session.get(Match, m2.id)
        self.assertEqual(m2_refreshed.status, "in_progress")
        self.assertEqual(m2_refreshed.score1, "7")
        self.assertEqual(m2_refreshed.score2, "5")
        self.assertIsNone(m2_refreshed.winner_id)

    def test_sync_player_name_to_participants_updates_singles_and_doubles(self):
        from app.web.controllers.player import sync_player_name_to_participants

        Match.query.delete()
        Participant.query.delete()
        Group.query.delete()
        Category.query.delete()
        Tournament.query.delete()
        Player.query.delete()
        User.query.delete()
        db.session.commit()

        owner = User(
            username="sync_owner",
            email="syncowner@example.com",
            role="admin",
            full_name="Sync Owner",
            account_status="ACTIVE",
        )
        owner.set_password("SecurePass123!")
        db.session.add(owner)
        db.session.flush()

        tourn = Tournament(
            user_id=owner.id, name="Sync Cup", url_slug="sync-cup", status="in_progress"
        )
        db.session.add(tourn)
        db.session.flush()

        cat = Category(
            tournament_id=tourn.id, name="Singles", format="round_robin", status="in_progress"
        )
        db.session.add(cat)
        db.session.flush()

        p1 = Player(name="Yashvi Shah", primary_sport="Tennis")
        p2 = Player(name="Navya Shah", primary_sport="Tennis")
        db.session.add_all([p1, p2])
        db.session.flush()

        part_singles = Participant(
            tournament_id=tourn.id, category_id=cat.id, player_id=p1.id, name="HIVA SHAH"
        )
        part_doubles = Participant(
            tournament_id=tourn.id,
            category_id=cat.id,
            player_id=p1.id,
            player2_id=p2.id,
            partner_name="Navya Shah",
            name="HIVA SHAH / Navya Shah",
        )
        db.session.add_all([part_singles, part_doubles])
        db.session.commit()

        updated = sync_player_name_to_participants(p1.id, "Yashvi Shah")
        db.session.commit()

        self.assertEqual(updated, 2)
        self.assertEqual(db.session.get(Participant, part_singles.id).name, "Yashvi Shah")
        self.assertEqual(
            db.session.get(Participant, part_doubles.id).name, "Yashvi Shah / Navya Shah"
        )


if __name__ == "__main__":
    unittest.main()
