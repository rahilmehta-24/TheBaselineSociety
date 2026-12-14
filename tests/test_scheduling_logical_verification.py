"""Logical verification tests for scheduling fixes, dynamic recovery, team modes, and concurrency."""

import json
import unittest
from datetime import date, datetime

from app import create_app
from app.domain.models import Category, Match, Participant, Player, Tournament, User, db
from app.services.scheduling.engine import (
    auto_schedule_tournament,
    reassign_match_court,
    shift_unplayable_to_next_day,
)
from app.services.scheduling.feasibility import simulate_duration_sweep
from app.services.scheduling.recovery import calculate_player_recovery


class SchedulingLogicalVerificationTestCase(unittest.TestCase):
    def setUp(self):
        class TestConfig:
            TESTING = True
            SQLALCHEMY_DATABASE_URI = "sqlite:///:memory:"
            SQLALCHEMY_TRACK_MODIFICATIONS = False
            SECRET_KEY = "test-secret"
            WTF_CSRF_ENABLED = False

        self.app = create_app(TestConfig)
        self.client = self.app.test_client()
        with self.app.app_context():
            db.create_all()
            u = User(username="sched_admin", email="sched_admin@test.local", role="superadmin")
            u.set_password("pw")
            db.session.add(u)
            db.session.commit()
            self.admin_id = u.id

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.drop_all()

    def _login_admin(self):
        with self.client.session_transaction() as sess:
            sess["user_id"] = self.admin_id
            sess["_fresh"] = True

    def test_01_team_tie_two_courts_simultaneous_rubbers_and_team_non_overlap(self):
        """3 rubbers on 2 courts share sim_start in simultaneous_preferred, and unallotted ties of same team never overlap."""
        with self.app.app_context():
            t = Tournament(
                name="2C Simultaneous",
                url_slug="2c-sim",
                start_date=date(2026, 7, 1),
                end_date=date(2026, 7, 1),
                num_courts=2,
                court_names="C1,C2",
                court_operating_start="09:00",
                court_operating_end="18:00",
                avg_match_duration=45,
            )
            db.session.add(t)
            db.session.flush()
            c = Category(
                tournament_id=t.id,
                name="Team League",
                format="group_stage",
                has_group_stage=True,
                team_scheduling_mode="simultaneous_preferred",
            )
            db.session.add(c)
            db.session.flush()
            t1 = Participant(tournament_id=t.id, category_id=c.id, name="Team 1")
            t2 = Participant(tournament_id=t.id, category_id=c.id, name="Team 2")
            t3 = Participant(tournament_id=t.id, category_id=c.id, name="Team 3")
            db.session.add_all([t1, t2, t3])
            db.session.flush()

            # Two ties involving Team 1 with unallotted lineups
            p_a = Match(
                tournament_id=t.id,
                category_id=c.id,
                round=1,
                match_number=1,
                participant1_id=t1.id,
                participant2_id=t2.id,
                match_type="group_stage",
            )
            p_b = Match(
                tournament_id=t.id,
                category_id=c.id,
                round=1,
                match_number=2,
                participant1_id=t1.id,
                participant2_id=t3.id,
                match_type="group_stage",
            )
            db.session.add_all([p_a, p_b])
            db.session.flush()
            rbs_a = [
                Match(
                    tournament_id=t.id,
                    category_id=c.id,
                    parent_match_id=p_a.id,
                    round=1,
                    match_number=i,
                    rubber_number=i,
                    match_type="rubber",
                )
                for i in (1, 2, 3)
            ]
            rbs_b = [
                Match(
                    tournament_id=t.id,
                    category_id=c.id,
                    parent_match_id=p_b.id,
                    round=1,
                    match_number=i,
                    rubber_number=i,
                    match_type="rubber",
                )
                for i in (1, 2, 3)
            ]
            db.session.add_all(rbs_a + rbs_b)
            db.session.commit()

            auto_schedule_tournament(t.id)
            db.session.refresh(p_a)
            db.session.refresh(p_b)
            for rb in rbs_a:
                db.session.refresh(rb)
            for rb in rbs_b:
                db.session.refresh(rb)

            # All 3 rubbers of Tie A start at 09:00
            self.assertEqual({rb.scheduled_time for rb in rbs_a}, {datetime(2026, 7, 1, 9, 0)})
            # Tie B involving Team 1 cannot overlap Tie A
            self.assertGreaterEqual(p_b.scheduled_time, p_a.scheduled_end_time)
            self.assertEqual(len({rb.scheduled_time for rb in rbs_b}), 1)

    def test_02_strict_boundaries_no_midnight_overflow_and_skip_tbd(self):
        """strict_boundaries leaves impossible matches unscheduled with reason; skip_tbd keeps TBD knockout unscheduled."""
        with self.app.app_context():
            t = Tournament(
                name="Strict T",
                url_slug="strict-t",
                start_date=date(2026, 8, 1),
                end_date=date(2026, 8, 2),
                num_courts=1,
                court_names="C1",
                court_operating_start="09:00",
                court_operating_end="11:00",
                avg_match_duration=60,
            )
            db.session.add(t)
            db.session.flush()
            c = Category(
                tournament_id=t.id,
                name="Tight",
                format="single_elimination",
                start_date=date(2026, 8, 1),
                end_date=date(2026, 8, 1),
                avg_match_duration=60,
            )
            db.session.add(c)
            db.session.flush()
            p1 = Participant(tournament_id=t.id, category_id=c.id, name="P1")
            p2 = Participant(tournament_id=t.id, category_id=c.id, name="P2")
            p3 = Participant(tournament_id=t.id, category_id=c.id, name="P3")
            p4 = Participant(tournament_id=t.id, category_id=c.id, name="P4")
            p5 = Participant(tournament_id=t.id, category_id=c.id, name="P5")
            p6 = Participant(tournament_id=t.id, category_id=c.id, name="P6")
            db.session.add_all([p1, p2, p3, p4, p5, p6])
            db.session.flush()

            m1 = Match(
                tournament_id=t.id,
                category_id=c.id,
                round=1,
                match_number=1,
                participant1_id=p1.id,
                participant2_id=p2.id,
                match_type="knockout",
            )
            m2 = Match(
                tournament_id=t.id,
                category_id=c.id,
                round=1,
                match_number=2,
                participant1_id=p3.id,
                participant2_id=p4.id,
                match_type="knockout",
            )
            m3 = Match(
                tournament_id=t.id,
                category_id=c.id,
                round=1,
                match_number=3,
                participant1_id=p5.id,
                participant2_id=p6.id,
                match_type="knockout",
            )
            m_tbd = Match(
                tournament_id=t.id,
                category_id=c.id,
                round=2,
                match_number=1,
                participant1_id=None,
                participant2_id=None,
                match_type="knockout",
            )
            db.session.add_all([m1, m2, m3, m_tbd])
            db.session.commit()

            res = auto_schedule_tournament(t.id, strict_boundaries=True, skip_tbd=True)
            db.session.refresh(m1)
            db.session.refresh(m2)
            db.session.refresh(m3)
            db.session.refresh(m_tbd)

            # 2h window with 60m + 6m buffer -> only 1 match fits; m2/m3 stay unscheduled; m_tbd skipped
            self.assertEqual(res["scheduled"], 1)
            self.assertIsNotNone(m1.scheduled_time)
            self.assertIsNone(m2.scheduled_time)
            self.assertIsNotNone(m2.unscheduled_reason)
            self.assertIsNone(m_tbd.scheduled_time)
            self.assertIn("Awaiting confirmed participants", m_tbd.unscheduled_reason)

            # allow_extend=False must not extend tournament.end_date
            shifted = shift_unplayable_to_next_day(t.id, date(2026, 8, 2), allow_extend=False)
            self.assertEqual(shifted, 0)
            self.assertEqual(Tournament.query.get(t.id).end_date, date(2026, 8, 2))

    def test_03_simulate_duration_sweep_does_not_mutate_db(self):
        """simulate_duration_sweep must roll back and leave existing match schedules untouched."""
        with self.app.app_context():
            t = Tournament(
                name="Dry Run T",
                url_slug="dry-run-t",
                start_date=date(2026, 8, 10),
                end_date=date(2026, 8, 10),
                num_courts=1,
                court_names="C1",
            )
            db.session.add(t)
            db.session.flush()
            c = Category(tournament_id=t.id, name="Singles", format="single_elimination")
            db.session.add(c)
            db.session.flush()
            p1 = Participant(tournament_id=t.id, category_id=c.id, name="A")
            p2 = Participant(tournament_id=t.id, category_id=c.id, name="B")
            db.session.add_all([p1, p2])
            db.session.flush()
            m = Match(
                tournament_id=t.id,
                category_id=c.id,
                round=1,
                match_number=1,
                participant1_id=p1.id,
                participant2_id=p2.id,
            )
            db.session.add(m)
            db.session.commit()

            sweep = simulate_duration_sweep(t.id, durations=(30, 60))
            self.assertEqual(len(sweep), 2)
            db.session.refresh(m)
            self.assertIsNone(m.scheduled_time)

    def test_04_dynamic_recovery_workload_and_schedule_match_validation(self):
        """Dynamic recovery distinguishes 30m vs 120m workloads; schedule_match rejects conflicts & stale versions."""
        rec_short = calculate_player_recovery(
            1,
            [
                {
                    "actual_start_time": datetime(2026, 9, 1, 10, 30),
                    "actual_end_time": datetime(2026, 9, 1, 11, 0),
                    "format": "singles",
                }
            ],
            {"match_stage": "round_1"},
            {
                "base_rest_minutes": 15,
                "high_duration_minutes": 90,
                "high_workload_rest_minutes": 45,
            },
        )
        rec_long = calculate_player_recovery(
            2,
            [
                {
                    "actual_start_time": datetime(2026, 9, 1, 9, 0),
                    "actual_end_time": datetime(2026, 9, 1, 11, 0),
                    "format": "singles",
                }
            ],
            {"match_stage": "round_1"},
            {
                "base_rest_minutes": 15,
                "high_duration_minutes": 90,
                "high_workload_rest_minutes": 45,
            },
        )
        self.assertEqual(rec_short["calculated_rest_minutes"], 15)
        self.assertEqual(rec_long["calculated_rest_minutes"], 45)

        self._login_admin()
        with self.app.app_context():
            t = Tournament(
                name="Manual Guard T",
                url_slug="manual-guard-t",
                start_date=date(2026, 9, 5),
                end_date=date(2026, 9, 6),
                num_courts=2,
                court_names="C1,C2",
                court_operating_start="09:00",
                court_operating_end="18:00",
                avg_match_duration=60,
            )
            db.session.add(t)
            db.session.flush()
            c = Category(
                tournament_id=t.id,
                name="Open",
                format="single_elimination",
                start_date=date(2026, 9, 5),
                end_date=date(2026, 9, 5),
                avg_match_duration=60,
            )
            db.session.add(c)
            db.session.flush()
            pl = Player(name="Shared Manual", gender="Male", age_category="Open")
            db.session.add(pl)
            db.session.flush()
            p1 = Participant(
                tournament_id=t.id, category_id=c.id, player_id=pl.id, name="Shared Manual"
            )
            p2 = Participant(tournament_id=t.id, category_id=c.id, name="Opp1")
            p3 = Participant(tournament_id=t.id, category_id=c.id, name="Opp2")
            db.session.add_all([p1, p2, p3])
            db.session.flush()
            m1 = Match(
                tournament_id=t.id,
                category_id=c.id,
                round=1,
                match_number=1,
                participant1_id=p1.id,
                participant2_id=p2.id,
                scheduled_date=date(2026, 9, 5),
                scheduled_time=datetime(2026, 9, 5, 10, 0),
                scheduled_end_time=datetime(2026, 9, 5, 11, 0),
                court_name="C1",
            )
            m2 = Match(
                tournament_id=t.id,
                category_id=c.id,
                round=1,
                match_number=2,
                participant1_id=p1.id,
                participant2_id=p3.id,
            )
            db.session.add_all([m1, m2])
            db.session.commit()
            m2_id = m2.id
            m1_id = m1.id

        # Reject overlapping player/court without override_reason
        bad_resp = self.client.post(
            f"/match/{m2_id}/schedule",
            json={"scheduled_time": "2026-09-05T10:15", "court_name": "C2"},
        )
        self.assertEqual(bad_resp.status_code, 400)
        self.assertIn("conflict", bad_resp.get_json()["message"].lower())

        # Reject stale expected_schedule_version
        stale_resp = self.client.post(
            f"/match/{m2_id}/schedule",
            json={
                "scheduled_time": "2026-09-05T12:00",
                "court_name": "C2",
                "expected_schedule_version": 999,
            },
        )
        self.assertEqual(stale_resp.status_code, 409)

        # Valid slot succeeds & increments schedule_version
        ok_resp = self.client.post(
            f"/match/{m2_id}/schedule",
            json={
                "scheduled_time": "2026-09-05T12:00",
                "court_name": "C2",
                "expected_schedule_version": 1,
            },
        )
        self.assertEqual(ok_resp.status_code, 200)
        self.assertEqual(ok_resp.get_json()["schedule_version"], 2)

        # reassign_match_court with validate=True blocks moving m2 onto m1's C1@10:00
        with self.app.app_context():
            self.assertFalse(
                reassign_match_court(
                    m2_id, "C1", new_time=datetime(2026, 9, 5, 10, 0), validate=True
                )
            )
            self.assertTrue(
                reassign_match_court(
                    m2_id, "C1", new_time=datetime(2026, 9, 5, 13, 0), validate=True
                )
            )
            self.assertIsNotNone(Match.query.get(m1_id))
            _ = json.loads(Match.query.get(m2_id).rescheduling_history_json or "[]")
