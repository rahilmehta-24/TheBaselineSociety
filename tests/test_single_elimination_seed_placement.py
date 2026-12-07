"""Comprehensive Test Suite for Standard Tennis Single-Elimination Seed Placement Rules."""

import json
import os
import tempfile
import unittest
from datetime import date

from app import create_app
from app.domain.models import AuditLog, Category, Match, Participant, Tournament, User, db
from app.services.format_engine.doubles_elimination.logic import DoublesEliminationFormat
from app.services.format_engine.single_elimination.logic import (
    DrawValidationError,
    allocate_byes,
    build_seed_position_groups,
    generate_draw_plan,
    validate_draw_plan,
)


class SingleEliminationSeedPlacementTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.db_fd, cls.db_path = tempfile.mkstemp(suffix=".db")
        os.close(cls.db_fd)

        class TestConfig:
            TESTING = True
            SECRET_KEY = "test-secret-key"
            JWT_SECRET_KEY = "jwt-test-secret"
            SQLALCHEMY_DATABASE_URI = f"sqlite:///{cls.db_path}"
            SQLALCHEMY_TRACK_MODIFICATIONS = False
            WTF_CSRF_ENABLED = False
            UPLOAD_FOLDER = tempfile.mkdtemp()

        cls.app = create_app(TestConfig)
        cls.app_context = cls.app.app_context()
        cls.app_context.push()
        db.create_all()

        cls.admin = User(username="seed_admin", email="seed_admin@test.com", role="admin")
        cls.admin.set_password("pass123")
        db.session.add(cls.admin)
        db.session.commit()

    @classmethod
    def tearDownClass(cls):
        db.session.remove()
        db.drop_all()
        cls.app_context.pop()
        if os.path.exists(cls.db_path):
            os.remove(cls.db_path)

    def _make_players(self, count: int, seed_count: int = 0, prefix: str = "P"):
        t = Tournament(
            name=f"Seed Test {prefix}",
            url_slug=f"seed-test-{prefix.lower()}-{count}-{seed_count}",
            user_id=self.admin.id,
            start_date=date(2026, 8, 1),
            end_date=date(2026, 8, 3),
            num_courts=4,
        )
        db.session.add(t)
        db.session.flush()
        cat = Category(tournament_id=t.id, name="Open Singles", format="single_elimination")
        db.session.add(cat)
        db.session.flush()
        players = []
        for i in range(1, count + 1):
            p = Participant(
                tournament_id=t.id,
                category_id=cat.id,
                name=f"{prefix} Player {i}",
                manual_seed=i if i <= seed_count else None,
            )
            db.session.add(p)
            players.append(p)
        db.session.commit()
        return t, cat, players

    def test_01_all_draw_sizes_seed_position_tables(self):
        expected = {
            8: [(1, [1]), (2, [8]), (3, [4, 5])],
            16: [(1, [1]), (2, [16]), (3, [8, 9])],
            32: [(1, [1]), (2, [32]), (3, [16, 17]), (5, [8, 9, 24, 25])],
            64: [
                (1, [1]),
                (2, [64]),
                (3, [32, 33]),
                (5, [16, 17, 48, 49]),
                (9, [8, 9, 24, 25, 40, 41, 56, 57]),
            ],
            128: [
                (1, [1]),
                (2, [128]),
                (3, [64, 65]),
                (5, [32, 33, 96, 97]),
                (9, [16, 17, 48, 49, 80, 81, 112, 113]),
            ],
        }
        for size, checks in expected.items():
            groups = build_seed_position_groups(size)
            for first_seed, expected_pos in checks:
                grp = next(g for g in groups if first_seed in g["seeds"])
                self.assertEqual(
                    grp["positions"], expected_pos, f"Mismatch for {size}-draw seed {first_seed}"
                )

    def test_02_16_draw_with_4_seeds_exact_placement_and_randomization(self):
        _, _, players = self._make_players(16, seed_count=4, prefix="D16")
        seen_s3 = set()
        for idx in range(15):
            plan = generate_draw_plan(players, draw_size=16, seed_count=4, rng_seed=f"R16-{idx}")
            by_seed = {s["seed"]: s["position"] for s in plan["seed_assignments"]}
            self.assertEqual(by_seed[1], 1)
            self.assertEqual(by_seed[2], 16)
            self.assertEqual({by_seed[3], by_seed[4]}, {8, 9})
            seen_s3.add(by_seed[3])
            # All 16 players present exactly once
            placed = [p.id for p in plan["slots"].values() if p is not None]
            self.assertEqual(len(placed), 16)
            self.assertEqual(len(set(placed)), 16)
        self.assertEqual(seen_s3, {8, 9})

    def test_03_all_five_draw_sizes_end_to_end(self):
        configs = [(8, 4), (16, 4), (32, 8), (64, 16), (128, 16)]
        for size, s_cnt in configs:
            _, _, players = self._make_players(size, seed_count=s_cnt, prefix=f"S{size}")
            plan = generate_draw_plan(
                players, draw_size=size, seed_count=s_cnt, rng_seed=f"SEED-{size}"
            )
            self.assertEqual(plan["draw_size"], size)
            self.assertEqual(len(plan["bye_positions"]), 0)
            self.assertEqual(len([m for m in plan["matches"] if m["round"] == 1]), size // 2)
            by_seed = {s["seed"]: s["position"] for s in plan["seed_assignments"]}
            self.assertEqual(by_seed[1], 1)
            self.assertEqual(by_seed[2], size)

    def test_04_reproducible_rng_seed(self):
        _, _, players = self._make_players(32, seed_count=8, prefix="REP")
        p1 = generate_draw_plan(players, draw_size=32, seed_count=8, rng_seed="FIXED-XYZ")
        p2 = generate_draw_plan(players, draw_size=32, seed_count=8, rng_seed="FIXED-XYZ")
        self.assertEqual(
            [(pos, p.id if p else None) for pos, p in sorted(p1["slots"].items())],
            [(pos, p.id if p else None) for pos, p in sorted(p2["slots"].items())],
        )

    def test_05_independent_bye_allocation_and_r2_advancement(self):
        # 6 players in 8-draw -> 2 byes -> Seed 1 (pos 1) gets pos 2, Seed 2 (pos 8) gets pos 7
        byes = allocate_byes(8, 6, {1, 8, 4, 5}, {1: 1, 2: 8, 3: 4, 4: 5})
        self.assertEqual(byes, [2, 7])

        # 27 players in 32-draw -> 5 byes -> Seeds 1..5 receive byes, auto-advance to R2
        _, _, players = self._make_players(27, seed_count=8, prefix="BYE27")
        plan = generate_draw_plan(players, draw_size=32, seed_count=8, rng_seed="BYE-TEST")
        self.assertEqual(len(plan["bye_positions"]), 5)
        r1_byes = [m for m in plan["matches"] if m["round"] == 1 and m["is_bye"]]
        self.assertEqual(len(r1_byes), 5)
        self.assertTrue(
            all(m["status"] == "completed" and m["winner_id"] is not None for m in r1_byes)
        )
        r2_prefilled = sum(
            (1 if m["participant1_id"] else 0) + (1 if m["participant2_id"] else 0)
            for m in plan["matches"]
            if m["round"] == 2
        )
        self.assertEqual(r2_prefilled, 5)

    def test_06_validation_rejects_invalid_configs(self):
        _, _, players = self._make_players(10, seed_count=2, prefix="VAL")
        with self.assertRaises(DrawValidationError):
            generate_draw_plan(players, draw_size=12)  # invalid draw size
        with self.assertRaises(DrawValidationError):
            generate_draw_plan(players, draw_size=8)  # insufficient positions for 10 players
        with self.assertRaises(DrawValidationError):
            generate_draw_plan(players, draw_size=16, seed_count=1)  # seed #2 exceeds seed_count=1

        # Validate wrong seed position detection
        plan = generate_draw_plan(players, draw_size=16, seed_count=2, rng_seed="VAL-OK")
        errs = validate_draw_plan(
            participants=players,
            draw_size=16,
            seed_count=2,
            slots=plan["slots"],
            seed_to_position={1: 3, 2: 16},  # Seed 1 in pos 3 invalid
            bye_positions=plan["bye_positions"],
            matches=plan["matches"],
        )
        self.assertTrue(any("invalid position" in e.lower() for e in errs))

    def test_07_doubles_elimination_reuses_engine(self):
        _, cat, players = self._make_players(14, seed_count=4, prefix="DBL")
        cat.format = "doubles_elimination"
        matches = DoublesEliminationFormat.generate(
            cat, players, draw_size=16, seed_count=4, rng_seed="DBL-16"
        )
        self.assertEqual(len([m for m in matches if m["round"] == 1]), 8)
        self.assertEqual(len([m for m in matches if m["round"] == 1 and m["is_bye"]]), 2)

    def test_08_controller_publish_lock_and_authorized_redraw_audit(self):
        t, cat, players = self._make_players(13, seed_count=4, prefix="CTRL")
        with self.app.test_client() as client:
            with client.session_transaction() as sess:
                sess["user_id"] = self.admin.id
                sess["_fresh"] = True

            # Initial draft regeneration succeeds without reason
            r1 = client.post(
                f"/tournaments/{t.url_slug}/categories/{cat.id}/regenerate-draw",
                data={"draw_size": "16", "seed_count": "4", "rng_seed": "CTRL-SEED-1"},
                follow_redirects=True,
            )
            self.assertEqual(r1.status_code, 200)
            self.assertEqual(Match.query.filter_by(category_id=cat.id, round=1).count(), 8)

            # Publish draw -> locks it
            pub = client.post(
                f"/tournaments/{t.url_slug}/categories/{cat.id}/toggle-publish",
                follow_redirects=True,
            )
            self.assertEqual(pub.status_code, 200)
            db.session.refresh(cat)
            self.assertTrue(cat.draw_published)

            # Attempt redraw WITHOUT confirm_redraw & reason -> blocked, original matches preserved
            before_ids = [
                m.participant1_id
                for m in Match.query.filter_by(category_id=cat.id, round=1)
                .order_by(Match.match_number)
                .all()
            ]
            blk = client.post(
                f"/tournaments/{t.url_slug}/categories/{cat.id}/regenerate-draw",
                data={"draw_size": "16", "seed_count": "4", "rng_seed": "CTRL-SEED-2"},
                follow_redirects=True,
            )
            self.assertIn("Published draws are locked", blk.get_data(as_text=True))
            after_ids = [
                m.participant1_id
                for m in Match.query.filter_by(category_id=cat.id, round=1)
                .order_by(Match.match_number)
                .all()
            ]
            self.assertEqual(before_ids, after_ids)

            # Authorized redraw WITH confirm_redraw & reason -> succeeds and logs AuditLog
            ok = client.post(
                f"/tournaments/{t.url_slug}/categories/{cat.id}/regenerate-draw",
                data={
                    "draw_size": "16",
                    "seed_count": "4",
                    "rng_seed": "CTRL-SEED-2",
                    "confirm_redraw": "1",
                    "redraw_reason": "Seed #4 withdrew prior to Round 1",
                },
                follow_redirects=True,
            )
            self.assertEqual(ok.status_code, 200)
            audit = (
                AuditLog.query.filter_by(
                    action_type="SINGLE_ELIM_DRAW_REGENERATED", target_id=cat.id
                )
                .order_by(AuditLog.id.desc())
                .first()
            )
            self.assertIsNotNone(audit)
            self.assertEqual(audit.reason, "Seed #4 withdrew prior to Round 1")
            details = json.loads(audit.details)
            self.assertEqual(details["draw_size"], 16)
            self.assertEqual(details["rng_seed"], "CTRL-SEED-2")
            self.assertEqual(len(details["bye_positions"]), 3)

    def test_09_bracket_view_highlights_only_seeded_players(self):
        t, cat, players = self._make_players(8, seed_count=2, prefix="UI")
        with self.app.test_client() as client:
            with client.session_transaction() as sess:
                sess["user_id"] = self.admin.id
                sess["_fresh"] = True
            client.post(
                f"/tournaments/{t.url_slug}/categories/{cat.id}/regenerate-draw",
                data={"draw_size": "8", "seed_count": "2", "rng_seed": "UI-SEED"},
                follow_redirects=True,
            )
            resp = client.get(f"/tournaments/{t.url_slug}/categories/{cat.id}")
            self.assertEqual(resp.status_code, 200)
            html = resp.get_data(as_text=True)
            self.assertIn("tennis-player-seed seed-top2", html)
            self.assertNotIn(">#8<", html)

    def test_10_single_elim_doubles_partner_checkbox_and_singular_pairing_flow(self):
        t = Tournament(
            name="Doubles Partner Flow",
            url_slug="doubles-partner-flow",
            user_id=self.admin.id,
            start_date=date(2026, 8, 10),
            end_date=date(2026, 8, 12),
            num_courts=2,
            is_published=True,
            registration_status="OPEN",
        )
        db.session.add(t)
        db.session.commit()

        with self.app.test_client() as client:
            with client.session_transaction() as sess:
                sess["user_id"] = self.admin.id
                sess["_fresh"] = True

            # 1. Create Single Elimination Doubles with require_partner_on_registration UNCHECKED
            create_resp = client.post(
                f"/tournaments/{t.url_slug}/categories/new",
                data={
                    "name": "Men's Doubles",
                    "age_category": "Open",
                    "format": "single_elimination",
                    "sub_format": "doubles",
                    "scoring_format": "games",
                    "num_sets": "3",
                    "games_per_set": "6",
                },
                follow_redirects=True,
            )
            self.assertEqual(create_resp.status_code, 200)
            cat_dbl = Category.query.filter_by(tournament_id=t.id, name="Men's Doubles").first()
            self.assertIsNotNone(cat_dbl)
            self.assertFalse(cat_dbl.require_partner_on_registration)
            self.assertFalse(cat_dbl.requires_partner_registration)

            # Register 8 singular entries directly and verify draw is blocked while unpaired
            p_names = ["Rohan", "Kabir", "Aarav", "Vikram", "Pranav", "Nikhil", "Ayaan", "Raghav"]
            singles_entries = []
            for nm in p_names:
                p = Participant(tournament_id=t.id, category_id=cat_dbl.id, name=nm)
                db.session.add(p)
                singles_entries.append(p)
            db.session.commit()

            blk = client.post(
                f"/tournaments/{t.url_slug}/categories/{cat_dbl.id}/regenerate-draw",
                data={"draw_size": "8"},
                follow_redirects=True,
            )
            self.assertIn("unpaired singular player", blk.get_data(as_text=True))
            self.assertEqual(Match.query.filter_by(category_id=cat_dbl.id).count(), 0)

            # Admin pairs first 2 players, then auto-pairs remaining 6 -> 4 pairs
            pair1 = client.post(
                f"/tournaments/{t.url_slug}/categories/{cat_dbl.id}/doubles-pair",
                data={
                    "action": "pair_selected",
                    "participant_ids": [str(singles_entries[0].id), str(singles_entries[1].id)],
                },
                follow_redirects=True,
            )
            self.assertEqual(pair1.status_code, 200)
            pair2 = client.post(
                f"/tournaments/{t.url_slug}/categories/{cat_dbl.id}/doubles-pair",
                data={"action": "auto_pair"},
                follow_redirects=True,
            )
            self.assertEqual(pair2.status_code, 200)
            self.assertEqual(Participant.query.filter_by(category_id=cat_dbl.id).count(), 4)

            # Now draw generation succeeds!
            ok = client.post(
                f"/tournaments/{t.url_slug}/categories/{cat_dbl.id}/regenerate-draw",
                data={"draw_size": "8"},
                follow_redirects=True,
            )
            self.assertEqual(ok.status_code, 200)
            self.assertGreater(Match.query.filter_by(category_id=cat_dbl.id).count(), 0)

            # Public registration page reflects singular entry mode (data-require-partner="false")
            reg_page = client.get(f"/tournaments/{t.url_slug}/register")
            self.assertEqual(reg_page.status_code, 200)
            self.assertIn('data-require-partner="false"', reg_page.get_data(as_text=True))

            # Category with require_partner_on_registration CHECKED rejects singular registration
            cat_req = Category(
                tournament_id=t.id,
                name="Mixed Doubles",
                format="single_elimination",
                require_partner_on_registration=True,
            )
            db.session.add(cat_req)
            db.session.commit()
            self.assertTrue(cat_req.requires_partner_registration)

            reg_fail = client.post(
                f"/tournaments/{t.url_slug}/register",
                data={
                    "guest_name": "Solo Player",
                    "guest_age": "24",
                    "guest_mobile": "9876543210",
                    "guest_gender": "Male",
                    "category_id": str(cat_req.id),
                },
                follow_redirects=True,
            )
            self.assertIn("Partner", reg_fail.get_data(as_text=True))
