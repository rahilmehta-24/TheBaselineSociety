import os
import tempfile
import unittest
from datetime import date

from app import create_app
from app.domain.models import (
    Category,
    Match,
    Participant,
    Player,
    PlayerTournamentRecord,
    TeamMember,
    Tournament,
    User,
    db,
)
from app.services.leaderboard import (
    assign_leaderboard_points,
    recalculate_all_leaderboard_points,
)


class LeaderboardPointsTestCase(unittest.TestCase):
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
        TeamMember.query.delete()
        PlayerTournamentRecord.query.delete()
        Match.query.delete()
        Participant.query.delete()
        Category.query.delete()
        Tournament.query.delete()
        Player.query.delete()
        User.query.delete()
        db.session.commit()

        self.admin = User(username="admin_lb", email="admin_lb@example.com", role="admin")
        self.admin.set_password("TestPass123!")
        db.session.add(self.admin)
        db.session.commit()

        self.tournament = Tournament(
            name="Points Open",
            url_slug="points-open",
            start_date=date(2026, 9, 1),
            end_date=date(2026, 9, 3),
        )
        db.session.add(self.tournament)
        db.session.commit()

    def _make_players(self, prefix: str, count: int) -> list[Player]:
        players = []
        for i in range(1, count + 1):
            p = Player(name=f"{prefix} P{i}", gender="Male")
            db.session.add(p)
            players.append(p)
        db.session.flush()
        return players

    def test_01_draw_size_scaling_and_dummy_exclusion(self):
        # 4 real players + 2 Dummy/Bye placeholders => effective draw size = 4 (0.40x)
        cat_small = Category(
            tournament_id=self.tournament.id,
            name="Small KO",
            format="single_elimination",
            status="completed",
        )
        db.session.add(cat_small)
        db.session.flush()

        ps = self._make_players("SM", 4)
        parts = [
            Participant(
                tournament_id=self.tournament.id,
                category_id=cat_small.id,
                player_id=p.id,
                name=p.name,
                final_rank=idx + 1,
            )
            for idx, p in enumerate(ps)
        ]
        # Add dummy & bye placeholders that should NOT inflate draw size
        dummy_p = Player(name="Dummy Player", gender="Male", is_dummy=True)
        db.session.add(dummy_p)
        db.session.flush()
        parts.append(
            Participant(
                tournament_id=self.tournament.id,
                category_id=cat_small.id,
                player_id=dummy_p.id,
                name="Dummy Player",
                final_rank=5,
            )
        )
        parts.append(
            Participant(
                tournament_id=self.tournament.id,
                category_id=cat_small.id,
                name="Bye",
                final_rank=6,
            )
        )
        db.session.add_all(parts)
        db.session.flush()

        # Winner won SF + Final; Runner-up won SF; 3rd/4th won 0 matches
        db.session.add_all(
            [
                Match(
                    tournament_id=self.tournament.id,
                    category_id=cat_small.id,
                    round=1,
                    match_number=1,
                    match_type="knockout",
                    participant1_id=parts[0].id,
                    participant2_id=parts[2].id,
                    winner_id=parts[0].id,
                    status="completed",
                ),
                Match(
                    tournament_id=self.tournament.id,
                    category_id=cat_small.id,
                    round=1,
                    match_number=2,
                    match_type="knockout",
                    participant1_id=parts[1].id,
                    participant2_id=parts[3].id,
                    winner_id=parts[1].id,
                    status="completed",
                ),
                Match(
                    tournament_id=self.tournament.id,
                    category_id=cat_small.id,
                    round=2,
                    match_number=1,
                    match_type="knockout",
                    participant1_id=parts[0].id,
                    participant2_id=parts[1].id,
                    winner_id=parts[0].id,
                    status="completed",
                ),
            ]
        )
        db.session.commit()

        assign_leaderboard_points(cat_small)
        self.assertEqual(db.session.get(Player, ps[0].id).total_points, 260)  # 650 * 0.40
        self.assertEqual(db.session.get(Player, ps[1].id).total_points, 160)  # 400 * 0.40
        self.assertEqual(db.session.get(Player, ps[2].id).total_points, 16)  # 0 wins => R1 base 40 * 0.40
        self.assertEqual(db.session.get(Player, dummy_p.id).total_points, 0)

    def test_02_bye_plus_loss_and_third_place_playoff(self):
        # 12-player draw (0.65x) with 3rd place playoff
        cat = Category(
            tournament_id=self.tournament.id,
            name="Med KO",
            format="single_elimination",
            status="completed",
        )
        db.session.add(cat)
        db.session.flush()
        ps = self._make_players("MD", 12)
        parts = [
            Participant(
                tournament_id=self.tournament.id,
                category_id=cat.id,
                player_id=p.id,
                name=p.name,
                final_rank=idx + 1,
            )
            for idx, p in enumerate(ps)
        ]
        db.session.add_all(parts)
        db.session.flush()

        # p[2] won 1 real match and won 3rd place playoff; p[3] won 1 real match and lost 3rd place
        # p[8] had a R1 Bye and lost R2 (0 real wins) => gets R1 base (26), NOT R16 (65)
        db.session.add_all(
            [
                Match(
                    tournament_id=self.tournament.id,
                    category_id=cat.id,
                    round=1,
                    match_number=1,
                    match_type="knockout",
                    participant1_id=parts[2].id,
                    participant2_id=parts[4].id,
                    winner_id=parts[2].id,
                    status="completed",
                ),
                Match(
                    tournament_id=self.tournament.id,
                    category_id=cat.id,
                    round=1,
                    match_number=2,
                    match_type="knockout",
                    participant1_id=parts[3].id,
                    participant2_id=parts[5].id,
                    winner_id=parts[3].id,
                    status="completed",
                ),
                Match(
                    tournament_id=self.tournament.id,
                    category_id=cat.id,
                    round=1,
                    match_number=3,
                    match_type="knockout",
                    participant1_id=parts[8].id,
                    winner_id=parts[8].id,
                    is_bye=True,
                    status="completed",
                ),
                Match(
                    tournament_id=self.tournament.id,
                    category_id=cat.id,
                    round=3,
                    match_number=1,
                    match_type="third_place",
                    bracket_type="third_place",
                    participant1_id=parts[2].id,
                    participant2_id=parts[3].id,
                    winner_id=parts[2].id,
                    status="completed",
                ),
            ]
        )
        db.session.commit()

        assign_leaderboard_points(cat)
        self.assertEqual(db.session.get(Player, ps[2].id).total_points, 179)  # 275 * 0.65
        self.assertEqual(db.session.get(Player, ps[3].id).total_points, 163)  # 250 * 0.65
        self.assertEqual(db.session.get(Player, ps[8].id).total_points, 26)  # 40 * 0.65

    def test_03_group_stage_exit_vs_knockout_and_win_bonus(self):
        # 8-player Group Stage + KO (0.40x):
        # p0 wins KO (260 + 2*6 = 272), p4 exits in Group Stage with 2 non-bye wins (16 + 2*6 = 28)
        cat = Category(
            tournament_id=self.tournament.id,
            name="Group KO",
            format="group_stage",
            status="completed",
        )
        db.session.add(cat)
        db.session.flush()
        ps = self._make_players("GS", 8)
        parts = [
            Participant(
                tournament_id=self.tournament.id,
                category_id=cat.id,
                player_id=p.id,
                name=p.name,
                final_rank=(idx + 1 if idx < 4 else None),
            )
            for idx, p in enumerate(ps)
        ]
        db.session.add_all(parts)
        db.session.flush()

        db.session.add_all(
            [
                # Group wins for p0 (2) and p4 (2)
                Match(
                    tournament_id=self.tournament.id,
                    category_id=cat.id,
                    round=1,
                    match_number=1,
                    match_type="group_stage",
                    participant1_id=parts[0].id,
                    participant2_id=parts[4].id,
                    winner_id=parts[0].id,
                    status="completed",
                ),
                Match(
                    tournament_id=self.tournament.id,
                    category_id=cat.id,
                    round=2,
                    match_number=1,
                    match_type="group_stage",
                    participant1_id=parts[0].id,
                    participant2_id=parts[5].id,
                    winner_id=parts[0].id,
                    status="completed",
                ),
                Match(
                    tournament_id=self.tournament.id,
                    category_id=cat.id,
                    round=2,
                    match_number=2,
                    match_type="group_stage",
                    participant1_id=parts[4].id,
                    participant2_id=parts[6].id,
                    winner_id=parts[4].id,
                    status="completed",
                ),
                Match(
                    tournament_id=self.tournament.id,
                    category_id=cat.id,
                    round=3,
                    match_number=1,
                    match_type="group_stage",
                    participant1_id=parts[4].id,
                    participant2_id=parts[7].id,
                    winner_id=parts[4].id,
                    status="completed",
                ),
                # KO Final (only parts[0..3] reached KO)
                Match(
                    tournament_id=self.tournament.id,
                    category_id=cat.id,
                    round=2,
                    match_number=1,
                    match_type="knockout",
                    participant1_id=parts[0].id,
                    participant2_id=parts[1].id,
                    winner_id=parts[0].id,
                    status="completed",
                ),
            ]
        )
        db.session.commit()

        assign_leaderboard_points(cat)
        self.assertEqual(db.session.get(Player, ps[0].id).total_points, 272)  # 260 + 12
        self.assertEqual(db.session.get(Player, ps[4].id).total_points, 28)  # 16 + 12 (NOT 64 or 160!)

    def test_04_team_doubles_attribution_and_idempotent_recalculation(self):
        cat = Category(
            tournament_id=self.tournament.id,
            name="Team Cup",
            format="team_doubles_championship",
            status="completed",
        )
        db.session.add(cat)
        db.session.flush()
        ps = self._make_players("TM", 6)  # 2 teams of 3 players
        t1 = Participant(
            tournament_id=self.tournament.id,
            category_id=cat.id,
            name="Team Alpha",
            final_rank=1,
        )
        t2 = Participant(
            tournament_id=self.tournament.id,
            category_id=cat.id,
            name="Team Beta",
            final_rank=2,
        )
        db.session.add_all([t1, t2])
        db.session.flush()

        for p in ps[:3]:
            db.session.add(TeamMember(participant_id=t1.id, player_id=p.id))
        for p in ps[3:]:
            db.session.add(TeamMember(participant_id=t2.id, player_id=p.id))

        tie = Match(
            tournament_id=self.tournament.id,
            category_id=cat.id,
            round=1,
            match_number=1,
            match_type="knockout",
            participant1_id=t1.id,
            participant2_id=t2.id,
            winner_id=t1.id,
            status="completed",
        )
        db.session.add(tie)
        db.session.flush()
        # Only ps[0], ps[1] played for Team Alpha; ps[2] stayed on bench
        db.session.add(
            Match(
                tournament_id=self.tournament.id,
                category_id=cat.id,
                parent_match_id=tie.id,
                round=1,
                match_number=1,
                match_type="knockout",
                p1_player1_id=ps[0].id,
                p1_player2_id=ps[1].id,
                p2_player1_id=ps[3].id,
                p2_player2_id=ps[4].id,
                status="completed",
            )
        )
        # Add a manual record to verify it is preserved on recalculation
        db.session.add(
            PlayerTournamentRecord(
                player_id=ps[0].id,
                tournament_name="Manual Bonus",
                level="State",
                round_reached="Winner",
                points_earned=100,
                is_manual=True,
            )
        )
        ps[0].total_points = 9999  # Stale inflated total
        db.session.commit()

        stats = recalculate_all_leaderboard_points()
        self.assertEqual(stats["categories_recalculated"], 1)

        # Draw size = 2 (0.40x) -> Winner = 260, Runner-Up = 160
        # ps[0]: 260 (auto) + 100 (manual) = 360
        # ps[1]: 260 (active)
        # ps[2]: 130 (unused bench = 50%)
        self.assertEqual(db.session.get(Player, ps[0].id).total_points, 360)
        self.assertEqual(db.session.get(Player, ps[1].id).total_points, 260)
        self.assertEqual(db.session.get(Player, ps[2].id).total_points, 130)
        self.assertEqual(db.session.get(Player, ps[3].id).total_points, 160)
        self.assertEqual(db.session.get(Player, ps[5].id).total_points, 80)

        # Calling again is idempotent
        assign_leaderboard_points(cat)
        self.assertEqual(db.session.get(Player, ps[0].id).total_points, 360)
