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
        self.assertIn("1C. Team Swaps &amp; Group Timings", manage_html)
        self.assertIn("minmax(min(100%, 280px), 1fr)", manage_html)

        draft_resp = self.client.get(f"/tournaments/{self.slug}/categories/{cat_id}/draft")
        self.assertEqual(draft_resp.status_code, 200)
        draft_html = draft_resp.data.decode("utf-8")
        self.assertIn("2A. Player Roster by Tiers", draft_html)
        self.assertIn("2B. Team Formation (Chits / Auto-Fill)", draft_html)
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
        self.assertEqual(manage_html.count("heer@example.com"), 1)
        self.assertIn("GIRLS UNDER 12 with SERVE - Knock Out", manage_html)
        self.assertIn(
            "UNDER 12 FEEDING POINT (FULL COURT) - Girls and Boys Mix - Round Robin",
            manage_html,
        )
