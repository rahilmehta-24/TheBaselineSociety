import os
import tempfile
import unittest
from datetime import date

from flask_migrate import upgrade

from app import create_app
from app.domain.models import (
    Category,
    Group,
    Match,
    Participant,
    Player,
    PlayerCategoryTier,
    Registration,
    TeamMember,
    Tournament,
    User,
    db,
)
from app.services.tennis_logic import calculate_team_fixture_status, derive_team_rubber_split


class GroupStageWorkflowUpgradesTestCase(unittest.TestCase):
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
            upgrade()

    @classmethod
    def tearDownClass(cls):
        db.session.remove()
        cls.app_context.pop()
        if os.path.exists(cls.db_path):
            os.remove(cls.db_path)

    def setUp(self):
        with self.app.app_context():
            db.session.remove()
            Match.query.delete()
            TeamMember.query.delete()
            PlayerCategoryTier.query.delete()
            Registration.query.delete()
            Participant.query.delete()
            Group.query.delete()
            Category.query.delete()
            Tournament.query.delete()
            Player.query.delete()
            User.query.delete()
            db.session.commit()

            superadmin = User(username="sa_user", email="sa@test.com", role="superadmin")
            superadmin.set_password("password123")
            player_u = User(username="public_player", email="player@test.com", role="player")
            player_u.set_password("password123")
            db.session.add_all([superadmin, player_u])
            db.session.flush()

            tournament = Tournament(
                name="Baseline Grand League",
                url_slug="baseline-grand-league",
                user_id=superadmin.id,
                start_date=date(2026, 12, 5),
                end_date=date(2026, 12, 7),
                num_courts=4,
                court_names="Court 1, Court 2, Court 3, Court 4",
                status="in_progress",
            )
            db.session.add(tournament)
            db.session.commit()

            self.sa_id = superadmin.id
            self.player_user_id = player_u.id
            self.tournament_id = tournament.id
            self.slug = tournament.url_slug

        self.client = self.app.test_client()

    def _login_as(self, user_id, role):
        with self.client.session_transaction() as sess:
            sess["_user_id"] = str(user_id)
            sess["user_id"] = user_id
            sess["role"] = role

    def test_01_dynamic_singles_doubles_split_and_rubbers(self):
        """Custom S and D counts derive K = S + 2*D and generate matching dynamic rubbers."""
        self._login_as(self.sa_id, "superadmin")

        s, d, k = derive_team_rubber_split(None, singles_count=2, doubles_count=1)
        self.assertEqual((s, d, k), (2, 1, 4))

        res = self.client.post(
            f"/tournaments/{self.slug}/categories/new",
            data={
                "name": "Custom 4-Player Team Cup",
                "format": "group_stage",
                "gender": "Mix",
                "age_category": "Open",
                "singles_count": "2",
                "doubles_count": "1",
                "total_games": "7",
                "num_groups": "2",
                "qualifiers_per_group": "2",
            },
            follow_redirects=False,
        )
        self.assertIn(res.status_code, (302, 200))

        with self.app.app_context():
            cat = Category.query.filter_by(name="Custom 4-Player Team Cup").first()
            self.assertIsNotNone(cat)
            self.assertEqual(cat.singles_count, 2)
            self.assertEqual(cat.doubles_count, 1)
            self.assertEqual(cat.max_players_per_team, 4)

            # Register 16 players -> 4 teams of 4 across 2 groups
            reg_players = []
            for idx in range(16):
                pl = Player(name=f"Player {idx + 1}", gender="Male", age_category="Open")
                db.session.add(pl)
                db.session.flush()
                db.session.add(
                    Registration(
                        tournament_id=self.tournament_id,
                        category_id=cat.id,
                        user_id=self.sa_id,
                        player_id=pl.id,
                        status="approved",
                        payment_status="free",
                        payment_method="free",
                    )
                )
                reg_players.append(pl)
            db.session.commit()

            # Admin assigns players into Tiers A..D cleanly via API
            assignments = []
            letters = ["A", "B", "C", "D"]
            for i, pl in enumerate(reg_players):
                assignments.append(
                    {
                        "player_id": pl.id,
                        "tier": letters[i % 4],
                        "role": "captain" if i % 4 == 0 else "player",
                    }
                )
            tier_resp = self.client.post(
                f"/tournaments/{self.slug}/categories/{cat.id}/tiers/assign",
                json={"assignments": assignments, "replace_all": True},
            )
            self.assertEqual(tier_resp.status_code, 200)
            self.assertEqual(PlayerCategoryTier.query.filter_by(category_id=cat.id).count(), 16)

            # Unassign one player and re-assign back to Tier A
            unassign_resp = self.client.post(
                f"/tournaments/{self.slug}/categories/{cat.id}/tiers/assign",
                json={"assignments": [{"player_id": reg_players[0].id, "tier": "NONE"}]},
            )
            self.assertEqual(unassign_resp.status_code, 200)
            self.assertIsNone(
                PlayerCategoryTier.query.filter_by(
                    category_id=cat.id, player_id=reg_players[0].id
                ).first()
            )
            self.client.post(
                f"/tournaments/{self.slug}/categories/{cat.id}/tiers/assign",
                json={
                    "assignments": [
                        {"player_id": reg_players[0].id, "tier": "A", "role": "captain"}
                    ]
                },
            )

            # Generate teams using 1-Click Auto-Fill endpoint
            auto_resp = self.client.post(
                f"/tournaments/{self.slug}/categories/{cat.id}/teams/auto-create",
                json={},
            )
            self.assertEqual(auto_resp.status_code, 200)
            self.assertEqual(auto_resp.get_json()["team_count"], 4)

            # Start category to generate fixtures & rubbers (2 Singles + 1 Doubles = 3 rubbers)
            start_resp = self.client.post(
                f"/tournaments/{self.slug}/categories/{cat.id}/manage",
                data={"action": "start_category"},
                follow_redirects=False,
            )
            self.assertIn(start_resp.status_code, (302, 200))

            parent_fixtures = Match.query.filter_by(category_id=cat.id, parent_match_id=None).all()
            self.assertGreater(len(parent_fixtures), 0)
            rubbers = sorted(parent_fixtures[0].sub_matches, key=lambda r: r.rubber_number)
            self.assertEqual(len(rubbers), 3)
            self.assertEqual(
                [r.rubber_type for r in rubbers], ["singles_1", "singles_2", "doubles_1"]
            )

            # Allot lineup using dynamic rubber_<id> payload
            t1 = db.session.get(Participant, parent_fixtures[0].participant1_id)
            t2 = db.session.get(Participant, parent_fixtures[0].participant2_id)
            t1_m = sorted(t1.team_members, key=lambda m: m.roster_order)
            t2_m = sorted(t2.team_members, key=lambda m: m.roster_order)
            lineup_resp = self.client.post(
                f"/t/{self.slug}/categories/{cat.id}/fixtures/{parent_fixtures[0].id}/lineup",
                data={
                    f"rubber_{rubbers[0].id}_p1_player1": str(t1_m[0].player_id),
                    f"rubber_{rubbers[0].id}_p2_player1": str(t2_m[0].player_id),
                    f"rubber_{rubbers[1].id}_p1_player1": str(t1_m[1].player_id),
                    f"rubber_{rubbers[1].id}_p2_player1": str(t2_m[1].player_id),
                    f"rubber_{rubbers[2].id}_p1_player1": str(t1_m[2].player_id),
                    f"rubber_{rubbers[2].id}_p1_player2": str(t1_m[3].player_id),
                    f"rubber_{rubbers[2].id}_p2_player1": str(t2_m[2].player_id),
                    f"rubber_{rubbers[2].id}_p2_player2": str(t2_m[3].player_id),
                },
                follow_redirects=False,
            )
            self.assertIn(lineup_resp.status_code, (302, 200))
            db.session.refresh(rubbers[1])
            self.assertEqual(rubbers[1].p1_player1_id, t1_m[1].player_id)

            # Dynamic clinch check for 2-rubber tie (target 8 out of 14 games)
            st_2r = calculate_team_fixture_status(
                [
                    {"score1": "5-2", "status": "completed", "participant1_id": 1, "winner_id": 1},
                    {"score1": "3-4", "status": "completed", "participant1_id": 1, "winner_id": 2},
                ],
                total_games=7,
            )
            self.assertTrue(st_2r["is_decided"])
            self.assertEqual(st_2r["target_games_to_win"], 8)
            self.assertEqual(st_2r["winner_indicator"], 1)

    def test_02_save_draft_progress_per_card_and_group_swaps_and_public_lock(self):
        """Partial per-card chit Save Progress, team group swap, group session labels, and Public 3-tab lock."""
        self._login_as(self.sa_id, "superadmin")

        with self.app.app_context():
            cat = Category(
                tournament_id=self.tournament_id,
                name="Team League K6",
                format="group_stage",
                has_group_stage=True,
                num_groups=2,
                qualifiers_per_group=2,
                max_players_per_team=6,
                singles_count=2,
                doubles_count=2,
                total_games=7,
                draw_published=True,
            )
            db.session.add(cat)
            db.session.flush()
            cat_id = cat.id

            # 24 approved player registrations -> 4 teams of 6
            players = []
            for idx in range(24):
                pl = Player(name=f"Draft Player {idx + 1}", gender="Male", age_category="Open")
                db.session.add(pl)
                db.session.flush()
                db.session.add(
                    Registration(
                        tournament_id=self.tournament_id,
                        category_id=cat_id,
                        user_id=self.sa_id,
                        player_id=pl.id,
                        status="approved",
                        payment_status="free",
                        payment_method="free",
                    )
                )
                db.session.add(
                    PlayerCategoryTier(
                        category_id=cat_id,
                        player_id=pl.id,
                        tier=chr(65 + (idx % 6)),
                        role="captain" if idx % 6 == 0 else "player",
                    )
                )
                players.append(pl)
            db.session.commit()
            p_ids = [p.id for p in players]

        # 1. Partial Save Progress (only 2 chits drawn on Team 1 Chit Card, rest empty)
        partial_slots = [
            [p_ids[0], p_ids[1], None, None, None, None],
            [None, None, None, None, None, None],
            [None, None, None, None, None, None],
            [None, None, None, None, None, None],
        ]
        save_resp = self.client.post(
            f"/tournaments/{self.slug}/categories/{cat_id}/teams/save-progress",
            json={
                "slots": partial_slots,
                "team_names": ["Team 1", "Team 2", "Team 3", "Team 4"],
                "card_idx": 0,
                "card_timestamps": {"0": "15:00"},
            },
        )
        self.assertEqual(save_resp.status_code, 200)
        body = save_resp.get_json()
        self.assertTrue(body["success"])
        self.assertEqual(body["filled_count"], 2)
        self.assertEqual(body["total_count"], 24)

        # Duplicate player should be blocked when saving progress
        dup_slots = [
            [p_ids[0], None, None, None, None, None],
            [p_ids[0], None, None, None, None, None],
        ]
        dup_resp = self.client.post(
            f"/tournaments/{self.slug}/categories/{cat_id}/teams/save-progress",
            json={"slots": dup_slots, "card_idx": 1},
        )
        self.assertEqual(dup_resp.status_code, 400)

        # 2. Finalize Manual Chit Teams (4 teams x 6 players)
        manual_resp = self.client.post(
            f"/tournaments/{self.slug}/categories/{cat_id}/teams/create-manual",
            json={
                "teams": [
                    {
                        "name": f"Team {t + 1}",
                        "member_ids": [p_ids[t * 6 + k] for k in range(6)],
                    }
                    for t in range(4)
                ]
            },
        )
        self.assertEqual(manual_resp.status_code, 200)

        # Verify Quick Presets section was removed from Create Category & mobile grids are safe
        create_resp = self.client.get(f"/tournaments/{self.slug}/categories/new")
        self.assertEqual(create_resp.status_code, 200)
        create_html = create_resp.data.decode("utf-8")
        self.assertNotIn("Quick Sport &amp; Format Presets", create_html)
        self.assertNotIn("Quick Sport & Format Presets", create_html)
        self.assertIn("minmax(min(100%, 200px), 1fr)", create_html)

        # Verify Step 1 & Step 2 admin templates render cleanly with mobile-safe grids
        manage_resp = self.client.get(f"/tournaments/{self.slug}/categories/{cat_id}/manage")
        self.assertEqual(manage_resp.status_code, 200)
        manage_html = manage_resp.data.decode("utf-8")
        self.assertIn("1A. Rules &amp; Team Size", manage_html)
        self.assertIn("1B. Group Structure", manage_html)
        self.assertNotIn("1C. Group Timings", manage_html)
        self.assertNotIn("Swap Any Two Teams", manage_html)
        self.assertIn("entrants-split-grid", manage_html)

        draft_resp = self.client.get(f"/tournaments/{self.slug}/categories/{cat_id}/draft")
        self.assertEqual(draft_resp.status_code, 200)
        draft_html = draft_resp.data.decode("utf-8")
        self.assertIn("1. Tournament Setup", draft_html)
        self.assertIn("2. Team Formation", draft_html)
        self.assertIn("3. Schedule &amp; Launch", draft_html)
        self.assertIn("2C. View Teams by Group", draft_html)
        self.assertIn("Section B: Group Allocation &amp; Manual Swaps", draft_html)
        self.assertIn("minmax(min(100%, 270px), 1fr)", draft_html)
        # Even after teams are created, previous steps stay unlocked & navigable until matches start
        self.assertIn("Setup Editable", draft_html)
        self.assertIn("Previous: Step 1", draft_html)
        self.assertNotIn("Matches Have Started", draft_html)

        # Going back to edit tiers before matches start must still be allowed
        pre_start_tier = self.client.post(
            f"/tournaments/{self.slug}/categories/{cat_id}/tiers/assign",
            json={"assignments": [{"player_id": p_ids[0], "tier": "A", "role": "captain"}]},
        )
        self.assertEqual(pre_start_tier.status_code, 200)

        # 3. Test Team Swap and Group Session Timings
        with self.app.app_context():
            teams = Participant.query.filter_by(category_id=cat_id).order_by(Participant.id).all()
            groups = Group.query.filter_by(category_id=cat_id).order_by(Group.id).all()
            g_a_team = next(t for t in teams if t.group_id == groups[0].id)
            g_b_team = next(t for t in teams if t.group_id == groups[1].id)
            ga_id, gb_id = groups[0].id, groups[1].id
            ta_id, tb_id = g_a_team.id, g_b_team.id

        swap_resp = self.client.post(
            f"/tournaments/{self.slug}/categories/{cat_id}/swap-team-groups",
            json={"team_a_id": ta_id, "team_b_id": tb_id},
        )
        self.assertEqual(swap_resp.status_code, 200)
        with self.app.app_context():
            self.assertEqual(db.session.get(Participant, ta_id).group_id, gb_id)
            self.assertEqual(db.session.get(Participant, tb_id).group_id, ga_id)

        timings_resp = self.client.post(
            f"/tournaments/{self.slug}/categories/{cat_id}/groups/timings",
            data={
                "next_target": "manage",
                f"start_time_{ga_id}": "09:30",
                f"assigned_courts_{ga_id}": "Court 1, Court 2",
                f"session_label_{ga_id}": "Day 1 Morning",
            },
            follow_redirects=False,
        )
        self.assertIn(timings_resp.status_code, (302, 200))
        with self.app.app_context():
            self.assertEqual(db.session.get(Group, ga_id).session_label, "Day 1 Morning")

        # 4. Start category & verify Public/Player View hides admin actions + locks unallotted ties
        self.client.post(
            f"/tournaments/{self.slug}/categories/{cat_id}/manage",
            data={"action": "start_category"},
            follow_redirects=False,
        )

        self._login_as(self.player_user_id, "player")
        pub_resp = self.client.get(f"/t/{self.slug}/categories/{cat_id}")
        self.assertEqual(pub_resp.status_code, 200)
        pub_html = pub_resp.data.decode("utf-8")
        self.assertIn("1. Squads &amp; Tiers", pub_html)
        self.assertIn("2. Lineups &amp; Score Progress", pub_html)
        self.assertIn("3. Knockouts &amp; Finals", pub_html)
        self.assertIn("Tie Lineups Pending Captain Nomination", pub_html)
        self.assertNotIn("Allot Lineup", pub_html)
        self.assertNotIn("Manage Category", pub_html)
        self.assertNotIn("Team Draft Board", pub_html)

        # 5. Once actual category matches start, previous setup steps are locked in UI + backend
        self._login_as(self.sa_id, "superadmin")
        started_draft = self.client.get(f"/tournaments/{self.slug}/categories/{cat_id}/draft")
        started_html = started_draft.data.decode("utf-8")
        self.assertIn("Matches Have Started", started_html)
        self.assertIn("Previous Setup Steps Locked", started_html)

        locked_tier = self.client.post(
            f"/tournaments/{self.slug}/categories/{cat_id}/tiers/assign",
            json={"assignments": [{"player_id": p_ids[0], "tier": "B"}]},
        )
        self.assertEqual(locked_tier.status_code, 400)

        locked_auto = self.client.post(
            f"/tournaments/{self.slug}/categories/{cat_id}/teams/auto-create",
            json={},
        )
        self.assertEqual(locked_auto.status_code, 400)

        locked_manual = self.client.post(
            f"/tournaments/{self.slug}/categories/{cat_id}/teams/create-manual",
            json={"teams": [{"name": "Team 1", "member_ids": p_ids[:6]}]},
        )
        self.assertEqual(locked_manual.status_code, 400)

    def test_03_remove_under_dev_tag_and_enrolled_players_grouped(self):
        """Category view omits 'Under Development' badge and Enrolled Players groups multi-category players under Sr. No."""
        self._login_as(self.sa_id, "superadmin")

        with self.app.app_context():
            t_obj = db.session.get(Tournament, self.tournament_id)
            t_obj.has_categories = True
            cat_gs = Category(
                tournament_id=self.tournament_id,
                name="Test League View",
                format="group_stage",
                has_group_stage=True,
                max_players_per_team=5,
                total_games=7,
            )
            cat_ko = Category(
                tournament_id=self.tournament_id,
                name="GIRLS UNDER 12 with SERVE - Knock Out",
                format="single_elimination",
            )
            cat_rr = Category(
                tournament_id=self.tournament_id,
                name="UNDER 12 FEEDING POINT (FULL COURT) - Girls and Boys Mix - Round Robin",
                format="round_robin",
            )
            db.session.add_all([cat_gs, cat_ko, cat_rr])
            db.session.flush()
            gs_id, ko_id, rr_id = cat_gs.id, cat_ko.id, cat_rr.id

            p1 = Participant(
                tournament_id=self.tournament_id,
                category_id=ko_id,
                name="Heer shah",
                email="heer@example.com",
                payment_method="online",
                seed=1,
            )
            p2 = Participant(
                tournament_id=self.tournament_id,
                category_id=rr_id,
                name="Heer shah",
                email="heer@example.com",
                payment_method="online",
                seed=2,
            )
            db.session.add_all([p1, p2])
            db.session.commit()

        cat_view = self.client.get(f"/t/{self.slug}/categories/{gs_id}")
        self.assertEqual(cat_view.status_code, 200)
        cat_html = cat_view.data.decode("utf-8")
        self.assertNotIn("Under Development", cat_html)

        t_manage = self.client.get(f"/tournaments/{self.slug}/manage")
        self.assertEqual(t_manage.status_code, 200)
        manage_html = t_manage.data.decode("utf-8")
        self.assertIn("Sr. No", manage_html)
        self.assertIn("2 Categories", manage_html)
        self.assertEqual(manage_html.count('title="heer@example.com"'), 1)
        self.assertIn("GIRLS UNDER 12 with SERVE - Knock Out", manage_html)
        self.assertIn(
            "UNDER 12 FEEDING POINT (FULL COURT) - Girls and Boys Mix - Round Robin",
            manage_html,
        )

    def test_04_unified_tabs_fixtures_visible_and_tie_score_progress(self):
        """
        Admin & public share the 3-tab group stage view (Squads, Lineups & Score Progress, Knockouts),
        group fixtures stay visible on All Groups, rubber labels respect custom S/D counts,
        and tie-level save-score-progress auto-decides 3-3+TB and tie winners.
        """
        self._login_as(self.sa_id, "superadmin")

        with self.app.app_context():
            cat = Category(
                tournament_id=self.tournament_id,
                name="Custom 6-Player League",
                format="group_stage",
                has_group_stage=True,
                max_players_per_team=6,
                singles_count=2,
                doubles_count=2,
                total_games=7,
                num_groups=1,
                qualifiers_per_group=2,
                status="in_progress",
            )
            db.session.add(cat)
            db.session.flush()
            cat_id = cat.id

            grp = Group(category_id=cat_id, name="Group A")
            db.session.add(grp)
            db.session.flush()

            team1 = Participant(
                tournament_id=self.tournament_id,
                category_id=cat_id,
                group_id=grp.id,
                name="Alpha Warriors",
                seed=1,
            )
            team2 = Participant(
                tournament_id=self.tournament_id,
                category_id=cat_id,
                group_id=grp.id,
                name="Bravo Aces",
                seed=2,
            )
            db.session.add_all([team1, team2])
            db.session.flush()

            # Create parent tie + 4 rubbers (2S + 2D)
            tie = Match(
                tournament_id=self.tournament_id,
                category_id=cat_id,
                group_id=grp.id,
                round=1,
                match_number=1,
                match_type="group_stage",
                participant1_id=team1.id,
                participant2_id=team2.id,
                status="scheduled",
            )
            db.session.add(tie)
            db.session.flush()
            tie_id = tie.id

            rubbers = []
            for idx, rtype in enumerate(["singles", "singles", "doubles", "doubles"], start=1):
                m = Match(
                    tournament_id=self.tournament_id,
                    category_id=cat_id,
                    group_id=grp.id,
                    round=1,
                    match_number=idx,
                    parent_match_id=tie_id,
                    match_type="rubber",
                    rubber_number=idx,
                    rubber_type=rtype,
                    participant1_id=team1.id,
                    participant2_id=team2.id,
                    status="scheduled",
                )
                rubbers.append(m)
            db.session.add_all(rubbers)
            db.session.commit()
            rubber_ids = [r.id for r in rubbers]

        # Admin GET /categories/<id> shows all 3 tabs + inline tie scoring + dynamic 2 Singles & 2 Doubles
        resp = self.client.get(f"/t/{self.slug}/categories/{cat_id}")
        self.assertEqual(resp.status_code, 200)
        html = resp.data.decode("utf-8")
        self.assertIn("publicGsTabBar", html)
        self.assertIn("1. Squads &amp; Tiers", html)
        self.assertIn("2. Lineups &amp; Score Progress", html)
        self.assertIn("3. Knockouts &amp; Finals", html)
        self.assertIn("4 Rubbers", html)
        self.assertIn("2 Singles &amp; 2 Doubles per tie", html)
        self.assertIn('title="Open scoring modal"', html)
        self.assertNotIn("Save Score Progress ✓", html)
        # Ensure .group-fixtures-container is NOT hidden with display: none on All Groups
        self.assertNotIn('class="group-fixtures-container" style="display: none;', html)

        # Partial live progress update (R1 = 3-2) keeps tie in_progress
        partial_resp = self.client.post(
            f"/tournaments/{self.slug}/categories/{cat_id}/ties/{tie_id}/save-score-progress",
            json={
                "rubbers": [
                    {"rubber_id": rubber_ids[0], "score1": "3", "score2": "2", "tb1": "", "tb2": ""}
                ]
            },
        )
        self.assertEqual(partial_resp.status_code, 200)
        p_json = partial_resp.get_json()
        self.assertTrue(p_json["success"])
        self.assertEqual(p_json["fixture_status"], "in_progress")
        self.assertEqual(p_json["score1"], "3")
        self.assertEqual(p_json["score2"], "2")

        # 3-3 without tiebreak points is rejected (400)
        bad_tb_resp = self.client.post(
            f"/tournaments/{self.slug}/categories/{cat_id}/ties/{tie_id}/save-score-progress",
            json={
                "rubbers": [
                    {"rubber_id": rubber_ids[0], "score1": "3", "score2": "3", "tb1": "", "tb2": ""}
                ]
            },
        )
        self.assertEqual(bad_tb_resp.status_code, 400)

        # Complete tie: R1 3-3 (7-4 TB -> 4-3), R2 5-2, R3 6-1 -> Total 15-6 (>= 15 clinch target -> Alpha Warriors wins)
        win_resp = self.client.post(
            f"/tournaments/{self.slug}/categories/{cat_id}/ties/{tie_id}/save-score-progress",
            json={
                "rubbers": [
                    {
                        "rubber_id": rubber_ids[0],
                        "score1": "3",
                        "score2": "3",
                        "tb1": "7",
                        "tb2": "4",
                    },
                    {
                        "rubber_id": rubber_ids[1],
                        "score1": "5",
                        "score2": "2",
                        "tb1": "",
                        "tb2": "",
                    },
                    {
                        "rubber_id": rubber_ids[2],
                        "score1": "6",
                        "score2": "1",
                        "tb1": "",
                        "tb2": "",
                    },
                ]
            },
        )
        self.assertEqual(win_resp.status_code, 200)
        w_json = win_resp.get_json()
        self.assertTrue(w_json["success"])
        self.assertEqual(w_json["fixture_status"], "completed")
        self.assertEqual(w_json["winner_name"], "ALPHA WARRIORS")
        self.assertEqual(w_json["score1"], "15")
        self.assertEqual(w_json["score2"], "6")

    def test_05_create_and_manage_live_formula_preview(self):
        """Category create and manage pages render the live K = S + 2D formula bar and 1-player-per-match preview."""
        self._login_as(self.sa_id, "superadmin")

        create_page = self.client.get(f"/tournaments/{self.slug}/categories/new")
        self.assertEqual(create_page.status_code, 200)
        c_html = create_page.data.decode("utf-8")
        self.assertIn("createLiveFormulaBox", c_html)
        self.assertIn("createRubberBreakdownBox", c_html)

        with self.app.app_context():
            cat = Category(
                tournament_id=self.tournament_id,
                name="Formula Manage League",
                format="group_stage",
                has_group_stage=True,
                max_players_per_team=5,
                singles_count=1,
                doubles_count=2,
                total_games=7,
            )
            db.session.add(cat)
            db.session.commit()
            cat_id = cat.id

        manage_page = self.client.get(f"/tournaments/{self.slug}/categories/{cat_id}/manage")
        self.assertEqual(manage_page.status_code, 200)
        m_html = manage_page.data.decode("utf-8")
        self.assertIn("manageLiveFormulaBox", m_html)
        self.assertIn("manageRubberBreakdownBox", m_html)
        self.assertIn("Lineups &amp; Score Progress", m_html)

    def test_06_reset_and_delete_category_with_foreign_keys_enforced(self):
        """
        Reset to Setup and Delete Category succeed with strict FK enforcement enabled
        when teams reference groups and parent/child rubber matches exist.
        """
        from sqlalchemy import event

        self._login_as(self.sa_id, "superadmin")

        def _enable_fk(dbapi_conn, _conn_record):
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA foreign_keys=ON")
            cur.close()

        event.listen(db.engine, "connect", _enable_fk)
        db.session.remove()
        db.engine.dispose()
        try:
            with self.app.app_context():
                cat = Category(
                    tournament_id=self.tournament_id,
                    name="FK Safe Reset League",
                    format="group_stage",
                    has_group_stage=True,
                    max_players_per_team=5,
                    singles_count=1,
                    doubles_count=2,
                    total_games=7,
                    num_groups=2,
                    qualifiers_per_group=2,
                    status="in_progress",
                )
                db.session.add(cat)
                db.session.flush()
                cat_id = cat.id

                grp = Group(category_id=cat_id, name="Group A")
                db.session.add(grp)
                db.session.flush()

                p1 = Player(name="FK Player 1", gender="Male", age_category="Open")
                p2 = Player(name="FK Player 2", gender="Male", age_category="Open")
                db.session.add_all([p1, p2])
                db.session.flush()

                t1 = Participant(
                    tournament_id=self.tournament_id,
                    category_id=cat_id,
                    group_id=grp.id,
                    name="FK Team A",
                    player_id=p1.id,
                    group_wins=1,
                    group_points=12,
                )
                t2 = Participant(
                    tournament_id=self.tournament_id,
                    category_id=cat_id,
                    group_id=grp.id,
                    name="FK Team B",
                    player_id=p2.id,
                    group_losses=1,
                    group_points=9,
                )
                db.session.add_all([t1, t2])
                db.session.flush()

                db.session.add(
                    TeamMember(
                        participant_id=t1.id,
                        player_id=p1.id,
                        role="captain",
                        tier="A",
                        roster_order=1,
                    )
                )

                tie = Match(
                    tournament_id=self.tournament_id,
                    category_id=cat_id,
                    group_id=grp.id,
                    round=1,
                    match_number=1,
                    match_type="group_stage",
                    participant1_id=t1.id,
                    participant2_id=t2.id,
                    status="scheduled",
                )
                db.session.add(tie)
                db.session.flush()

                rubber = Match(
                    tournament_id=self.tournament_id,
                    category_id=cat_id,
                    group_id=grp.id,
                    round=1,
                    match_number=1,
                    parent_match_id=tie.id,
                    match_type="rubber",
                    rubber_number=1,
                    rubber_type="singles",
                    participant1_id=t1.id,
                    participant2_id=t2.id,
                    status="scheduled",
                )
                db.session.add(rubber)
                db.session.commit()

            reset_resp = self.client.post(
                f"/tournaments/{self.slug}/categories/{cat_id}/manage",
                data={
                    "action": "reset_category",
                    "audit_reason": "Format Change / Error",
                    "audit_explanation": "Resetting group stage category after testing draw alignment.",
                },
                follow_redirects=False,
            )
            self.assertEqual(reset_resp.status_code, 302)

            with self.app.app_context():
                refreshed = db.session.get(Category, cat_id)
                self.assertEqual(refreshed.status, "setup")
                self.assertEqual(Match.query.filter_by(category_id=cat_id).count(), 0)
                self.assertEqual(Group.query.filter_by(category_id=cat_id).count(), 0)
                for part in Participant.query.filter_by(category_id=cat_id).all():
                    self.assertIsNone(part.group_id)
                    self.assertEqual(part.group_wins, 0)
                    self.assertEqual(part.group_points, 0)

            manage_after_reset = self.client.get(
                f"/tournaments/{self.slug}/categories/{cat_id}/manage"
            )
            self.assertEqual(manage_after_reset.status_code, 200)
            self.assertNotIn("ForeignKeyViolation", manage_after_reset.data.decode("utf-8"))

            del_resp = self.client.post(
                f"/tournaments/{self.slug}/categories/{cat_id}/delete",
                data={
                    "audit_reason": "Cleanup",
                    "audit_explanation": "Removing temporary FK test category after reset verification.",
                },
                follow_redirects=True,
            )
            self.assertEqual(del_resp.status_code, 200)
            with self.app.app_context():
                self.assertIsNone(db.session.get(Category, cat_id))
        finally:
            event.remove(db.engine, "connect", _enable_fk)
            db.session.remove()
            db.engine.dispose()

    def test_07_assign_player_tiers_and_collect_draft_pool_deduplicate(self):
        """
        Duplicate player tier payloads or legacy duplicate rows cannot inflate total_players
        or calculated teams on the Team Draft board.
        """
        self._login_as(self.sa_id, "superadmin")

        with self.app.app_context():
            cat = Category(
                tournament_id=self.tournament_id,
                name="Tier Dedup League",
                format="group_stage",
                has_group_stage=True,
                max_players_per_team=5,
                singles_count=1,
                doubles_count=2,
                total_games=7,
                num_groups=2,
                qualifiers_per_group=2,
            )
            db.session.add(cat)
            db.session.flush()
            cat_id = cat.id

            players = [
                Player(name=f"Dedup P{i}", gender="Male", age_category="Open") for i in range(1, 11)
            ]
            db.session.add_all(players)
            db.session.flush()
            player_ids = [p.id for p in players]

            for pid in player_ids:
                db.session.add(
                    Participant(
                        tournament_id=self.tournament_id,
                        category_id=cat_id,
                        player_id=pid,
                        name=f"Player {pid}",
                    )
                )

            # Seed pre-existing duplicate rows for player 0
            db.session.add_all(
                [
                    PlayerCategoryTier(category_id=cat_id, player_id=player_ids[0], tier="A"),
                    PlayerCategoryTier(category_id=cat_id, player_id=player_ids[0], tier="B"),
                    PlayerCategoryTier(category_id=cat_id, player_id=player_ids[0], tier="C"),
                ]
            )
            db.session.commit()

        # Draft page must still show 10 unique players (not 12), 2 calculated teams (not 2+extra)
        draft_resp = self.client.get(f"/tournaments/{self.slug}/categories/{cat_id}/draft")
        self.assertEqual(draft_resp.status_code, 200)
        html = draft_resp.data.decode("utf-8")
        self.assertIn("10", html)

        # POST duplicate assignments for the same player -> server deduplicates to 1 row per player
        dup_payload = [
            {"player_id": player_ids[0], "tier": "A", "role": "captain"},
            {"player_id": player_ids[0], "tier": "B", "role": "vice_captain"},
            {"player_id": player_ids[1], "tier": "A", "role": "captain"},
        ]
        save_resp = self.client.post(
            f"/tournaments/{self.slug}/categories/{cat_id}/tiers/assign",
            json={"assignments": dup_payload, "replace_all": True},
        )
        self.assertEqual(save_resp.status_code, 200)

        with self.app.app_context():
            self.assertEqual(PlayerCategoryTier.query.filter_by(category_id=cat_id).count(), 2)
            p0_row = PlayerCategoryTier.query.filter_by(
                category_id=cat_id, player_id=player_ids[0]
            ).one()
            self.assertEqual(p0_row.tier, "B")

    def test_08_p0_validations_incomplete_teams_underfilled_group_and_lineup_reuse(self):
        """P0 guards: reject incomplete teams, duplicate team names, underfilled groups on launch, and lineup player reuse."""
        self._login_as(self.sa_id, "superadmin")

        with self.app.app_context():
            cat = Category(
                tournament_id=self.tournament_id,
                name="P0 Guard Division",
                format="group_stage",
                has_group_stage=True,
                num_groups=2,
                qualifiers_per_group=1,
                max_players_per_team=5,
                singles_count=1,
                doubles_count=2,
                total_games=7,
            )
            db.session.add(cat)
            db.session.flush()
            cat_id = cat.id

            grp_a = Group(category_id=cat_id, name="Group A")
            grp_b = Group(category_id=cat_id, name="Group B")
            db.session.add_all([grp_a, grp_b])
            db.session.flush()

            players = []
            for idx in range(10):
                pl = Player(name=f"P0 Player {idx + 1}", gender="Male", age_category="Open")
                db.session.add(pl)
                db.session.flush()
                players.append(pl.id)
            db.session.commit()

        # 1. Incomplete team (< K=5) rejected
        inc_resp = self.client.post(
            f"/tournaments/{self.slug}/categories/{cat_id}/teams/create-manual",
            json={
                "teams": [
                    {"name": "Team Alpha", "member_ids": players[:4]},
                    {"name": "Team Beta", "member_ids": players[5:10]},
                ]
            },
        )
        self.assertEqual(inc_resp.status_code, 400)
        self.assertIn("incomplete", inc_resp.get_json()["error"].lower())

        # 2. Duplicate team name rejected
        dup_name_resp = self.client.post(
            f"/tournaments/{self.slug}/categories/{cat_id}/teams/create-manual",
            json={
                "teams": [
                    {"name": "Team Alpha", "member_ids": players[:5]},
                    {"name": "team alpha", "member_ids": players[5:10]},
                ]
            },
        )
        self.assertEqual(dup_name_resp.status_code, 400)
        self.assertIn("duplicate team name", dup_name_resp.get_json()["error"].lower())

        # 3. Valid 2 teams -> 1 team in Group A, 1 team in Group B -> Launch blocked (< 2 teams/group)
        ok_resp = self.client.post(
            f"/tournaments/{self.slug}/categories/{cat_id}/teams/create-manual",
            json={
                "teams": [
                    {"name": "Team Alpha", "member_ids": players[:5]},
                    {"name": "Team Beta", "member_ids": players[5:10]},
                ]
            },
        )
        self.assertEqual(ok_resp.status_code, 200)

        launch_resp = self.client.post(
            f"/tournaments/{self.slug}/categories/{cat_id}/groups/timings",
            data={"launch_after_save": "1"},
            follow_redirects=True,
        )
        self.assertEqual(launch_resp.status_code, 200)
        self.assertIn("Every group needs at least 2 teams", launch_resp.data.decode("utf-8"))
        with self.app.app_context():
            self.assertEqual(Category.query.get(cat_id).status, "setup")

        # 4. Lineup player reuse rejected in allot_fixture_lineup
        with self.app.app_context():
            teams = Participant.query.filter_by(category_id=cat_id).order_by(Participant.id).all()
            fixture = Match(
                tournament_id=self.tournament_id,
                category_id=cat_id,
                group_id=teams[0].group_id,
                round=1,
                match_number=1,
                participant1_id=teams[0].id,
                participant2_id=teams[1].id,
                match_type="team_tie",
                status="pending",
            )
            db.session.add(fixture)
            db.session.flush()
            r1 = Match(
                tournament_id=self.tournament_id,
                category_id=cat_id,
                group_id=teams[0].group_id,
                parent_match_id=fixture.id,
                round=1,
                match_number=1,
                rubber_type="singles",
                rubber_number=1,
                status="pending",
            )
            r2 = Match(
                tournament_id=self.tournament_id,
                category_id=cat_id,
                group_id=teams[0].group_id,
                parent_match_id=fixture.id,
                round=1,
                match_number=1,
                rubber_type="doubles_1",
                rubber_number=2,
                status="pending",
            )
            db.session.add_all([r1, r2])
            db.session.commit()
            fixture_id = fixture.id
            r1_id = r1.id

        reuse_resp = self.client.post(
            f"/tournaments/{self.slug}/categories/{cat_id}/fixtures/{fixture_id}/lineup",
            data={
                "r1_p1_player1": players[0],
                "r1_p2_player1": players[5],
                "r2_p1_player1": players[0],  # Reused from Singles!
                "r2_p1_player2": players[1],
                "r2_p2_player1": players[6],
                "r2_p2_player2": players[7],
            },
            follow_redirects=True,
        )
        self.assertEqual(reuse_resp.status_code, 200)
        self.assertIn(
            "cannot play multiple rubbers in the same team tie",
            reuse_resp.data.decode("utf-8"),
        )
        with self.app.app_context():
            self.assertIsNone(Match.query.get(r1_id).p1_player1_id)

    def test_knockout_stage_has_allot_lineup_and_rubber_scoring(self):
        """Verify Group Stage + Knockout team events show Allot Lineup & rubber scoring in Knockout stage."""
        from app.services.format_engine.group_stage.logic import GroupStageFormat

        self._login_as(self.sa_id, "superadmin")
        with self.app.app_context():
            cat = Category(
                tournament_id=self.tournament_id,
                name="GS KO Team Rubbers",
                format="group_stage",
                has_group_stage=True,
                max_players_per_team=5,
                total_games=7,
                num_groups=2,
                qualifiers_per_group=2,
                status="in_progress",
            )
            db.session.add(cat)
            db.session.flush()
            cat_id = cat.id

            g1 = Group(category_id=cat_id, name="Group A")
            g2 = Group(category_id=cat_id, name="Group B")
            db.session.add_all([g1, g2])
            db.session.flush()

            teams = []
            team_players = {}
            for idx, (t_name, grp) in enumerate(
                [("T1", g1), ("T2", g1), ("T3", g2), ("T4", g2)], start=1
            ):
                p = Participant(
                    tournament_id=self.tournament_id,
                    category_id=cat_id,
                    group_id=grp.id,
                    name=t_name,
                    seed=idx,
                )
                db.session.add(p)
                db.session.flush()
                teams.append(p)
                t_pids = []
                for j in range(1, 6):
                    pl = Player(name=f"{t_name}_P{j}", gender="Male")
                    db.session.add(pl)
                    db.session.flush()
                    db.session.add(
                        TeamMember(
                            participant_id=p.id,
                            player_id=pl.id,
                            role="captain" if j == 1 else "member",
                            roster_order=j,
                        )
                    )
                    t_pids.append(pl.id)
                team_players[p.id] = t_pids

            # Minimal completed group matches so calculate_group_standings orders T1>T2, T3>T4
            gm1 = Match(
                tournament_id=self.tournament_id,
                category_id=cat_id,
                group_id=g1.id,
                round=1,
                match_number=1,
                match_type="group_stage",
                participant1_id=teams[0].id,
                participant2_id=teams[1].id,
                winner_id=teams[0].id,
                score1="2",
                score2="1",
                status="completed",
            )
            gm2 = Match(
                tournament_id=self.tournament_id,
                category_id=cat_id,
                group_id=g2.id,
                round=1,
                match_number=1,
                match_type="group_stage",
                participant1_id=teams[2].id,
                participant2_id=teams[3].id,
                winner_id=teams[2].id,
                score1="2",
                score2="1",
                status="completed",
            )
            db.session.add_all([gm1, gm2])
            db.session.commit()

            ko_matches = GroupStageFormat.generate_knockout_from_groups(cat)
            for km in ko_matches:
                sub_list = km.pop("sub_matches", [])
                parent = Match(**km, tournament_id=self.tournament_id)
                db.session.add(parent)
                db.session.flush()
                for sm in sub_list:
                    sm["parent_match_id"] = parent.id
                    db.session.add(Match(**sm, tournament_id=self.tournament_id))
            db.session.commit()

            sf1 = Match.query.filter_by(
                category_id=cat_id, match_type="knockout", round=1, match_number=1, parent_match_id=None
            ).first()
            sf2 = Match.query.filter_by(
                category_id=cat_id, match_type="knockout", round=1, match_number=2, parent_match_id=None
            ).first()
            final_m = Match.query.filter_by(
                category_id=cat_id, match_type="knockout", round=2, match_number=1, parent_match_id=None
            ).first()
            sf1_id, sf2_id, final_id = sf1.id, sf2.id, final_m.id
            sf1_p1, sf1_p2 = sf1.participant1_id, sf1.participant2_id
            sf1_rubbers = sorted(sf1.sub_matches, key=lambda r: r.rubber_number)
            sf1_r_ids = [r.id for r in sf1_rubbers]
            sf2_rubbers = sorted(sf2.sub_matches, key=lambda r: r.rubber_number)
            sf2_r_ids = [r.id for r in sf2_rubbers]

        # GET knockout tab shows Knockout Ties with Allot Lineup button & rubbers lookup
        resp = self.client.get(f"/tournaments/{self.slug}/categories/{cat_id}?tab=knockout")
        self.assertEqual(resp.status_code, 200)
        html = resp.data.decode("utf-8")
        self.assertIn("Knockout Ties — Lineups &amp; Score Progress", html)
        self.assertIn(f'id="fixture-{sf1_id}"', html)
        self.assertIn(f'id="btn-allot-lineup-{sf1_id}"', html)
        self.assertIn(f'id="btn-direct-tie-score-{sf1_id}"', html)
        self.assertIn("T1 - T1_P1", html)
        self.assertIn(f"{sf1_id}: [", html)

        # Allot lineup on SF1 knockout tie
        p1_list = team_players[sf1_p1]
        p2_list = team_players[sf1_p2]
        allot_resp = self.client.post(
            f"/tournaments/{self.slug}/categories/{cat_id}/fixtures/{sf1_id}/lineup",
            data={
                "r1_p1_player1": p1_list[0],
                "r1_p2_player1": p2_list[0],
                "r2_p1_player1": p1_list[1],
                "r2_p1_player2": p1_list[2],
                "r2_p2_player1": p2_list[1],
                "r2_p2_player2": p2_list[2],
                "r3_p1_player1": p1_list[3],
                "r3_p1_player2": p1_list[4],
                "r3_p2_player1": p2_list[3],
                "r3_p2_player2": p2_list[4],
            },
            follow_redirects=False,
        )
        self.assertEqual(allot_resp.status_code, 302)
        self.assertIn("tab=knockout", allot_resp.headers["Location"])
        self.assertIn(f"#fixture-{sf1_id}", allot_resp.headers["Location"])

        with self.app.app_context():
            r1 = Match.query.get(sf1_r_ids[0])
            self.assertEqual(r1.p1_player1_id, p1_list[0])
            self.assertEqual(r1.p2_player1_id, p2_list[0])

            # Complete SF1 rubbers (2-0 clinch) and SF2 rubbers to advance both winners to Final
            sf1_obj = Match.query.get(sf1_id)
            sf2_obj = Match.query.get(sf2_id)
            for idx, r_id in enumerate(sf1_r_ids[:2]):
                rm = Match.query.get(r_id)
                rm.score1 = "7-0"
                rm.score2 = "0"
                rm.winner_id = sf1_obj.participant1_id
                rm.status = "completed"
                GroupStageFormat.advance_match(rm, Category.query.get(cat_id), rm.winner_id)

            for idx, r_id in enumerate(sf2_r_ids[:2]):
                rm = Match.query.get(r_id)
                rm.score1 = "7-0"
                rm.score2 = "0"
                rm.winner_id = sf2_obj.participant1_id
                rm.status = "completed"
                GroupStageFormat.advance_match(rm, Category.query.get(cat_id), rm.winner_id)

            final_obj = Match.query.get(final_id)
            self.assertIsNotNone(final_obj.participant1_id)
            self.assertIsNotNone(final_obj.participant2_id)
            self.assertEqual(len(final_obj.sub_matches), 3)

        # Final tie should also appear with Allot Lineup button
        resp_final = self.client.get(f"/tournaments/{self.slug}/categories/{cat_id}?tab=knockout")
        self.assertEqual(resp_final.status_code, 200)
        final_html = resp_final.data.decode("utf-8")
        self.assertIn(f'id="btn-allot-lineup-{final_id}"', final_html)
        self.assertIn(f'id="btn-direct-tie-score-{final_id}"', final_html)
        self.assertIn(f"{final_id}: [", final_html)

        # Directly enter tie score on Final knockout tie
        with self.app.app_context():
            f_obj = Match.query.get(final_id)
            f_p1 = f_obj.participant1_id
        dts_resp = self.client.post(
            f"/tournaments/{self.slug}/categories/{cat_id}/fixtures/{final_id}/direct_tie_score",
            data={"score1": "12", "score2": "9", "winner_id": f_p1, "outcome_type": "normal"},
            follow_redirects=False,
        )
        self.assertEqual(dts_resp.status_code, 302)
        self.assertIn("tab=knockout", dts_resp.headers["Location"])
        self.assertIn(f"#fixture-{final_id}", dts_resp.headers["Location"])
        with self.app.app_context():
            f_updated = Match.query.get(final_id)
            self.assertEqual(f_updated.score1, "12")
            self.assertEqual(f_updated.score2, "9")
            self.assertEqual(f_updated.winner_id, f_p1)
            self.assertEqual(f_updated.status, "completed")
