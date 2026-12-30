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
        from flask import g
        g.pop("current_user", None)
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
            account_status="ACTIVE", is_email_verified=True)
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
        self.assertEqual(db.session.get(Participant, part_singles.id).name, "YASHVI SHAH")
        self.assertEqual(
            db.session.get(Participant, part_doubles.id).name, "YASHVI SHAH / NAVYA SHAH"
        )

    def test_single_group_round_robin_podium_and_leaderboard(self):
        from app.domain.models import Player, PlayerTournamentRecord
        from app.services.format_engine.round_robin.logic import RoundRobinFormat
        from app.services.leaderboard import assign_leaderboard_points
        from app.web.controllers.category.helpers import start_single_category

        user = User(username="rr1g_host", email="rr1g@example.com", role="admin", is_email_verified=True)
        user.set_password("SecurePass123!")
        db.session.add(user)
        db.session.flush()

        tourn = Tournament(name="Single Group RR Cup", url_slug="single-group-rr-cup", user_id=user.id)
        db.session.add(tourn)
        db.session.flush()

        cat = Category(
            tournament_id=tourn.id,
            name="Singles RR 1 Group",
            format="round_robin",
            scoring_format="points",
            points_to_win=11,
            num_groups=1,
            qualifiers_per_group=0,
            status="setup",
        )
        db.session.add(cat)
        db.session.flush()

        players = [Player(name=f"RR1G Player {i}", gender="Male") for i in range(1, 5)]
        db.session.add_all(players)
        db.session.flush()

        parts = [
            Participant(
                tournament_id=tourn.id,
                category_id=cat.id,
                player_id=pl.id,
                name=pl.name,
            )
            for pl in players
        ]
        db.session.add_all(parts)
        db.session.commit()

        client = self.app.test_client()
        client.post(
            "/login",
            data={"username": "rr1g_host", "password": "SecurePass123!"},
            follow_redirects=True,
        )

        # Manage page shows Number of Players *, min="1" on num_groups, and hides knockout options for num_groups=1
        manage_resp = client.get(f"/tournaments/{tourn.url_slug}/categories/{cat.id}/manage")
        self.assertEqual(manage_resp.status_code, 200)
        manage_html = manage_resp.get_data(as_text=True)
        self.assertIn("Number of Players *", manage_html)
        self.assertIn('id="num_groups" name="num_groups" class="form-input" min="1"', manage_html)
        self.assertIn('id="manage-has-knockout-wrap" class="form-group" style="margin: 0; display: none;', manage_html)
        self.assertIn('id="manage-ko-scoring-wrap" style="display: none;', manage_html)

        # Saving num_groups=1 forces qualifiers_per_group=0 and allow_lucky_losers=False even if submitted
        client.post(
            f"/tournaments/{tourn.url_slug}/categories/{cat.id}/manage",
            data={
                "action": "update_settings",
                "name": cat.name,
                "gender": "Boys",
                "age_category": "U14",
                "format": "round_robin",
                "sub_format": "singles",
                "scoring_format": "points",
                "points_to_win": "11",
                "num_groups": "1",
                "teams_per_group": "4",
                "has_knockout_stage": "on",
                "allow_lucky_losers": "on",
            },
            follow_redirects=False,
        )
        db.session.refresh(cat)
        self.assertEqual(cat.num_groups, 1)
        self.assertEqual(cat.qualifiers_per_group, 0)
        self.assertFalse(cat.allow_lucky_losers)

        # Launch single-group Round Robin (6 matches in single pool)
        start_single_category(cat, tourn)
        rr_matches = Match.query.filter_by(category_id=cat.id).order_by(Match.id).all()
        self.assertEqual(len(rr_matches), 6)

        # Complete all matches so parts[0]=3W, parts[1]=2W, parts[2]=1W, parts[3]=0W
        rank_order = {parts[0].id: 0, parts[1].id: 1, parts[2].id: 2, parts[3].id: 3}
        for m in rr_matches:
            if rank_order[m.participant1_id] < rank_order[m.participant2_id]:
                m.winner_id = m.participant1_id
                m.score1, m.score2 = "11", "4"
            else:
                m.winner_id = m.participant2_id
                m.score1, m.score2 = "4", "11"
            m.status = "completed"
        cat.status = "completed"
        db.session.commit()

        RoundRobinFormat.calculate_final_rankings(cat)
        for idx, p in enumerate(parts):
            db.session.refresh(p)
            self.assertEqual(p.final_rank, idx + 1)

        assign_leaderboard_points(cat)
        recs = {
            r.player_id: r
            for r in PlayerTournamentRecord.query.filter(
                PlayerTournamentRecord.tournament_name.contains(cat.name)
            ).all()
        }
        self.assertEqual(recs[players[0].id].round_reached, "Winner")
        self.assertEqual(recs[players[1].id].round_reached, "Runner-Up")
        self.assertEqual(recs[players[2].id].round_reached, "Semi-Final")
        self.assertEqual(recs[players[3].id].round_reached, "Group Stage")

    def test_round_robin_first_to_11_allows_11_10_even_with_legacy_margin_2(self):
        Match.query.delete()
        Participant.query.delete()
        Group.query.delete()
        Category.query.delete()
        Tournament.query.delete()
        User.query.delete()
        db.session.commit()

        admin = User(username="rr11_admin", email="rr11_admin@example.com", role="admin", is_email_verified=True)
        admin.set_password("Secret123!")
        db.session.add(admin)
        db.session.flush()

        tourn = Tournament(
            user_id=admin.id,
            name="RR 11 Open",
            url_slug="rr-11-open",
            status="in_progress",
            has_categories=True,
        )
        db.session.add(tourn)
        db.session.flush()

        cat = Category(
            tournament_id=tourn.id,
            name="Girls Singles",
            format="round_robin",
            scoring_format="points",
            points_to_win=11,
            win_by_margin=2,
            status="in_progress",
        )
        db.session.add(cat)
        db.session.flush()

        p1 = Participant(tournament_id=tourn.id, category_id=cat.id, name="Mysha Merchant")
        p2 = Participant(tournament_id=tourn.id, category_id=cat.id, name="Mishka Gandhi")
        db.session.add_all([p1, p2])
        db.session.flush()

        m = Match(
            tournament_id=tourn.id,
            category_id=cat.id,
            round=1,
            match_number=8,
            participant1_id=p1.id,
            participant2_id=p2.id,
            scoring_format="points",
            points_to_win=11,
            win_by_margin=2,
            status="pending",
        )
        db.session.add(m)
        db.session.commit()

        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess["user_id"] = admin.id

        resp = client.post(
            f"/t/{tourn.url_slug}/categories/{cat.id}/match/{m.id}/report",
            data={"lock_version": 1, 
                "action": "complete_match",
                "scoring_format": "points",
                "points_to_win": "11",
                "points_p1": "10",
                "points_p2": "11",
                "winner_id": str(p2.id),
            },
            headers={"X-Requested-With": "XMLHttpRequest"},
        )
        self.assertEqual(resp.status_code, 302)

        db.session.refresh(m)
        self.assertEqual(m.status, "completed")
        self.assertEqual(m.winner_id, p2.id)
        self.assertEqual((m.score1, m.score2), ("10", "11"))

    def test_grid_walkover_entry_marks_opponent_winner_and_preserves_on_resave(self):
        Match.query.delete()
        Participant.query.delete()
        Group.query.delete()
        Category.query.delete()
        Tournament.query.delete()
        User.query.delete()
        db.session.commit()

        admin = User(username="grid_wo_admin", email="grid_wo_admin@example.com", role="admin", is_email_verified=True)
        admin.set_password("Secret123!")
        db.session.add(admin)
        db.session.flush()

        tourn = Tournament(
            user_id=admin.id,
            name="Grid WO Open",
            url_slug="grid-wo-open",
            status="in_progress",
            has_categories=True,
        )
        db.session.add(tourn)
        db.session.flush()

        cat = Category(
            tournament_id=tourn.id,
            name="Girls U12",
            format="round_robin",
            scoring_format="points",
            points_to_win=15,
            status="in_progress",
        )
        db.session.add(cat)
        db.session.flush()

        p1 = Participant(tournament_id=tourn.id, category_id=cat.id, name="Mahi Harsh Shah")
        p2 = Participant(tournament_id=tourn.id, category_id=cat.id, name="Shikha Rao")
        db.session.add_all([p1, p2])
        db.session.flush()

        m = Match(
            tournament_id=tourn.id,
            category_id=cat.id,
            round=1,
            match_number=3,
            participant1_id=p1.id,
            participant2_id=p2.id,
            scoring_format="points",
            points_to_win=15,
            status="pending",
        )
        db.session.add(m)
        db.session.commit()

        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess["user_id"] = admin.id

        # 1. Typing W/O in Mahi's (p1) cell marks Shikha (p2) as winner
        resp = client.post(
            f"/tournaments/{tourn.url_slug}/categories/{cat.id}/update_grid",
            data={
                "action_type": "complete_match",
                f"match_{m.id}_p1": "W/O",
                f"match_{m.id}_p2": "",
            },
        )
        self.assertEqual(resp.status_code, 302)
        db.session.refresh(m)
        self.assertEqual(m.status, "completed")
        self.assertEqual(m.winner_id, p2.id)
        self.assertEqual((m.score1 or "", m.score2 or ""), ("", "W/O"))

        # 2. Re-saving grid with unchanged ("", "W/O") preserves winner & status
        resp2 = client.post(
            f"/tournaments/{tourn.url_slug}/categories/{cat.id}/update_grid",
            data={
                "action_type": "complete_match",
                f"match_{m.id}_p1": "",
                f"match_{m.id}_p2": "W/O",
            },
        )
        self.assertEqual(resp2.status_code, 302)
        db.session.refresh(m)
        self.assertEqual(m.status, "completed")
        self.assertEqual(m.winner_id, p2.id)
        self.assertEqual((m.score1 or "", m.score2 or ""), ("", "W/O"))

        # 3. Clearing both cells reverts match to pending
        resp3 = client.post(
            f"/tournaments/{tourn.url_slug}/categories/{cat.id}/update_grid",
            data={
                "action_type": "complete_match",
                f"match_{m.id}_p1": "",
                f"match_{m.id}_p2": "",
            },
        )
        self.assertEqual(resp3.status_code, 302)
        db.session.refresh(m)
        self.assertEqual(m.status, "pending")
        self.assertIsNone(m.winner_id)

    def test_round_robin_ranks_by_total_points_then_head_to_head(self):
        from app.services.format_engine.group_stage.logic import GroupStageFormat
        from app.services.format_engine.round_robin.logic import RoundRobinFormat

        Match.query.delete()
        Participant.query.delete()
        Group.query.delete()
        Category.query.delete()
        Tournament.query.delete()
        User.query.delete()
        db.session.commit()

        tourn = Tournament(name="Pts First Cup", url_slug="pts-first-cup", status="in_progress")
        db.session.add(tourn)
        db.session.flush()

        cat = Category(
            tournament_id=tourn.id,
            name="Singles RR",
            format="round_robin",
            scoring_format="points",
            points_to_win=15,
            num_groups=2,
            status="in_progress",
        )
        db.session.add(cat)
        db.session.flush()

        g1 = Group(category_id=cat.id, name="Group A")
        g2 = Group(category_id=cat.id, name="Group B")
        db.session.add_all([g1, g2])
        db.session.flush()

        # Group A:
        # A1 & A2 both finish with 25 total points, A1 beat A2 H2H (15-10) -> A1 above A2
        # A3 has 2 wins (11-0, 11-0 = 22 pts) -> ranks below A1 & A2 (25 pts each)
        a1 = Participant(tournament_id=tourn.id, category_id=cat.id, group_id=g1.id, name="A1")
        a2 = Participant(tournament_id=tourn.id, category_id=cat.id, group_id=g1.id, name="A2")
        a3 = Participant(tournament_id=tourn.id, category_id=cat.id, group_id=g1.id, name="A3")
        b1 = Participant(tournament_id=tourn.id, category_id=cat.id, group_id=g2.id, name="B1")
        b2 = Participant(tournament_id=tourn.id, category_id=cat.id, group_id=g2.id, name="B2")
        db.session.add_all([a1, a2, a3, b1, b2])
        db.session.flush()

        matches = [
            # A1 beat A2: 15-10 (A1=15, A2=10)
            Match(
                tournament_id=tourn.id, category_id=cat.id, group_id=g1.id,
                match_type="round_robin", round=1, match_number=1,
                participant1_id=a1.id, participant2_id=a2.id,
                winner_id=a1.id, score1="15", score2="10", status="completed",
                scoring_format="points",
            ),
            # A3 beat A1: 15-10 (A3=15, A1=10 -> A1 total = 25)
            Match(
                tournament_id=tourn.id, category_id=cat.id, group_id=g1.id,
                match_type="round_robin", round=2, match_number=2,
                participant1_id=a3.id, participant2_id=a1.id,
                winner_id=a3.id, score1="15", score2="10", status="completed",
                scoring_format="points",
            ),
            # A2 beat A3: 15-7 (A2=15 -> A2 total = 25, A3=7 -> A3 total = 22)
            Match(
                tournament_id=tourn.id, category_id=cat.id, group_id=g1.id,
                match_type="round_robin", round=3, match_number=3,
                participant1_id=a2.id, participant2_id=a3.id,
                winner_id=a2.id, score1="15", score2="7", status="completed",
                scoring_format="points",
            ),
            # Group B: B2 beats B1 15-14 (B2=15, B1=14)
            Match(
                tournament_id=tourn.id, category_id=cat.id, group_id=g2.id,
                match_type="round_robin", round=1, match_number=4,
                participant1_id=b1.id, participant2_id=b2.id,
                winner_id=b2.id, score1="14", score2="15", status="completed",
                scoring_format="points",
            ),
        ]
        db.session.add_all(matches)
        db.session.commit()

        # Group A live standings: A1 (25 pts, H2H win) > A2 (25 pts) > A3 (22 pts)
        g1_standings = GroupStageFormat.calculate_group_standings(g1.id)
        self.assertEqual([s.id for s in g1_standings], [a1.id, a2.id, a3.id])

        # Combined final rankings across all groups: A1 (25, H2H) > A2 (25) > A3 (22) > B2 (15) > B1 (14)
        RoundRobinFormat.calculate_final_rankings(cat)
        for p in (a1, a2, a3, b1, b2):
            db.session.refresh(p)
        self.assertEqual(a1.final_rank, 1)
        self.assertEqual(a2.final_rank, 2)
        self.assertEqual(a3.final_rank, 3)
        self.assertEqual(b2.final_rank, 4)
        self.assertEqual(b1.final_rank, 5)

    def test_participant_withdrawal_excludes_scores_shows_matrix_x_and_blocks_scoring(self):
        from app.services.format_engine.group_stage.logic import GroupStageFormat
        from app.services.format_engine.round_robin.logic import RoundRobinFormat

        Match.query.delete()
        Participant.query.delete()
        Group.query.delete()
        Category.query.delete()
        Tournament.query.delete()
        User.query.delete()
        db.session.commit()

        admin = User(username="wd_admin", email="wd_admin@example.com", role="admin", is_email_verified=True)
        admin.set_password("Secret123!")
        db.session.add(admin)
        db.session.flush()

        tourn = Tournament(
            user_id=admin.id,
            name="WD Cup",
            url_slug="wd-cup",
            status="in_progress",
            has_categories=True,
        )
        db.session.add(tourn)
        db.session.flush()

        cat = Category(
            tournament_id=tourn.id,
            name="Boys U14",
            format="round_robin",
            scoring_format="points",
            points_to_win=15,
            num_groups=1,
            status="in_progress",
            draw_published=True,
        )
        db.session.add(cat)
        db.session.flush()

        g = Group(category_id=cat.id, name="Group A")
        db.session.add(g)
        db.session.flush()

        p1 = Participant(tournament_id=tourn.id, category_id=cat.id, group_id=g.id, name="Pratham")
        p2 = Participant(tournament_id=tourn.id, category_id=cat.id, group_id=g.id, name="Satvik")
        p3 = Participant(tournament_id=tourn.id, category_id=cat.id, group_id=g.id, name="Param")
        db.session.add_all([p1, p2, p3])
        db.session.flush()

        # p1 beat p2 15-6; p1 also has a previously scored W/O vs p3; p2 vs p3 is pending
        m12 = Match(
            tournament_id=tourn.id, category_id=cat.id, group_id=g.id,
            match_type="round_robin", round=1, match_number=1,
            participant1_id=p1.id, participant2_id=p2.id,
            winner_id=p1.id, score1="15", score2="6", status="completed",
            scoring_format="points",
        )
        m13 = Match(
            tournament_id=tourn.id, category_id=cat.id, group_id=g.id,
            match_type="round_robin", round=2, match_number=2,
            participant1_id=p1.id, participant2_id=p3.id,
            winner_id=p1.id, score1="W/O", score2="", status="completed",
            scoring_format="points",
        )
        m23 = Match(
            tournament_id=tourn.id, category_id=cat.id, group_id=g.id,
            match_type="round_robin", round=3, match_number=3,
            participant1_id=p2.id, participant2_id=p3.id,
            status="pending", scoring_format="points",
        )
        db.session.add_all([m12, m13, m23])
        db.session.commit()

        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess["user_id"] = admin.id

        # 1. Mark Param (p3) as walkover
        resp = client.post(
            f"/tournaments/{tourn.url_slug}/categories/{cat.id}/participants/{p3.id}/withdrawal",
            data={"withdrawal_status": "walkover"},
        )
        self.assertEqual(resp.status_code, 302)
        db.session.refresh(p3)
        self.assertEqual(p3.withdrawal_status, "walkover")

        # 2. Standings exclude p3's matches: p1 has 1 win / 15 pts (NOT 30!), p2 has 6 pts, p3 is last with 0
        standings = GroupStageFormat.calculate_group_standings(g.id)
        self.assertEqual([s.id for s in standings], [p1.id, p2.id, p3.id])
        self.assertEqual((p1.group_wins, p1.group_points), (1, 15))
        self.assertEqual((p2.group_wins, p2.group_points), (0, 6))
        self.assertEqual((p3.group_wins, p3.group_points), (0, 0))

        RoundRobinFormat.calculate_final_rankings(cat)
        for p in (p1, p2, p3):
            db.session.refresh(p)
        self.assertEqual((p1.final_rank, p2.final_rank, p3.final_rank), (1, 2, 3))

        # 3. View renders X in matrix for p3's cells and no matrix input for m23/m13
        view_resp = client.get(f"/tournaments/{tourn.url_slug}/categories/{cat.id}")
        self.assertEqual(view_resp.status_code, 200)
        html = view_resp.get_data(as_text=True)
        self.assertIn('id="participantWithdrawalModal"', html)
        self.assertIn("function openParticipantWithdrawalModal(", html)
        self.assertIn("openParticipantWithdrawalModal", html)
        self.assertNotIn(f"matrix-input-{m23.id}-", html)
        self.assertIn(f"matrix-input-{m12.id}-1", html)

        # 4. Scoring m23 via grid or modal is blocked while p3 is withdrawn
        client.post(
            f"/tournaments/{tourn.url_slug}/categories/{cat.id}/update_grid",
            data={"action_type": "complete_match", f"match_{m23.id}_p1": "15", f"match_{m23.id}_p2": "10"},
        )
        db.session.refresh(m23)
        self.assertEqual(m23.status, "pending")

        # 5. Restoring p3 to active re-enables scoring
        client.post(
            f"/tournaments/{tourn.url_slug}/categories/{cat.id}/participants/{p3.id}/withdrawal",
            data={"withdrawal_status": "active"},
        )
        db.session.refresh(p3)
        self.assertIsNone(p3.withdrawal_status)

    def test_single_group_round_robin_3rd_place_tie_uses_head_to_head(self):
        """In a single-group RR, a 2-way tie on points for 3rd resolves via H2H -> sole Semi-Finalist."""
        from app.domain.models import Player, PlayerTournamentRecord
        from app.services.format_engine.round_robin.logic import RoundRobinFormat
        from app.services.leaderboard import assign_leaderboard_points
        from app.web.controllers.export import get_category_winners

        tourn = Tournament(name="RR 3rd Tie Cup", url_slug="rr-3rd-tie-cup", status="in_progress")
        db.session.add(tourn)
        db.session.flush()

        cat = Category(
            tournament_id=tourn.id,
            name="Singles RR Tiebreak",
            format="round_robin",
            scoring_format="points",
            points_to_win=15,
            num_groups=1,
            qualifiers_per_group=0,
            status="completed",
        )
        db.session.add(cat)
        db.session.flush()

        players = [Player(name=f"TieP{i}", gender="Male") for i in range(1, 5)]
        db.session.add_all(players)
        db.session.flush()

        parts = [
            Participant(
                tournament_id=tourn.id,
                category_id=cat.id,
                player_id=pl.id,
                name=pl.name,
            )
            for pl in players
        ]
        db.session.add_all(parts)
        db.session.flush()

        # P1: 15+15+15 = 45 pts (1st)
        # P2: 10+15+15 = 40 pts (2nd)
        # P3: 5+5+10 = 20 pts, lost to P4 H2H -> 4th
        # P4: 3+2+15 = 20 pts, beat P3 H2H -> 3rd (sole Semi-Finalist)
        results = [
            (parts[0], parts[1], parts[0], "15", "10"),
            (parts[0], parts[2], parts[0], "15", "5"),
            (parts[0], parts[3], parts[0], "15", "3"),
            (parts[1], parts[2], parts[1], "15", "5"),
            (parts[1], parts[3], parts[1], "15", "2"),
            (parts[2], parts[3], parts[3], "10", "15"),
        ]
        for idx, (p_a, p_b, win_p, s1, s2) in enumerate(results, start=1):
            db.session.add(
                Match(
                    tournament_id=tourn.id,
                    category_id=cat.id,
                    round=1,
                    match_number=idx,
                    match_type="round_robin",
                    participant1_id=p_a.id,
                    participant2_id=p_b.id,
                    winner_id=win_p.id,
                    score1=s1,
                    score2=s2,
                    scoring_format="points",
                    status="completed",
                )
            )
        db.session.commit()

        RoundRobinFormat.calculate_final_rankings(cat)
        for p in parts:
            db.session.refresh(p)

        self.assertEqual(parts[0].final_rank, 1)
        self.assertEqual(parts[1].final_rank, 2)
        self.assertEqual(parts[3].final_rank, 3)  # H2H winner takes 3rd
        self.assertEqual(parts[2].final_rank, 4)  # H2H loser takes 4th

        winners = get_category_winners(cat)
        self.assertEqual([w["place"] for w in winners], ["1st", "2nd", "3rd"])
        self.assertIn("TIEP4", winners[2]["name"])

        assign_leaderboard_points(cat)
        recs = {
            r.player_id: r
            for r in PlayerTournamentRecord.query.filter(
                PlayerTournamentRecord.tournament_name.contains(cat.name)
            ).all()
        }
        self.assertEqual(recs[players[3].id].round_reached, "Semi-Final")
        self.assertEqual(recs[players[2].id].round_reached, "Group Stage")

    def test_multi_group_round_robin_with_knockout_podium_and_qualifiers(self):
        """Multi-group RR+KO qualifies by highest points and keeps KO Winner, Runner-Up, and 2 SFs."""
        from app.domain.models import Player
        from app.services.format_engine.group_stage.logic import GroupStageFormat
        from app.services.format_engine.round_robin.logic import RoundRobinFormat
        from app.web.controllers.export import get_category_winners

        tourn = Tournament(name="Multi RR KO Cup", url_slug="multi-rr-ko-cup", status="in_progress")
        db.session.add(tourn)
        db.session.flush()

        cat = Category(
            tournament_id=tourn.id,
            name="Multi RR KO",
            format="round_robin",
            scoring_format="points",
            points_to_win=15,
            num_groups=2,
            qualifiers_per_group=2,
            status="in_progress",
        )
        db.session.add(cat)
        db.session.flush()

        g1 = Group(category_id=cat.id, name="Group A")
        g2 = Group(category_id=cat.id, name="Group B")
        db.session.add_all([g1, g2])
        db.session.flush()

        parts = []
        for idx, grp in enumerate([g1, g1, g1, g2, g2, g2], start=1):
            pl = Player(name=f"MRR P{idx}", gender="Male")
            db.session.add(pl)
            db.session.flush()
            p = Participant(
                tournament_id=tourn.id,
                category_id=cat.id,
                group_id=grp.id,
                player_id=pl.id,
                name=pl.name,
            )
            db.session.add(p)
            parts.append(p)
        db.session.flush()

        # Group A: P1(15+15=30), P2(10+15=25), P3(10+5=15)
        # Group B: P4(15+15=30), P5(10+15=25), P6(10+5=15)
        rr_results = [
            (g1, parts[0], parts[1], parts[0], "15", "10"),
            (g1, parts[0], parts[2], parts[0], "15", "10"),
            (g1, parts[1], parts[2], parts[1], "15", "5"),
            (g2, parts[3], parts[4], parts[3], "15", "10"),
            (g2, parts[3], parts[5], parts[3], "15", "10"),
            (g2, parts[4], parts[5], parts[4], "15", "5"),
        ]
        for idx, (grp, pa, pb, win_p, s1, s2) in enumerate(rr_results, start=1):
            db.session.add(
                Match(
                    tournament_id=tourn.id,
                    category_id=cat.id,
                    group_id=grp.id,
                    round=1,
                    match_number=idx,
                    match_type="round_robin",
                    participant1_id=pa.id,
                    participant2_id=pb.id,
                    winner_id=win_p.id,
                    score1=s1,
                    score2=s2,
                    scoring_format="points",
                    status="completed",
                )
            )
        db.session.commit()

        ko_dicts = GroupStageFormat.generate_knockout_from_groups(cat)
        for kd in ko_dicts:
            db.session.add(Match(**kd, tournament_id=tourn.id))
        db.session.commit()

        # Complete Semifinals so #2 seeds (parts[1], parts[4]) upset #1 seeds (parts[0], parts[3])
        sf_matches = Match.query.filter_by(
            category_id=cat.id, match_type="knockout", round=1
        ).order_by(Match.match_number).all()
        self.assertEqual(len(sf_matches), 2)
        for sf in sf_matches:
            # Upsets: lower-ranked group runner-up (B2=parts[4], A2=parts[1]) wins
            upset_winner = (
                sf.participant2_id
                if sf.participant1_id in (parts[0].id, parts[3].id)
                else sf.participant1_id
            )
            sf.score1, sf.score2 = ("10", "15") if upset_winner == sf.participant2_id else ("15", "10")
            sf.winner_id = upset_winner
            sf.status = "completed"
            RoundRobinFormat.advance_match(sf, cat, upset_winner)

        final_m = Match.query.filter_by(
            category_id=cat.id, match_type="knockout", round=2
        ).first()
        final_m.score1, final_m.score2 = "15", "12"
        final_m.winner_id = final_m.participant1_id
        final_m.status = "completed"
        cat.status = "completed"
        db.session.commit()
        RoundRobinFormat.advance_match(final_m, cat, final_m.winner_id)

        # Calling calculate_final_rankings (e.g. Finish Category) must NOT overwrite KO podium with group points
        RoundRobinFormat.calculate_final_rankings(cat)
        for p in parts:
            db.session.refresh(p)

        self.assertEqual(db.session.get(Participant, final_m.winner_id).final_rank, 1)
        runner_up_id = (
            final_m.participant2_id
            if final_m.winner_id == final_m.participant1_id
            else final_m.participant1_id
        )
        self.assertEqual(db.session.get(Participant, runner_up_id).final_rank, 2)
        # Both SF losers (parts[0], parts[3]) have final_rank == 3 (2 Semi-Finalists)
        self.assertEqual(parts[0].final_rank, 3)
        self.assertEqual(parts[3].final_rank, 3)

        winners = get_category_winners(cat)
        self.assertEqual([w["place"] for w in winners], ["1st", "2nd", "3rd", "3rd"])


if __name__ == "__main__":
    unittest.main()
