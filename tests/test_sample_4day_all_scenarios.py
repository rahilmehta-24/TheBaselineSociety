"""Tests for the 4-day all-categories sample tournament seed script."""

import unittest
from datetime import date, timedelta

from app import create_app
from app.domain.models import Category, Match, db
from scripts.create_4day_all_scenarios_tournament import seed_4day_all_scenarios_tournament


class Sample4DayTournamentTestCase(unittest.TestCase):
    def setUp(self):
        class TestConfig:
            TESTING = True
            SQLALCHEMY_DATABASE_URI = "sqlite:///:memory:"
            SQLALCHEMY_TRACK_MODIFICATIONS = False
            SECRET_KEY = "test-secret"
            WTF_CSRF_ENABLED = False

        self.app = create_app(TestConfig)
        with self.app.app_context():
            db.create_all()

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.drop_all()

    def test_4day_all_categories_schedule_is_feasible_and_honors_all_constraints(self):
        start_d = date.today() + timedelta(days=7)
        finale_d = start_d + timedelta(days=3)

        with self.app.app_context():
            summary = seed_4day_all_scenarios_tournament(start_d=start_d)
            self.assertTrue(summary["feasible"], msg=summary["hard_failures"])
            self.assertGreater(summary["scheduled"], 0)
            self.assertEqual(len(summary["categories"]), 6)

            # 1. Men's Open Singles Final is on Day 4 (finale_d)
            cat_ms = Category.query.filter_by(name="Men's Open Singles").one()
            ms_final = (
                Match.query.filter_by(category_id=cat_ms.id, match_type="knockout")
                .order_by(Match.round.desc())
                .first()
            )
            self.assertEqual(ms_final.scheduled_date, finale_d)

            # 2. Women's Singles (Day 1..2) stays strictly within Dec 24..25
            cat_ws = Category.query.filter_by(name="Women's Singles").one()
            ws_matches = Match.query.filter_by(category_id=cat_ws.id).all()
            self.assertTrue(
                all(start_d <= m.scheduled_date <= start_d + timedelta(days=1) for m in ws_matches)
            )

            # 3. Boys U-18 (Day 3..4) stays strictly within Dec 26..27
            cat_jr = Category.query.filter_by(name="Boys U-18 Singles").one()
            jr_matches = Match.query.filter_by(category_id=cat_jr.id).all()
            self.assertTrue(
                all(start_d + timedelta(days=2) <= m.scheduled_date <= finale_d for m in jr_matches)
            )

            # 4. Team League (45 players -> 9 teams -> 9 completed group ties + 7 knockout ties, Final on Day 4)
            cat_tl = Category.query.filter_by(name="Team League Trophy").one()
            self.assertEqual(cat_tl.player_count, 45)
            group_ties = Match.query.filter_by(
                category_id=cat_tl.id, parent_match_id=None, match_type="group_stage"
            ).all()
            self.assertEqual(len(group_ties), 9)
            self.assertTrue(all(t.status == "completed" for t in group_ties))
            ko_ties = (
                Match.query.filter_by(
                    category_id=cat_tl.id, parent_match_id=None, match_type="knockout"
                )
                .order_by(Match.round, Match.match_number)
                .all()
            )
            self.assertEqual(len(ko_ties), 7)
            self.assertEqual(ko_ties[-1].scheduled_date, finale_d)
            for tie in group_ties + ko_ties:
                rubbers = Match.query.filter_by(parent_match_id=tie.id).all()
                if tie.round == 1:
                    self.assertEqual(len(rubbers), 3)
                if rubbers:
                    self.assertEqual(len({rb.scheduled_time for rb in rubbers}), 1)
