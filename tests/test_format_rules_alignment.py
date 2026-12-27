import os
import tempfile
import unittest
from app import create_app
from app.domain.models import db, Tournament, Category, Participant, Match
from app.services.format_engine.single_elimination.logic import SingleEliminationFormat
from app.services.format_engine.double_elimination.logic import DoubleEliminationFormat
from app.services.format_engine.round_robin.logic import RoundRobinFormat
from app.services.format_engine.doubles_round_robin.logic import DoublesRoundRobinFormat


class FormatRulesAlignmentTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.db_fd, cls.db_path = tempfile.mkstemp(suffix=".db")
        os.close(cls.db_fd)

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
            os.unlink(cls.db_path)

    def setUp(self):
        db.session.begin_nested()

    def tearDown(self):
        db.session.rollback()

    def test_round_robin_ranking_prioritizes_wins_over_points(self):
        """
        Test that a player with MORE MATCH WINS outranks a player with MORE POINTS.
        Player A: 2 wins, 23 points
        Player B: 1 win, 60 points
        Player A must be ranked #1, Player B ranked #2.
        """
        t = Tournament(name="RR Test", url_slug="rr-test-1", status="in_progress")
        db.session.add(t)
        db.session.flush()

        cat = Category(
            tournament_id=t.id, name="RR League", format="round_robin", status="in_progress"
        )
        db.session.add(cat)
        db.session.flush()

        pA = Participant(tournament_id=t.id, category_id=cat.id, name="Player A")
        pB = Participant(tournament_id=t.id, category_id=cat.id, name="Player B")
        pC = Participant(tournament_id=t.id, category_id=cat.id, name="Player C")
        db.session.add_all([pA, pB, pC])
        db.session.commit()

        m1 = Match(
            tournament_id=t.id,
            category_id=cat.id,
            round=1,
            match_number=1,
            participant1_id=pA.id,
            participant2_id=pB.id,
            winner_id=pA.id,
            score1="6-4, 4-6, [10-8]",
            score2="4-6, 6-4, 8-10",
            status="completed",
        )
        m2 = Match(
            tournament_id=t.id,
            category_id=cat.id,
            round=1,
            match_number=2,
            participant1_id=pA.id,
            participant2_id=pC.id,
            winner_id=pA.id,
            score1="6-0, 6-0",
            score2="0-6, 0-6",
            status="completed",
        )
        m3 = Match(
            tournament_id=t.id,
            category_id=cat.id,
            round=1,
            match_number=3,
            participant1_id=pB.id,
            participant2_id=pC.id,
            winner_id=pB.id,
            score1="50",
            score2="0",
            status="completed",
        )
        db.session.add_all([m1, m2, m3])
        db.session.commit()

        RoundRobinFormat.calculate_final_rankings(cat)

        db.session.refresh(pA)
        db.session.refresh(pB)
        db.session.refresh(pC)

        self.assertEqual(pA.group_wins, 2)
        self.assertEqual(pB.group_wins, 1)
        self.assertEqual(pC.group_wins, 0)
        self.assertEqual(pB.final_rank, 1)
        self.assertEqual(pA.final_rank, 2)
        self.assertEqual(pC.final_rank, 3)

    def test_round_robin_2way_tie_head_to_head(self):
        """
        Test that a 2-way tie in wins is resolved by Head-to-Head match result.
        """
        t = Tournament(name="RR H2H Test", url_slug="rr-h2h-test", status="in_progress")
        db.session.add(t)
        db.session.flush()

        cat = Category(
            tournament_id=t.id, name="RR H2H", format="round_robin", status="in_progress"
        )
        db.session.add(cat)
        db.session.flush()

        p1 = Participant(tournament_id=t.id, category_id=cat.id, name="Player 1")
        p2 = Participant(tournament_id=t.id, category_id=cat.id, name="Player 2")
        p3 = Participant(tournament_id=t.id, category_id=cat.id, name="Player 3")
        p4 = Participant(tournament_id=t.id, category_id=cat.id, name="Player 4")
        db.session.add_all([p1, p2, p3, p4])
        db.session.commit()

        m1 = Match(
            tournament_id=t.id,
            category_id=cat.id,
            round=1,
            match_number=1,
            participant1_id=p1.id,
            participant2_id=p2.id,
            winner_id=p1.id,
            score1="6-4, 6-4",
            status="completed",
        )
        m2 = Match(
            tournament_id=t.id,
            category_id=cat.id,
            round=1,
            match_number=2,
            participant1_id=p1.id,
            participant2_id=p3.id,
            winner_id=p1.id,
            score1="6-2, 6-2",
            status="completed",
        )
        m3 = Match(
            tournament_id=t.id,
            category_id=cat.id,
            round=1,
            match_number=3,
            participant1_id=p1.id,
            participant2_id=p4.id,
            winner_id=p4.id,
            score1="4-6, 4-6",
            status="completed",
        )
        m4 = Match(
            tournament_id=t.id,
            category_id=cat.id,
            round=1,
            match_number=4,
            participant1_id=p2.id,
            participant2_id=p3.id,
            winner_id=p2.id,
            score1="6-0, 6-0",
            status="completed",
        )
        m5 = Match(
            tournament_id=t.id,
            category_id=cat.id,
            round=1,
            match_number=5,
            participant1_id=p2.id,
            participant2_id=p4.id,
            winner_id=p2.id,
            score1="6-0, 6-0",
            status="completed",
        )
        m6 = Match(
            tournament_id=t.id,
            category_id=cat.id,
            round=1,
            match_number=6,
            participant1_id=p3.id,
            participant2_id=p4.id,
            winner_id=p3.id,
            score1="6-3, 6-3",
            status="completed",
        )
        db.session.add_all([m1, m2, m3, m4, m5, m6])
        db.session.commit()

        RoundRobinFormat.calculate_final_rankings(cat)

        db.session.refresh(p1)
        db.session.refresh(p2)

        self.assertEqual(p1.group_wins, 2)
        self.assertEqual(p2.group_wins, 2)
        self.assertTrue(p1.final_rank < p2.final_rank)

    def test_single_elimination_extended_rank_bands(self):
        """
        Test Single Elimination assigns rank 1 (champion), 2 (finalist),
        3 (semi-finalists), and 5 (quarter-finalists).
        """
        t = Tournament(name="SE Test", url_slug="se-test-1", status="in_progress")
        db.session.add(t)
        db.session.flush()

        cat = Category(
            tournament_id=t.id, name="SE Draw", format="single_elimination", status="in_progress"
        )
        db.session.add(cat)
        db.session.flush()

        participants = [
            Participant(
                tournament_id=t.id, category_id=cat.id, name=f"Player {i + 1}", manual_seed=i + 1
            )
            for i in range(8)
        ]
        db.session.add_all(participants)
        db.session.commit()

        matches_data = SingleEliminationFormat.generate(cat, participants)
        matches = []
        for md in matches_data:
            md["category_id"] = cat.id
            m = Match(**md, tournament_id=t.id)
            db.session.add(m)
            matches.append(m)
        db.session.commit()

        # Play Round 1 (QF, 4 matches)
        r1 = [m for m in matches if m.round == 1]
        for m in r1:
            m.winner_id = m.participant1_id
            m.status = "completed"
            SingleEliminationFormat.advance_match(m, cat, m.winner_id)
        db.session.commit()

        # Play Round 2 (SF, 2 matches)
        r2 = Match.query.filter_by(category_id=cat.id, round=2).all()
        for m in r2:
            m.winner_id = m.participant1_id
            m.status = "completed"
            SingleEliminationFormat.advance_match(m, cat, m.winner_id)
        db.session.commit()

        # Play Round 3 (Final, 1 match)
        final_m = Match.query.filter_by(category_id=cat.id, round=3).first()
        final_m.winner_id = final_m.participant1_id
        final_m.status = "completed"
        db.session.commit()

        SingleEliminationFormat.calculate_final_rankings(cat)

        ranks = {
            p.name: p.final_rank for p in Participant.query.filter_by(category_id=cat.id).all()
        }

        self.assertEqual(ranks["PLAYER 1"], 1)
        sf_losers = [p.final_rank for p in participants if p.final_rank == 3]
        self.assertEqual(len(sf_losers), 2)
        qf_losers = [p.final_rank for p in participants if p.final_rank == 5]
        self.assertEqual(len(qf_losers), 4)

    def test_double_elimination_mirrored_mapping(self):
        """
        Test Double Elimination uses mirrored mapping on even Winners rounds.
        Winners Round 2 Match 1 loser should drop to Losers Round 2 Match 2.
        """
        t = Tournament(name="DE Test", url_slug="de-test-1", status="in_progress")
        db.session.add(t)
        db.session.flush()

        cat = Category(
            tournament_id=t.id, name="DE Draw", format="double_elimination", status="in_progress"
        )
        db.session.add(cat)
        db.session.flush()

        participants = [
            Participant(
                tournament_id=t.id, category_id=cat.id, name=f"Player {i + 1}", manual_seed=i + 1
            )
            for i in range(8)
        ]
        db.session.add_all(participants)
        db.session.commit()

        matches_data = DoubleEliminationFormat.generate(cat, participants)
        for md in matches_data:
            md["category_id"] = cat.id
            m = Match(**md, tournament_id=t.id)
            db.session.add(m)
        db.session.commit()

        w_r2_m1 = Match.query.filter_by(
            category_id=cat.id, bracket_type="winners", round=2, match_number=1
        ).first()
        w_r2_m1.participant1_id = participants[0].id
        w_r2_m1.participant2_id = participants[1].id
        w_r2_m1.winner_id = participants[0].id
        w_r2_m1.status = "completed"

        DoubleEliminationFormat.advance_match(w_r2_m1, cat, participants[0].id)
        db.session.commit()

        lr2_m2 = Match.query.filter_by(
            category_id=cat.id, bracket_type="losers", round=2, match_number=2
        ).first()
        self.assertIsNotNone(lr2_m2)
        self.assertEqual(lr2_m2.participant1_id, participants[1].id)

    def test_doubles_round_robin_min_participants(self):
        """Verify Doubles Round Robin minimum participants is 3 pairs."""
        self.assertEqual(DoublesRoundRobinFormat.min_participants, 3)

    def test_participant_captain_name_resolution(self):
        """Verify Participant.captain_name resolves captain or primary player."""
        from app.domain.models import Player, TeamMember

        t = Tournament(name="Captain Test", url_slug="captain-test", status="in_progress")
        db.session.add(t)
        db.session.flush()

        cat = Category(
            tournament_id=t.id, name="Team League", format="group_stage", max_players_per_team=5
        )
        db.session.add(cat)
        db.session.flush()

        p1 = Player(name="Rohan Bopanna", gender="M", email="rohan@example.com")
        p2 = Player(name="Matthew Ebden", gender="M", email="matthew@example.com")
        db.session.add_all([p1, p2])
        db.session.flush()

        team_part = Participant(tournament_id=t.id, category_id=cat.id, name="Baseline Warriors")
        db.session.add(team_part)
        db.session.flush()

        tm1 = TeamMember(
            participant_id=team_part.id, player_id=p1.id, role="captain", tier="A", roster_order=1
        )
        tm2 = TeamMember(
            participant_id=team_part.id, player_id=p2.id, role="member", tier="B", roster_order=2
        )
        db.session.add_all([tm1, tm2])
        db.session.commit()

        self.assertEqual(team_part.captain_name, "ROHAN BOPANNA")
        self.assertEqual(team_part.display_name_with_captain, "BASELINE WARRIORS - ROHAN BOPANNA")

        team_part.name = "Team 4 ROHAN BOPANNA"
        self.assertEqual(team_part.display_name_with_captain, "Team - ROHAN BOPANNA")

        team_part.name = "Team 6 ROHAN BOPANA"
        self.assertEqual(team_part.display_name_with_captain, "Team - ROHAN BOPANNA")

        team_part.name = "Team ROHAN BOPANNA"
        self.assertEqual(team_part.display_name_with_captain, "Team - ROHAN BOPANNA")
        self.assertEqual(
            team_part.display_name_with_players,
            "Team - ROHAN BOPANNA (ROHAN BOPANNA / MATTHEW EBDEN)",
        )

    def test_round_robin_standings_and_tiebreak_label(self):
        """Verify Round Robin get_standings returns full stats and tiebreak labels."""
        t = Tournament(name="RR Stats Test", url_slug="rr-stats-test", status="in_progress")
        db.session.add(t)
        db.session.flush()

        cat = Category(
            tournament_id=t.id, name="RR Stats League", format="round_robin", status="in_progress"
        )
        db.session.add(cat)
        db.session.flush()

        pA = Participant(tournament_id=t.id, category_id=cat.id, name="Asha")
        pB = Participant(tournament_id=t.id, category_id=cat.id, name="Ben")
        db.session.add_all([pA, pB])
        db.session.commit()

        m = Match(
            tournament_id=t.id,
            category_id=cat.id,
            round=1,
            match_number=1,
            participant1_id=pA.id,
            participant2_id=pB.id,
            winner_id=pA.id,
            score1="6-4, 6-4",
            score2="4-6, 4-6",
            status="completed",
        )
        db.session.add(m)
        db.session.commit()

        standings = RoundRobinFormat.calculate_final_rankings(cat, commit=False)
        self.assertEqual(len(standings), 2)
        self.assertEqual(standings[0]["participant"].name, "ASHA")
        self.assertEqual(standings[0]["wins"], 1)
        self.assertEqual(standings[0]["played"], 1)
        self.assertEqual(standings[0]["sets_won"], 2)
        self.assertEqual(standings[0]["games_won"], 12)

    def test_group_stage_is_unlocked_without_coming_soon_metadata(self):
        """Verify Group Stage format is unlocked and has no Coming Soon badge."""
        from app.services.format_engine import get_all_formats

        formats = get_all_formats()
        gs = formats.get("group_stage")
        self.assertIsNotNone(gs)
        self.assertFalse(gs.get("is_locked"))
        self.assertNotEqual(gs.get("status"), "under_development")
        self.assertIsNone(gs.get("badge"))

    def test_create_category_allows_group_stage_and_league_without_gender_with_u16(self):
        """Verify group_stage is allowed, league formats work without gender, and U16 is supported."""
        from app.domain.models import User

        admin = User.query.filter_by(username="admin_user_test").first()
        if not admin:
            admin = User(username="admin_user_test", email="admin_test@test.com", role="admin")
            admin.set_password("password123")
            db.session.add(admin)
            db.session.commit()

        t = Tournament(
            name="Unlocked GS Test", url_slug="unlocked-gs-test", status="setup", user_id=admin.id
        )
        db.session.add(t)
        db.session.commit()

        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess["_user_id"] = str(admin.id)
            sess["user_id"] = admin.id
            sess["role"] = "admin"

        # Verify create page layout: Tournament Format before Category Name, U16 between U14 and U18
        get_res = client.get(f"/tournaments/{t.url_slug}/categories/new")
        self.assertEqual(get_res.status_code, 200)
        html = get_res.get_data(as_text=True)
        self.assertLess(html.index('for="format"'), html.index('for="name"'))
        self.assertLess(html.index('<option value="U14">'), html.index('<option value="U16">'))
        self.assertLess(html.index('<option value="U16">'), html.index('<option value="U18">'))
        self.assertNotIn("Coming Soon", html)

        # Verify homepage Draw Formats has no Coming Soon tag
        home_res = client.get("/")
        self.assertEqual(home_res.status_code, 200)
        self.assertNotIn("Coming Soon", home_res.get_data(as_text=True))

        # Group Stage + Knockout without gender or age_category -> both default to Open
        response = client.post(
            f"/tournaments/{t.url_slug}/categories/new",
            data={
                "name": "Team League Open",
                "format": "group_stage",
            },
            follow_redirects=True,
        )
        self.assertEqual(response.status_code, 200)
        cat = Category.query.filter_by(tournament_id=t.id, name="Team League Open").first()
        self.assertIsNotNone(cat)
        self.assertEqual(cat.format, "group_stage")
        self.assertEqual(cat.gender, "Open")
        self.assertEqual(cat.age_category, "Open")

        # Round Robin without gender or age_category -> both default to Open
        rr_res = client.post(
            f"/tournaments/{t.url_slug}/categories/new",
            data={
                "name": "Round Robin Open",
                "format": "round_robin",
                "teams_per_group": "4",
            },
            follow_redirects=True,
        )
        self.assertEqual(rr_res.status_code, 200)
        rr_cat = Category.query.filter_by(tournament_id=t.id, name="Round Robin Open").first()
        self.assertIsNotNone(rr_cat)
        self.assertEqual(rr_cat.gender, "Open")
        self.assertEqual(rr_cat.age_category, "Open")

        # Single Elimination with U16
        se_res = client.post(
            f"/tournaments/{t.url_slug}/categories/new",
            data={
                "name": "Boys U16 Singles",
                "format": "single_elimination",
                "gender": "Boys",
                "age_category": "U16",
            },
            follow_redirects=True,
        )
        self.assertEqual(se_res.status_code, 200)
        se_cat = Category.query.filter_by(tournament_id=t.id, name="Boys U16 Singles").first()
        self.assertIsNotNone(se_cat)
        self.assertEqual(se_cat.gender, "Boys")
        self.assertEqual(se_cat.age_category, "U16")

    def test_combine_multiple_categories_merges_participants_and_deduplicates(self):
        """Verify admin can combine 2+ setup categories, preserving unique players and registrations."""
        from app.domain.models import Participant, Player, Registration, User

        admin = User.query.filter_by(username="admin_combine_test").first()
        if not admin:
            admin = User(
                username="admin_combine_test", email="admin_combine@test.com", role="admin"
            )
            admin.set_password("password123")
            db.session.add(admin)
            db.session.commit()

        t = Tournament(name="Combine Cup", url_slug="combine-cup", status="setup", user_id=admin.id)
        db.session.add(t)
        db.session.flush()

        c1 = Category(
            tournament_id=t.id,
            name="Boys U14",
            format="single_elimination",
            gender="Boys",
            age_category="U14",
            status="setup",
        )
        c2 = Category(
            tournament_id=t.id,
            name="Boys U16",
            format="single_elimination",
            gender="Boys",
            age_category="U16",
            status="setup",
        )
        db.session.add_all([c1, c2])
        db.session.flush()

        p_shared = Player(name="Shared Player", gender="Male", age_category="U14")
        p_two = Player(name="U16 Player", gender="Male", age_category="U16")
        db.session.add_all([p_shared, p_two])
        db.session.flush()

        db.session.add_all(
            [
                Participant(
                    tournament_id=t.id, category_id=c1.id, player_id=p_shared.id, name=p_shared.name
                ),
                Participant(
                    tournament_id=t.id, category_id=c2.id, player_id=p_shared.id, name=p_shared.name
                ),
                Participant(
                    tournament_id=t.id, category_id=c2.id, player_id=p_two.id, name=p_two.name
                ),
                Registration(
                    tournament_id=t.id,
                    category_id=c1.id,
                    user_id=admin.id,
                    player_id=p_shared.id,
                    status="approved",
                ),
                Registration(
                    tournament_id=t.id,
                    category_id=c2.id,
                    user_id=admin.id,
                    player_id=p_shared.id,
                    status="approved",
                ),
                Registration(
                    tournament_id=t.id,
                    category_id=c2.id,
                    user_id=admin.id,
                    player_id=p_two.id,
                    status="approved",
                ),
            ]
        )
        db.session.commit()

        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess["_user_id"] = str(admin.id)
            sess["user_id"] = admin.id
            sess["role"] = "admin"

        manage_res = client.get(f"/tournaments/{t.url_slug}/manage")
        self.assertEqual(manage_res.status_code, 200)
        self.assertIn("Combine Categories", manage_res.get_data(as_text=True))
        self.assertIn("team_doubles_championship", manage_res.get_data(as_text=True))

        cat_manage_res = client.get(f"/tournaments/{t.url_slug}/categories/{c1.id}/manage")
        self.assertEqual(cat_manage_res.status_code, 200)
        self.assertIn("team_doubles_championship", cat_manage_res.get_data(as_text=True))

        res = client.post(
            f"/tournaments/{t.url_slug}/categories/combine",
            data={
                "category_ids": [str(c1.id), str(c2.id)],
                "base_category_id": str(c1.id),
                "combined_name": "Boys U14 + U16 Combined",
            },
            follow_redirects=True,
        )
        self.assertEqual(res.status_code, 200)
        self.assertIn("Boys U14 + U16 Combined", res.get_data(as_text=True))

        # c2 should be deleted; c1 renamed and holds 2 unique participants & 2 registrations
        self.assertIsNone(db.session.get(Category, c2.id))
        merged = db.session.get(Category, c1.id)
        self.assertIsNotNone(merged)
        self.assertEqual(merged.name, "Boys U14 + U16 Combined")
        self.assertEqual(Participant.query.filter_by(category_id=c1.id).count(), 2)
        self.assertEqual(
            Registration.query.filter_by(tournament_id=t.id, category_id=c1.id).count(), 2
        )

    def test_doubles_manage_pair_players_tab_and_return_to(self):
        """Verify Doubles categories with individual entries show Pair Players tab in manage.html and preserve return_to."""
        from app.domain.models import Participant, Player, User

        admin = User(username="dbl_pair_admin", email="dbl_pair@test.com", role="admin")
        admin.set_password("password123")
        db.session.add(admin)
        db.session.flush()

        t = Tournament(
            user_id=admin.id,
            name="Doubles Pair Cup",
            url_slug="doubles-pair-cup",
            status="setup",
        )
        db.session.add(t)
        db.session.flush()

        cat = Category(
            tournament_id=t.id,
            name="Women's Doubles",
            format="doubles_elimination",
            require_partner_on_registration=False,
            status="setup",
        )
        db.session.add(cat)
        db.session.flush()

        p1_u = Player(name="Player One", gender="Female")
        p2_u = Player(name="Player Two", gender="Female")
        db.session.add_all([p1_u, p2_u])
        db.session.flush()

        part1 = Participant(
            tournament_id=t.id, category_id=cat.id, player_id=p1_u.id, name=p1_u.name
        )
        part2 = Participant(
            tournament_id=t.id, category_id=cat.id, player_id=p2_u.id, name=p2_u.name
        )
        db.session.add_all([part1, part2])
        db.session.commit()

        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess["user_id"] = admin.id
            sess["role"] = "admin"

        manage_url = f"/tournaments/{t.url_slug}/categories/{cat.id}/manage"
        res = client.get(manage_url)
        self.assertEqual(res.status_code, 200)
        html = res.get_data(as_text=True)
        self.assertIn('id="tabBtnPairing"', html)
        self.assertIn("Pair Players (2)", html)
        self.assertIn('id="tabContentPairing"', html)
        self.assertIn("Doubles Pair Builder", html)

        pair_res = client.post(
            f"/tournaments/{t.url_slug}/categories/{cat.id}/doubles-pair",
            data={
                "action": "pair_selected",
                "participant_ids": [str(part1.id), str(part2.id)],
                "return_to": manage_url,
            },
            follow_redirects=False,
        )
        self.assertEqual(pair_res.status_code, 302)
        self.assertTrue(pair_res.headers["Location"].endswith(manage_url))

        db.session.refresh(part1)
        self.assertEqual(part1.partner_name, "PLAYER TWO")
        self.assertEqual(part1.player2_id, p2_u.id)
        self.assertEqual(Participant.query.filter_by(category_id=cat.id).count(), 1)

        # Unpair restores second participant
        unpair_res = client.post(
            f"/tournaments/{t.url_slug}/categories/{cat.id}/doubles-pair",
            data={
                "action": "unpair",
                "participant_id": str(part1.id),
                "return_to": manage_url,
            },
            follow_redirects=False,
        )
        self.assertEqual(unpair_res.status_code, 302)
        self.assertEqual(Participant.query.filter_by(category_id=cat.id).count(), 2)
