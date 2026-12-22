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
                start_date=t.start_date,
                end_date=t.end_date,
                start_time="09:00",
                end_time="20:00",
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
                start_time="09:00",
                end_time="17:00",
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

    def test_04_deterministic_recovery_and_schedule_match_validation(self):
        """Recovery enforces min_rest_minutes and sf_final_rest_minutes; schedule_match rejects conflicts & stale versions."""
        rec_std = calculate_player_recovery(
            1,
            [{"actual_end_time": datetime(2026, 9, 1, 11, 0)}],
            {"match_stage": "round_1"},
            {"base_rest_minutes": 15, "sf_final_rest_minutes": 30},
        )
        rec_final = calculate_player_recovery(
            2,
            [{"actual_end_time": datetime(2026, 9, 1, 11, 0)}],
            {"match_stage": "final"},
            {"base_rest_minutes": 15, "sf_final_rest_minutes": 30},
        )
        self.assertEqual(rec_std["calculated_rest_minutes"], 15)
        self.assertEqual(rec_final["calculated_rest_minutes"], 30)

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

    def test_05_team_member_cross_category_anti_clash_and_rubber_propagation(self):
        """TeamMember players must not overlap with Singles matches; schedule_match updates child rubbers."""
        from app.domain.models import Player, TeamMember

        with self.app.app_context():
            t = Tournament(
                name="Cross Cat Team T",
                url_slug="cross-cat-team-t",
                start_date=date(2026, 10, 1),
                end_date=date(2026, 10, 1),
                num_courts=2,
                court_names="C1, C2",
                court_operating_start="10:00",
                court_operating_end="18:00",
                avg_match_duration=45,
                min_rest_minutes=15,
            )
            db.session.add(t)
            db.session.flush()

            cat_s = Category(
                tournament_id=t.id,
                name="Singles",
                format="single_elimination",
                start_date=t.start_date,
                end_date=t.end_date,
                start_time="09:00",
                end_time="20:00",
            )
            cat_team = Category(
                tournament_id=t.id,
                name="Team Doubles",
                format="team_doubles_championship",
                start_date=t.start_date,
                end_date=t.end_date,
                start_time="09:00",
                end_time="20:00",
            )
            db.session.add_all([cat_s, cat_team])
            db.session.flush()

            pl_shared = Player(name="SHARED STAR")
            pl_other = Player(name="OTHER PLAYER")
            db.session.add_all([pl_shared, pl_other])
            db.session.flush()

            p_s1 = Participant(
                tournament_id=t.id,
                category_id=cat_s.id,
                player_id=pl_shared.id,
                name="SHARED STAR",
            )
            p_s2 = Participant(
                tournament_id=t.id,
                category_id=cat_s.id,
                player_id=pl_other.id,
                name="OTHER PLAYER",
            )
            team1 = Participant(
                tournament_id=t.id,
                category_id=cat_team.id,
                name="Team 1 - SHARED STAR",
            )
            team2 = Participant(
                tournament_id=t.id,
                category_id=cat_team.id,
                name="Team 2 - CAPTAIN B",
            )
            db.session.add_all([p_s1, p_s2, team1, team2])
            db.session.flush()

            db.session.add(TeamMember(participant_id=team1.id, player_id=pl_shared.id, role="captain"))
            m_singles = Match(
                tournament_id=t.id,
                category_id=cat_s.id,
                round=1,
                match_number=1,
                match_type="knockout",
                participant1_id=p_s1.id,
                participant2_id=p_s2.id,
            )
            m_tie = Match(
                tournament_id=t.id,
                category_id=cat_team.id,
                round=1,
                match_number=1,
                match_type="group_stage",
                participant1_id=team1.id,
                participant2_id=team2.id,
            )
            db.session.add_all([m_singles, m_tie])
            db.session.flush()
            rb = Match(
                tournament_id=t.id,
                category_id=cat_team.id,
                parent_match_id=m_tie.id,
                round=1,
                match_number=1,
                rubber_number=1,
                match_type="group_stage",
                participant1_id=team1.id,
                participant2_id=team2.id,
                p1_player1_id=pl_shared.id,
            )
            db.session.add(rb)
            db.session.commit()

            auto_schedule_tournament(t.id)
            db.session.refresh(m_singles)
            db.session.refresh(m_tie)
            db.session.refresh(rb)
            self.assertIsNotNone(m_singles.scheduled_time)
            self.assertIsNotNone(m_tie.scheduled_time)
            gap_mins = abs((m_tie.scheduled_time - m_singles.scheduled_time).total_seconds()) / 60
            # 45m match + 15m rest = 60m separation
            self.assertGreaterEqual(gap_mins, 60)

            tie_id = m_tie.id
            rb_id = rb.id

        self._login_admin()
        resp = self.client.post(
            f"/match/{tie_id}/schedule",
            json={"scheduled_time": "2026-10-01T15:00", "court_name": "C2"},
        )
        self.assertEqual(resp.status_code, 200)
        with self.app.app_context():
            rb_after = db.session.get(Match, rb_id)
            self.assertEqual(rb_after.court_name, "C2")
            self.assertEqual(rb_after.scheduled_time, datetime(2026, 10, 1, 15, 0))

    def test_06_weather_delay_overflow_and_unscheduled_reason_cleared(self):
        """apply_weather_delay flags overflow past closing; auto_schedule clears stale unscheduled_reason."""
        from app.services.scheduling.engine import apply_weather_delay

        with self.app.app_context():
            t = Tournament(
                name="Delay T",
                url_slug="delay-t",
                start_date=date(2026, 10, 5),
                end_date=date(2026, 10, 5),
                num_courts=1,
                court_names="C1",
                court_operating_start="10:00",
                court_operating_end="18:00",
                avg_match_duration=45,
            )
            db.session.add(t)
            db.session.flush()
            cat = Category(
                tournament_id=t.id,
                name="Singles",
                format="single_elimination",
                start_date=t.start_date,
                end_date=t.end_date,
                start_time="10:00",
                end_time="18:00",
            )
            db.session.add(cat)
            db.session.flush()
            p1 = Participant(tournament_id=t.id, category_id=cat.id, name="P1")
            p2 = Participant(tournament_id=t.id, category_id=cat.id, name="P2")
            db.session.add_all([p1, p2])
            db.session.flush()
            m = Match(
                tournament_id=t.id,
                category_id=cat.id,
                round=1,
                match_number=1,
                match_type="knockout",
                participant1_id=p1.id,
                participant2_id=p2.id,
                unscheduled_reason="Old failure message",
            )
            db.session.add(m)
            db.session.commit()

            auto_schedule_tournament(t.id)
            db.session.refresh(m)
            self.assertIsNone(m.unscheduled_reason)

            m.scheduled_time = datetime(2026, 10, 5, 17, 15)
            m.scheduled_end_time = datetime(2026, 10, 5, 18, 0)
            db.session.commit()
            apply_weather_delay(t.id, 30)
            db.session.refresh(m)
            self.assertTrue(m.overflow)

    def test_07_reschedule_and_publish_flash_messages(self):
        """reschedule_all flashes readable text (no raw dicts) and publish_next_day flashes reason on failure."""
        self._login_admin()
        with self.app.app_context():
            t = Tournament(
                name="Flash T",
                url_slug="flash-t",
                start_date=date(2026, 10, 10),
                end_date=date(2026, 10, 10),
                num_courts=1,
                published_order_days=json.dumps(["2026-10-10"]),
            )
            db.session.add(t)
            db.session.flush()
            cat = Category(
                tournament_id=t.id,
                name="Bad Window",
                format="single_elimination",
                start_date=date(2026, 10, 20),
                end_date=date(2026, 10, 20),
            )
            db.session.add(cat)
            db.session.commit()
            slug = t.url_slug

        resp1 = self.client.post(
            f"/tournaments/{slug}/order-of-play",
            data={"action": "reschedule_all"},
            follow_redirects=True,
        )
        html1 = resp1.get_data(as_text=True)
        self.assertIn("does not intersect tournament dates", html1)
        self.assertNotIn("INVALID_CATEGORY_WINDOW", html1)

        resp2 = self.client.post(
            f"/tournaments/{slug}/order-of-play",
            data={"action": "publish_next_day"},
            follow_redirects=True,
        )
        html2 = resp2.get_data(as_text=True)
        self.assertIn("All scheduled days are already published.", html2)
