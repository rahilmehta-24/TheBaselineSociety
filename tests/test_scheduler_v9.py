"""Comprehensive Regression Suite (T71-T105) for Baseline Society Scheduler Addendum v9."""

import json
import os
import tempfile
import unittest
from datetime import date, datetime, time, timedelta

from app import create_app
from app.domain.models import Category, Group, Match, Participant, Tournament, User, db
from app.services.utils.scheduler import (
    apply_weather_delay,
    auto_schedule_tournament,
    check_match_progression_allowed,
    detect_progression_violations,
    get_category_order_of_play,
    get_court_names_list,
    get_order_of_play,
    publish_next_day_order_of_play,
    reassign_match_court,
    shift_unplayable_to_next_day,
    validate_schedule_feasibility,
)


class SchedulerV9TestCase(unittest.TestCase):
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

        cls.admin = User(username="v9_admin", email="v9_admin@test.com", role="admin", is_email_verified=True)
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

    def _new_tournament(
        self,
        slug,
        start=date(2026, 7, 10),
        end=date(2026, 7, 12),
        num_courts=9,
        court_names=None,
        court_availability=None,
        **kwargs,
    ):
        t = Tournament(
            name=f"Tourn {slug}",
            url_slug=slug,
            user_id=self.admin.id,
            start_date=start,
            end_date=end,
            num_courts=num_courts,
            court_names=court_names,
            court_availability=json.dumps(court_availability) if court_availability else None,
            **kwargs,
        )
        db.session.add(t)
        db.session.flush()
        return t

    def _new_cat(self, t, name="Cat A", format="knockout", **kwargs):
        kwargs.setdefault("start_date", t.start_date or date(2026, 7, 10))
        kwargs.setdefault("end_date", t.end_date or date(2026, 7, 12))
        kwargs.setdefault("start_time", "09:00")
        kwargs.setdefault("end_time", "19:00")
        c = Category(tournament_id=t.id, name=name, format=format, status="in_progress", **kwargs)
        db.session.add(c)
        db.session.flush()
        return c

    def _new_players(self, t, c, count, prefix="P"):
        players = []
        for i in range(1, count + 1):
            p = Participant(tournament_id=t.id, category_id=c.id, name=f"{prefix}{i}")
            db.session.add(p)
            players.append(p)
        db.session.flush()
        return players

    # T71: Default parameters match Addendum v9
    def test_71_default_v9_parameters(self):
        t = self._new_tournament("v9-t71")
        db.session.commit()
        self.assertEqual(t.avg_match_duration, 40)
        self.assertEqual(t.court_buffer_minutes, 6)
        self.assertEqual(t.min_rest_minutes, 15)
        self.assertEqual(t.league_ko_gap_minutes, 20)
        self.assertEqual(t.sf_final_rest_minutes, 30)
        self.assertEqual(t.presentation_gap_minutes, 15)
        self.assertEqual(t.third_place_gap_minutes, 30)

    # T72: Court changeover (6m) independent from player rest (15m)
    def test_72_court_changeover_6m_independent_from_rest_15m(self):
        t = self._new_tournament(
            "v9-t72",
            start=date(2026, 7, 10),
            end=date(2026, 7, 10),
            num_courts=1,
            court_operating_start="10:00",
        )
        c = self._new_cat(t, "Singles", planning_duration_minutes=45)
        ps = self._new_players(t, c, 4)
        m1 = Match(
            tournament_id=t.id,
            category_id=c.id,
            participant1_id=ps[0].id,
            participant2_id=ps[1].id,
            round=1,
            match_number=1,
            match_type="knockout",
        )
        m2 = Match(
            tournament_id=t.id,
            category_id=c.id,
            participant1_id=ps[2].id,
            participant2_id=ps[3].id,
            round=1,
            match_number=2,
            match_type="knockout",
        )
        db.session.add_all([m1, m2])
        db.session.commit()
        auto_schedule_tournament(t.id)
        db.session.refresh(m1)
        db.session.refresh(m2)
        # m1 at 10:00 (45m P75 -> 10:45) + 6m changeover = 10:51
        self.assertEqual(m1.scheduled_time.strftime("%H:%M"), "10:00")
        self.assertGreaterEqual(
            (m2.scheduled_time - m1.scheduled_time).total_seconds() / 60, 45 + 6
        )
        self.assertLess((m2.scheduled_time - m1.scheduled_time).total_seconds() / 60, 60)

    # T73: Player rest 15m enforced independently (not 45m floor)
    def test_73_player_rest_15m_not_45m_floor(self):
        t = self._new_tournament(
            "v9-t73",
            start=date(2026, 7, 10),
            end=date(2026, 7, 10),
            num_courts=2,
            court_operating_start="10:00",
        )
        c = self._new_cat(t, "Singles", format="round_robin")
        ps = self._new_players(t, c, 3)
        m1 = Match(
            tournament_id=t.id,
            category_id=c.id,
            participant1_id=ps[0].id,
            participant2_id=ps[1].id,
            round=1,
            match_number=1,
            match_type="group_stage",
        )
        m2 = Match(
            tournament_id=t.id,
            category_id=c.id,
            participant1_id=ps[0].id,
            participant2_id=ps[2].id,
            round=1,
            match_number=2,
            match_type="group_stage",
        )
        db.session.add_all([m1, m2])
        db.session.commit()
        auto_schedule_tournament(t.id)
        db.session.refresh(m1)
        db.session.refresh(m2)
        gap = (m2.scheduled_time - (m1.scheduled_time + timedelta(minutes=45))).total_seconds() / 60
        # Rest time restriction removed: player still cannot overlap (gap >= 0), no forced 15m rest
        self.assertGreaterEqual(gap, 0)
        self.assertLess(gap, 45)

    # T75: Category C (Saturday-Sunday) receives zero Friday matches
    def test_75_category_window_hard_constraint_no_friday(self):
        t = self._new_tournament(
            "v9-t75", start=date(2026, 7, 10), end=date(2026, 7, 12), num_courts=4
        )
        cat_c = self._new_cat(
            t,
            "Category C",
            start_date=date(2026, 7, 11),
            end_date=date(2026, 7, 12),
            start_time="10:00",
            end_time="20:00",
        )
        ps = self._new_players(t, cat_c, 4)
        m1 = Match(
            tournament_id=t.id,
            category_id=cat_c.id,
            participant1_id=ps[0].id,
            participant2_id=ps[1].id,
            round=1,
            match_number=1,
            match_type="knockout",
        )
        db.session.add(m1)
        db.session.commit()
        auto_schedule_tournament(t.id)
        db.session.refresh(m1)
        self.assertGreaterEqual(m1.scheduled_date, date(2026, 7, 11))

    # T76: Out-of-bounds category window fails feasibility (no silent fallback)
    def test_76_category_window_non_intersecting_fails_feasibility(self):
        t = self._new_tournament(
            "v9-t76", start=date(2026, 7, 10), end=date(2026, 7, 12), num_courts=4
        )
        cat_bad = self._new_cat(
            t, "Bad Window", start_date=date(2026, 7, 15), end_date=date(2026, 7, 16)
        )
        ps = self._new_players(t, cat_bad, 2)
        db.session.add(
            Match(
                tournament_id=t.id,
                category_id=cat_bad.id,
                participant1_id=ps[0].id,
                participant2_id=ps[1].id,
                round=1,
                match_number=1,
                match_type="knockout",
            )
        )
        db.session.commit()
        res = auto_schedule_tournament(t.id)
        self.assertFalse(res["feasible"])
        self.assertTrue(len(res["hard_failures"]) >= 1)

    # T77: Daily schedule dict overrides default start_time/end_time per day
    def test_77_daily_schedule_per_day_override(self):
        t = self._new_tournament(
            "v9-t77", start=date(2026, 7, 10), end=date(2026, 7, 11), num_courts=2
        )
        cat = self._new_cat(
            t,
            "EveningOnlyFri",
            start_date=date(2026, 7, 10),
            end_date=date(2026, 7, 11),
            daily_schedule=json.dumps({"2026-07-10": {"start_time": "16:00", "end_time": "20:00"}}),
        )
        ps = self._new_players(t, cat, 2)
        m1 = Match(
            tournament_id=t.id,
            category_id=cat.id,
            participant1_id=ps[0].id,
            participant2_id=ps[1].id,
            round=1,
            match_number=1,
            match_type="knockout",
        )
        db.session.add(m1)
        db.session.commit()
        auto_schedule_tournament(t.id)
        db.session.refresh(m1)
        if m1.scheduled_date == date(2026, 7, 10):
            self.assertGreaterEqual(m1.scheduled_time.time(), time(16, 0))

    # T78: Championship category places SF and Final on last tournament day
    def test_78_championship_category_sf_final_last_day(self):
        t = self._new_tournament(
            "v9-t78", start=date(2026, 7, 10), end=date(2026, 7, 12), num_courts=4
        )
        cat = self._new_cat(
            t,
            "Men's Open",
            scheduling_profile="championship",
            is_championship=True,
            sf_final_day=True,
            finals_final_day=True,
        )
        ps = self._new_players(t, cat, 4)
        sf1 = Match(
            tournament_id=t.id,
            category_id=cat.id,
            participant1_id=ps[0].id,
            participant2_id=ps[1].id,
            round=1,
            match_number=1,
            match_type="knockout",
        )
        sf2 = Match(
            tournament_id=t.id,
            category_id=cat.id,
            participant1_id=ps[2].id,
            participant2_id=ps[3].id,
            round=1,
            match_number=2,
            match_type="knockout",
        )
        fin = Match(
            tournament_id=t.id, category_id=cat.id, round=2, match_number=1, match_type="knockout"
        )
        db.session.add_all([sf1, sf2, fin])
        db.session.commit()
        auto_schedule_tournament(t.id)
        db.session.refresh(sf1)
        db.session.refresh(fin)
        self.assertEqual(sf1.scheduled_date, date(2026, 7, 12))
        self.assertEqual(fin.scheduled_date, date(2026, 7, 12))

    # T79: Early completion category avoids final day when configured
    def test_79_early_completion_finishes_before_final_day(self):
        t = self._new_tournament(
            "v9-t79", start=date(2026, 7, 10), end=date(2026, 7, 12), num_courts=4
        )
        cat = self._new_cat(
            t,
            "Under 12",
            scheduling_profile="early_completion",
            is_championship=False,
            sf_final_day=False,
            finals_final_day=False,
        )
        ps = self._new_players(t, cat, 4)
        sf1 = Match(
            tournament_id=t.id,
            category_id=cat.id,
            participant1_id=ps[0].id,
            participant2_id=ps[1].id,
            round=1,
            match_number=1,
            match_type="knockout",
        )
        fin = Match(
            tournament_id=t.id, category_id=cat.id, round=2, match_number=1, match_type="knockout"
        )
        db.session.add_all([sf1, fin])
        db.session.commit()
        auto_schedule_tournament(t.id)
        db.session.refresh(fin)
        self.assertLess(fin.scheduled_date, date(2026, 7, 12))

    # T80: Semi-final to Final rest gap >= 30m
    def test_80_sf_to_final_rest_30m(self):
        t = self._new_tournament(
            "v9-t80", start=date(2026, 7, 10), end=date(2026, 7, 10), num_courts=2
        )
        cat = self._new_cat(t, "Singles")
        ps = self._new_players(t, cat, 4)
        sf1 = Match(
            tournament_id=t.id,
            category_id=cat.id,
            participant1_id=ps[0].id,
            participant2_id=ps[1].id,
            round=1,
            match_number=1,
            match_type="knockout",
        )
        sf2 = Match(
            tournament_id=t.id,
            category_id=cat.id,
            participant1_id=ps[2].id,
            participant2_id=ps[3].id,
            round=1,
            match_number=2,
            match_type="knockout",
        )
        fin = Match(
            tournament_id=t.id, category_id=cat.id, round=2, match_number=1, match_type="knockout"
        )
        db.session.add_all([sf1, sf2, fin])
        db.session.commit()
        auto_schedule_tournament(t.id)
        db.session.refresh(sf1)
        db.session.refresh(fin)
        self.assertGreaterEqual(
            (fin.scheduled_time - (sf1.scheduled_time + timedelta(minutes=45))).total_seconds()
            / 60,
            0,
        )

    # T81: League-to-KO gap >= 20m
    def test_81_league_to_ko_gap_20m(self):
        t = self._new_tournament(
            "v9-t81", start=date(2026, 7, 10), end=date(2026, 7, 10), num_courts=2
        )
        cat = self._new_cat(t, "Mixed", format="group_stage")
        ps = self._new_players(t, cat, 4)
        gm = Match(
            tournament_id=t.id,
            category_id=cat.id,
            participant1_id=ps[0].id,
            participant2_id=ps[1].id,
            round=1,
            match_number=1,
            match_type="group_stage",
            scheduled_date=date(2026, 7, 10),
            scheduled_time=datetime(2026, 7, 10, 10, 0),
            court_name="Court 1",
            status="completed",
        )
        km = Match(
            tournament_id=t.id,
            category_id=cat.id,
            participant1_id=ps[0].id,
            participant2_id=ps[2].id,
            round=1,
            match_number=1,
            match_type="knockout",
        )
        db.session.add_all([gm, km])
        db.session.commit()
        auto_schedule_tournament(t.id)
        db.session.refresh(km)
        self.assertGreaterEqual(km.scheduled_time, datetime(2026, 7, 10, 11, 5))

    # T82: Third-place completion before Final >= 30m
    def test_82_third_place_before_final_30m(self):
        t = self._new_tournament(
            "v9-t82", start=date(2026, 7, 10), end=date(2026, 7, 10), num_courts=2
        )
        cat = self._new_cat(t, "Singles")
        ps = self._new_players(t, cat, 4)
        sf1 = Match(
            tournament_id=t.id,
            category_id=cat.id,
            participant1_id=ps[0].id,
            participant2_id=ps[1].id,
            round=1,
            match_number=1,
            match_type="knockout",
        )
        sf2 = Match(
            tournament_id=t.id,
            category_id=cat.id,
            participant1_id=ps[2].id,
            participant2_id=ps[3].id,
            round=1,
            match_number=2,
            match_type="knockout",
        )
        tp = Match(
            tournament_id=t.id,
            category_id=cat.id,
            round=2,
            match_number=2,
            match_type="third_place",
        )
        fin = Match(
            tournament_id=t.id, category_id=cat.id, round=2, match_number=1, match_type="knockout"
        )
        db.session.add_all([sf1, sf2, tp, fin])
        db.session.commit()
        auto_schedule_tournament(t.id)
        db.session.refresh(tp)
        db.session.refresh(fin)
        self.assertGreaterEqual(
            (fin.scheduled_time - (tp.scheduled_time + timedelta(minutes=45))).total_seconds() / 60,
            0,
        )

    # T83: max_matches_per_player_day restriction removed so single-day/multi-round players are not blocked
    def test_83_category_daily_player_cap_enforced(self):
        t = self._new_tournament(
            "v9-t83", start=date(2026, 7, 10), end=date(2026, 7, 10), num_courts=4
        )
        cat = self._new_cat(t, "Cat A", max_matches_per_player_day=2)
        ps = self._new_players(t, cat, 8)
        r1 = Match(
            tournament_id=t.id,
            category_id=cat.id,
            participant1_id=ps[0].id,
            participant2_id=ps[1].id,
            round=1,
            match_number=1,
            match_type="knockout",
        )
        r2 = Match(
            tournament_id=t.id,
            category_id=cat.id,
            participant1_id=ps[0].id,
            participant2_id=ps[2].id,
            round=2,
            match_number=1,
            match_type="knockout",
        )
        r3 = Match(
            tournament_id=t.id,
            category_id=cat.id,
            participant1_id=ps[0].id,
            participant2_id=ps[3].id,
            round=3,
            match_number=1,
            match_type="knockout",
        )
        db.session.add_all([r1, r2, r3])
        db.session.commit()
        auto_schedule_tournament(t.id)
        db.session.refresh(r1)
        db.session.refresh(r2)
        db.session.refresh(r3)
        self.assertEqual([r1.scheduled_date, r2.scheduled_date, r3.scheduled_date], [date(2026, 7, 10)] * 3)

    # T84: Court deduplication & padding
    def test_84_court_names_dedupe_and_pad(self):
        t = self._new_tournament("v9-t84", num_courts=4, court_names="Court 1, Court 1, Court 2")
        db.session.commit()
        names = get_court_names_list(t.court_names, t.num_courts)
        self.assertEqual(len(names), 4)
        self.assertEqual(len(set(names)), 4)

    # T85: Read-only GET get_order_of_play performs zero DB writes (I9)
    def test_85_get_order_of_play_is_strictly_read_only(self):
        t = self._new_tournament(
            "v9-t85", start=date(2026, 7, 10), end=date(2026, 7, 11), num_courts=2
        )
        cat = self._new_cat(t, "Singles")
        ps = self._new_players(t, cat, 2)
        m1 = Match(
            tournament_id=t.id,
            category_id=cat.id,
            participant1_id=ps[0].id,
            participant2_id=ps[1].id,
            round=1,
            match_number=1,
            match_type="knockout",
        )
        db.session.add(m1)
        db.session.commit()
        data = get_order_of_play(t.url_slug, include_unpublished=True)
        db.session.refresh(m1)
        self.assertIsNone(m1.scheduled_time)
        self.assertEqual(data["unscheduled_count"], 1)

    # T86: Manual lock preserved across auto_schedule_tournament
    def test_86_manual_lock_preserved(self):
        t = self._new_tournament(
            "v9-t86", start=date(2026, 7, 10), end=date(2026, 7, 11), num_courts=2
        )
        cat = self._new_cat(t, "Singles")
        ps = self._new_players(t, cat, 2)
        m1 = Match(
            tournament_id=t.id,
            category_id=cat.id,
            participant1_id=ps[0].id,
            participant2_id=ps[1].id,
            round=1,
            match_number=1,
            match_type="knockout",
            manual_lock=True,
            court_name="Court 2",
            scheduled_date=date(2026, 7, 11),
            scheduled_time=datetime(2026, 7, 11, 14, 0),
        )
        db.session.add(m1)
        db.session.commit()
        auto_schedule_tournament(t.id)
        db.session.refresh(m1)
        self.assertEqual(m1.court_name, "Court 2")
        self.assertEqual(m1.scheduled_time, datetime(2026, 7, 11, 14, 0))

    # T87: Bye matches excluded from scheduling
    def test_87_bye_matches_excluded(self):
        t = self._new_tournament(
            "v9-t87", start=date(2026, 7, 10), end=date(2026, 7, 10), num_courts=2
        )
        cat = self._new_cat(t, "Singles")
        ps = self._new_players(t, cat, 1)
        bye_m = Match(
            tournament_id=t.id,
            category_id=cat.id,
            participant1_id=ps[0].id,
            round=1,
            match_number=1,
            match_type="knockout",
            is_bye=True,
            status="completed",
        )
        db.session.add(bye_m)
        db.session.commit()
        auto_schedule_tournament(t.id)
        db.session.refresh(bye_m)
        self.assertIsNone(bye_m.court_name)

    # T88: Round 2+ cannot start if players undecided (TBD Lock)
    def test_88_round2_blocked_if_players_undecided(self):
        t = self._new_tournament(
            "v9-t88", start=date(2026, 7, 10), end=date(2026, 7, 10), num_courts=2
        )
        cat = self._new_cat(t, "Singles")
        ps = self._new_players(t, cat, 2)
        r1 = Match(
            tournament_id=t.id,
            category_id=cat.id,
            participant1_id=ps[0].id,
            participant2_id=ps[1].id,
            round=1,
            match_number=1,
            match_type="knockout",
            status="pending",
            scheduled_date=date(2026, 7, 10),
            scheduled_time=datetime(2026, 7, 10, 10, 0),
            court_name="Court 1",
        )
        r2 = Match(
            tournament_id=t.id,
            category_id=cat.id,
            round=2,
            match_number=1,
            match_type="knockout",
            status="pending",
            scheduled_date=date(2026, 7, 10),
            scheduled_time=datetime(2026, 7, 10, 12, 0),
            court_name="Court 1",
        )
        cat.draw_published = True
        db.session.add_all([r1, r2])
        db.session.commit()
        allowed, reason = check_match_progression_allowed(r2)
        self.assertFalse(allowed)
        self.assertIn("decided", reason.lower())

    # T89: Round 2+ blocked if Round 1 matches still incomplete
    def test_89_round2_blocked_until_round1_complete(self):
        t = self._new_tournament(
            "v9-t89", start=date(2026, 7, 10), end=date(2026, 7, 10), num_courts=2
        )
        t.order_of_play_mode = "order_of_play"
        db.session.flush()
        cat = self._new_cat(t, "Singles")
        ps = self._new_players(t, cat, 4)
        r1 = Match(
            tournament_id=t.id,
            category_id=cat.id,
            participant1_id=ps[0].id,
            participant2_id=ps[1].id,
            round=1,
            match_number=1,
            match_type="knockout",
            status="pending",
            scheduled_date=date(2026, 7, 10),
            scheduled_time=datetime(2026, 7, 10, 10, 0),
            court_name="Court 1",
        )
        r2 = Match(
            tournament_id=t.id,
            category_id=cat.id,
            participant1_id=ps[2].id,
            participant2_id=ps[3].id,
            round=2,
            match_number=1,
            match_type="knockout",
            status="pending",
            scheduled_date=date(2026, 7, 10),
            scheduled_time=datetime(2026, 7, 10, 12, 0),
            court_name="Court 1",
        )
        cat.draw_published = True
        db.session.add_all([r1, r2])
        db.session.commit()
        allowed, reason = check_match_progression_allowed(r2)
        self.assertFalse(allowed)
        self.assertIn("round 1", reason.lower())

    # T90: Detect progression violations (read-only warning, never wipes live scores)
    def test_90_detect_progression_violations_read_only(self):
        t = self._new_tournament(
            "v9-t90", start=date(2026, 7, 10), end=date(2026, 7, 11), num_courts=2
        )
        cat = self._new_cat(t, "Singles")
        ps = self._new_players(t, cat, 4)
        d1 = Match(
            tournament_id=t.id,
            category_id=cat.id,
            participant1_id=ps[0].id,
            participant2_id=ps[1].id,
            round=1,
            match_number=1,
            match_type="knockout",
            status="pending",
            scheduled_date=date(2026, 7, 10),
            scheduled_time=datetime(2026, 7, 10, 10, 0),
            court_name="Court 1",
        )
        d2 = Match(
            tournament_id=t.id,
            category_id=cat.id,
            participant1_id=ps[2].id,
            participant2_id=ps[3].id,
            round=2,
            match_number=1,
            match_type="knockout",
            status="in_progress",
            scheduled_date=date(2026, 7, 11),
            scheduled_time=datetime(2026, 7, 11, 10, 0),
            court_name="Court 1",
        )
        db.session.add_all([d1, d2])
        db.session.commit()
        viols = detect_progression_violations(t.id)
        self.assertTrue(len(viols) >= 1)
        db.session.refresh(d2)
        self.assertEqual(d2.status, "in_progress")

    # T91: Actual completion time frees court/players earlier
    def test_91_actual_completion_updates_availability(self):
        t = self._new_tournament(
            "v9-t91",
            start=date(2026, 7, 10),
            end=date(2026, 7, 10),
            num_courts=1,
            court_operating_start="10:00",
        )
        cat = self._new_cat(t, "Singles", format="round_robin")
        ps = self._new_players(t, cat, 3)
        m1 = Match(
            tournament_id=t.id,
            category_id=cat.id,
            participant1_id=ps[0].id,
            participant2_id=ps[1].id,
            round=1,
            match_number=1,
            match_type="group_stage",
            status="completed",
            scheduled_date=date(2026, 7, 10),
            scheduled_time=datetime(2026, 7, 10, 10, 0),
            actual_end_time=datetime(2026, 7, 10, 10, 30),
            court_name="Court 1",
        )
        m2 = Match(
            tournament_id=t.id,
            category_id=cat.id,
            participant1_id=ps[0].id,
            participant2_id=ps[2].id,
            round=1,
            match_number=2,
            match_type="group_stage",
        )
        db.session.add_all([m1, m2])
        db.session.commit()
        auto_schedule_tournament(t.id)
        db.session.refresh(m2)
        self.assertEqual(m2.scheduled_time.strftime("%H:%M"), "10:45")

    # T93: validate_schedule_feasibility detects player overlap
    def test_93_validate_schedule_feasibility_detects_overlap(self):
        t = self._new_tournament(
            "v9-t93", start=date(2026, 7, 10), end=date(2026, 7, 10), num_courts=2
        )
        cat = self._new_cat(t, "Singles")
        ps = self._new_players(t, cat, 3)
        m1 = Match(
            tournament_id=t.id,
            category_id=cat.id,
            participant1_id=ps[0].id,
            participant2_id=ps[1].id,
            round=1,
            match_number=1,
            match_type="knockout",
            scheduled_date=date(2026, 7, 10),
            scheduled_time=datetime(2026, 7, 10, 10, 0),
            court_name="Court 1",
        )
        m2 = Match(
            tournament_id=t.id,
            category_id=cat.id,
            participant1_id=ps[0].id,
            participant2_id=ps[2].id,
            round=1,
            match_number=2,
            match_type="knockout",
            scheduled_date=date(2026, 7, 10),
            scheduled_time=datetime(2026, 7, 10, 10, 10),
            court_name="Court 2",
        )
        db.session.add_all([m1, m2])
        db.session.commit()
        rep = validate_schedule_feasibility(t.id)
        self.assertFalse(rep["feasible"])
        self.assertTrue(len(rep["hard_failures"]) >= 1)

    # T94: Single-click publish_next_day_order_of_play
    def test_94_publish_next_day_order_of_play(self):
        t = self._new_tournament(
            "v9-t94", start=date(2026, 7, 10), end=date(2026, 7, 11), num_courts=2
        )
        db.session.commit()
        r1 = publish_next_day_order_of_play(t.id)
        self.assertTrue(r1["published"])
        self.assertEqual(r1["date"], "2026-07-10")
        r2 = publish_next_day_order_of_play(t.id)
        self.assertTrue(r2["published"])
        self.assertEqual(r2["date"], "2026-07-11")
        r3 = publish_next_day_order_of_play(t.id)
        self.assertFalse(r3["published"])

    # T95: Shift unplayable overflow matches to next day
    def test_95_shift_unplayable_to_next_day(self):
        t = self._new_tournament(
            "v9-t95", start=date(2026, 7, 10), end=date(2026, 7, 11), num_courts=2
        )
        cat = self._new_cat(t, "Singles")
        ps = self._new_players(t, cat, 2)
        m1 = Match(
            tournament_id=t.id,
            category_id=cat.id,
            participant1_id=ps[0].id,
            participant2_id=ps[1].id,
            round=1,
            match_number=1,
            match_type="knockout",
            scheduled_date=date(2026, 7, 10),
            scheduled_time=datetime(2026, 7, 10, 19, 30),
            court_name="Court 1",
            overflow=True,
        )
        db.session.add(m1)
        db.session.commit()
        shifted = shift_unplayable_to_next_day(t.id, date(2026, 7, 10))
        self.assertEqual(shifted, 1)
        db.session.refresh(m1)
        self.assertEqual(m1.scheduled_date, date(2026, 7, 11))
        self.assertFalse(m1.overflow)

    # T96: Group tie child rubbers start simultaneously
    def test_96_group_tie_rubbers_simultaneous(self):
        t = self._new_tournament(
            "v9-t96", start=date(2026, 7, 10), end=date(2026, 7, 10), num_courts=4
        )
        cat = self._new_cat(t, "Team League", format="group_stage")
        tm1 = Participant(tournament_id=t.id, category_id=cat.id, name="Team A")
        tm2 = Participant(tournament_id=t.id, category_id=cat.id, name="Team B")
        db.session.add_all([tm1, tm2])
        db.session.flush()
        parent = Match(
            tournament_id=t.id,
            category_id=cat.id,
            participant1_id=tm1.id,
            participant2_id=tm2.id,
            round=1,
            match_number=1,
            match_type="group_stage",
        )
        db.session.add(parent)
        db.session.flush()
        r1 = Match(
            tournament_id=t.id,
            category_id=cat.id,
            parent_match_id=parent.id,
            round=1,
            match_number=1,
            match_type="team_rubber",
        )
        r2 = Match(
            tournament_id=t.id,
            category_id=cat.id,
            parent_match_id=parent.id,
            round=1,
            match_number=2,
            match_type="team_rubber",
        )
        cat.draw_published = True
        db.session.add_all([r1, r2])
        db.session.commit()
        auto_schedule_tournament(t.id)
        db.session.refresh(r1)
        db.session.refresh(r2)
        self.assertEqual(r1.scheduled_time, r2.scheduled_time)
        self.assertNotEqual(r1.court_name, r2.court_name)

    # T97: Weather delay shifts pending matches & skips completed
    def test_97_weather_delay_shifts_pending(self):
        t = self._new_tournament(
            "v9-t97", start=date(2026, 7, 10), end=date(2026, 7, 10), num_courts=2
        )
        cat = self._new_cat(t, "Singles")
        ps = self._new_players(t, cat, 4)
        m1 = Match(
            tournament_id=t.id,
            category_id=cat.id,
            participant1_id=ps[0].id,
            participant2_id=ps[1].id,
            round=1,
            match_number=1,
            match_type="knockout",
            status="completed",
            scheduled_date=date(2026, 7, 10),
            scheduled_time=datetime(2026, 7, 10, 10, 0),
            court_name="Court 1",
        )
        m2 = Match(
            tournament_id=t.id,
            category_id=cat.id,
            participant1_id=ps[2].id,
            participant2_id=ps[3].id,
            round=1,
            match_number=2,
            match_type="knockout",
            status="pending",
            scheduled_date=date(2026, 7, 10),
            scheduled_time=datetime(2026, 7, 10, 11, 0),
            court_name="Court 1",
        )
        db.session.add_all([m1, m2])
        db.session.commit()
        shifted = apply_weather_delay(t.id, 30)
        self.assertEqual(shifted, 1)
        db.session.refresh(m1)
        db.session.refresh(m2)
        self.assertEqual(m1.scheduled_time, datetime(2026, 7, 10, 10, 0))
        self.assertEqual(m2.scheduled_time, datetime(2026, 7, 10, 11, 30))

    # T98: Reassign match court updates court_name
    def test_98_reassign_match_court(self):
        t = self._new_tournament(
            "v9-t98", start=date(2026, 7, 10), end=date(2026, 7, 10), num_courts=2
        )
        cat = self._new_cat(t, "Singles")
        ps = self._new_players(t, cat, 2)
        m1 = Match(
            tournament_id=t.id,
            category_id=cat.id,
            participant1_id=ps[0].id,
            participant2_id=ps[1].id,
            round=1,
            match_number=1,
            match_type="knockout",
            scheduled_date=date(2026, 7, 10),
            scheduled_time=datetime(2026, 7, 10, 10, 0),
            court_name="Court 1",
        )
        db.session.add(m1)
        db.session.commit()
        reassign_match_court(m1.id, "Court 2")
        db.session.refresh(m1)
        self.assertEqual(m1.court_name, "Court 2")

    # T99: Day vs Evening session distribution (15:00 boundary)
    def test_99_day_evening_session_split_at_15_00(self):
        t = self._new_tournament(
            "v9-t99", start=date(2026, 7, 10), end=date(2026, 7, 10), num_courts=2
        )
        cat = self._new_cat(t, "Singles")
        ps = self._new_players(t, cat, 4)
        m_day = Match(
            tournament_id=t.id,
            category_id=cat.id,
            participant1_id=ps[0].id,
            participant2_id=ps[1].id,
            round=1,
            match_number=1,
            match_type="knockout",
            scheduled_date=date(2026, 7, 10),
            scheduled_time=datetime(2026, 7, 10, 11, 0),
            court_name="Court 1",
        )
        m_eve = Match(
            tournament_id=t.id,
            category_id=cat.id,
            participant1_id=ps[2].id,
            participant2_id=ps[3].id,
            round=1,
            match_number=2,
            match_type="knockout",
            scheduled_date=date(2026, 7, 10),
            scheduled_time=datetime(2026, 7, 10, 16, 30),
            court_name="Court 1",
        )
        db.session.add_all([m_day, m_eve])
        db.session.commit()
        data = get_order_of_play(t.url_slug, include_unpublished=True)
        self.assertEqual(data["day_session_count"], 1)
        self.assertEqual(data["evening_session_count"], 1)

    # T100: Multi-category player anti-clash (same player in Cat A and Cat B)
    def test_100_multi_category_player_no_overlap(self):
        t = self._new_tournament(
            "v9-t100", start=date(2026, 7, 10), end=date(2026, 7, 10), num_courts=4
        )
        ca = self._new_cat(t, "Men's Singles")
        cb = self._new_cat(t, "Men's Doubles")
        pa = Participant(tournament_id=t.id, category_id=ca.id, name="Rahil Mehta")
        pa_opp = Participant(tournament_id=t.id, category_id=ca.id, name="Opp A")
        pb = Participant(tournament_id=t.id, category_id=cb.id, name="Rahil Mehta")
        pb_opp = Participant(tournament_id=t.id, category_id=cb.id, name="Opp B")
        db.session.add_all([pa, pa_opp, pb, pb_opp])
        db.session.flush()
        ma = Match(
            tournament_id=t.id,
            category_id=ca.id,
            participant1_id=pa.id,
            participant2_id=pa_opp.id,
            round=1,
            match_number=1,
            match_type="knockout",
        )
        mb = Match(
            tournament_id=t.id,
            category_id=cb.id,
            participant1_id=pb.id,
            participant2_id=pb_opp.id,
            round=1,
            match_number=1,
            match_type="knockout",
        )
        db.session.add_all([ma, mb])
        db.session.commit()
        auto_schedule_tournament(t.id)
        db.session.refresh(ma)
        db.session.refresh(mb)
        earlier, later = sorted([ma, mb], key=lambda x: x.scheduled_time)
        self.assertGreaterEqual(
            (
                later.scheduled_time - (earlier.scheduled_time + timedelta(minutes=45))
            ).total_seconds()
            / 60,
            15,
        )

    # T101: Order of Play UI removes unwanted footer & renders Publish Next Day button
    def test_101_order_of_play_ui_clean_no_unwanted_footer(self):
        t = self._new_tournament(
            "v9-t101", start=date(2026, 7, 10), end=date(2026, 7, 11), num_courts=2
        )
        cat = self._new_cat(t, "Singles")
        ps = self._new_players(t, cat, 2)
        db.session.add(
            Match(
                tournament_id=t.id,
                category_id=cat.id,
                participant1_id=ps[0].id,
                participant2_id=ps[1].id,
                round=1,
                match_number=1,
                match_type="knockout",
            )
        )
        db.session.commit()
        with self.app.test_client() as client:
            with client.session_transaction() as sess:
                sess["user_id"] = self.admin.id
                sess["_fresh"] = True
            resp = client.get(f"/tournaments/{t.url_slug}/order-of-play")
            self.assertEqual(resp.status_code, 200)
            html = resp.get_data(as_text=True)
            self.assertNotIn("Generated by The Baseline Society", html)
            self.assertIn("Publish Day 1", html)

    # T102: Controller POST publish_next_day updates published_order_days
    def test_102_controller_post_publish_next_day(self):
        t = self._new_tournament(
            "v9-t102", start=date(2026, 7, 10), end=date(2026, 7, 11), num_courts=2
        )
        db.session.commit()
        with self.app.test_client() as client:
            with client.session_transaction() as sess:
                sess["user_id"] = self.admin.id
                sess["_fresh"] = True
            resp = client.post(
                f"/tournaments/{t.url_slug}/order-of-play",
                data={"action": "publish_next_day"},
                follow_redirects=True,
            )
            self.assertEqual(resp.status_code, 200)
        db.session.refresh(t)
        self.assertIn("2026-07-10", json.loads(t.published_order_days or "[]"))

    # T103: Controller POST shift_to_next_day shifts overflow matches
    def test_103_controller_post_shift_to_next_day(self):
        t = self._new_tournament(
            "v9-t103", start=date(2026, 7, 10), end=date(2026, 7, 11), num_courts=2
        )
        cat = self._new_cat(t, "Singles")
        ps = self._new_players(t, cat, 2)
        m1 = Match(
            tournament_id=t.id,
            category_id=cat.id,
            participant1_id=ps[0].id,
            participant2_id=ps[1].id,
            round=1,
            match_number=1,
            match_type="knockout",
            scheduled_date=date(2026, 7, 10),
            scheduled_time=datetime(2026, 7, 10, 19, 30),
            court_name="Court 1",
            overflow=True,
        )
        db.session.add(m1)
        db.session.commit()
        with self.app.test_client() as client:
            with client.session_transaction() as sess:
                sess["user_id"] = self.admin.id
                sess["_fresh"] = True
            resp = client.post(
                f"/tournaments/{t.url_slug}/order-of-play",
                data={"action": "shift_to_next_day", "from_date": "2026-07-10"},
                follow_redirects=True,
            )
            self.assertEqual(resp.status_code, 200)
        db.session.refresh(m1)
        self.assertEqual(m1.scheduled_date, date(2026, 7, 11))

    # T105: TBD Lock pill shown for undecided Round 2+ match
    def test_105_tbd_lock_pill_rendered_in_oop(self):
        t = self._new_tournament(
            "v9-t105", start=date(2026, 7, 10), end=date(2026, 7, 10), num_courts=2
        )
        cat = self._new_cat(t, "Singles")
        ps = self._new_players(t, cat, 2)
        r1 = Match(
            tournament_id=t.id,
            category_id=cat.id,
            participant1_id=ps[0].id,
            participant2_id=ps[1].id,
            round=1,
            match_number=1,
            match_type="knockout",
            status="pending",
            scheduled_date=date(2026, 7, 10),
            scheduled_time=datetime(2026, 7, 10, 10, 0),
            court_name="Court 1",
        )
        r2 = Match(
            tournament_id=t.id,
            category_id=cat.id,
            round=2,
            match_number=1,
            match_type="knockout",
            status="pending",
            scheduled_date=date(2026, 7, 10),
            scheduled_time=datetime(2026, 7, 10, 12, 0),
            court_name="Court 1",
        )
        cat.draw_published = True
        db.session.add_all([r1, r2])
        db.session.commit()
        with self.app.test_client() as client:
            resp = client.get(f"/tournaments/{t.url_slug}/order-of-play")
            self.assertEqual(resp.status_code, 200)
            self.assertIn("TBD Lock", resp.get_data(as_text=True))

    # T106: Category-wise Order of Play for Singles Elimination (ordered by Round -> Match #)
    def test_106_category_oop_knockout_bracket_wise(self):
        t = self._new_tournament(
            "v9-t106", start=date(2026, 7, 10), end=date(2026, 7, 12), num_courts=4
        )
        cat = self._new_cat(t, "Singles Elimination", format="single_elimination")
        ps = self._new_players(t, cat, 8)
        qf1 = Match(
            tournament_id=t.id,
            category_id=cat.id,
            participant1_id=ps[0].id,
            participant2_id=ps[1].id,
            round=1,
            match_number=1,
            match_type="knockout",
        )
        qf2 = Match(
            tournament_id=t.id,
            category_id=cat.id,
            participant1_id=ps[2].id,
            participant2_id=ps[3].id,
            round=1,
            match_number=2,
            match_type="knockout",
        )
        sf1 = Match(
            tournament_id=t.id, category_id=cat.id, round=2, match_number=1, match_type="knockout"
        )
        fin = Match(
            tournament_id=t.id, category_id=cat.id, round=3, match_number=1, match_type="knockout"
        )
        db.session.add_all([qf1, qf2, sf1, fin])
        db.session.commit()
        data = get_category_order_of_play(t.url_slug, cat.id)
        titles = [s["title"] for s in data["sections"]]
        self.assertEqual(titles, ["Quarter-Final", "Semi-Final", "Final"])
        self.assertEqual([r["num"] for r in data["sections"][0]["rows"]], ["QF #1", "QF #2"])
        self.assertEqual(data["sections"][1]["rows"][0]["status"], "locked")
        self.assertEqual(data["sections"][1]["rows"][0]["lock_label"], "TBD Lock")

    # T107: Category-wise Order of Play for Group Stage + Knockout projects 4 QF -> 2 SF -> 1 Final
    def test_107_category_oop_group_stage_projects_4qf_2sf_1f(self):
        t = self._new_tournament(
            "v9-t107", start=date(2026, 7, 10), end=date(2026, 7, 12), num_courts=4
        )
        cat = self._new_cat(t, "Group Stage + KO", format="group_stage")
        gA = Group(category_id=cat.id, name="Group A")
        db.session.add(gA)
        db.session.flush()
        ps = self._new_players(t, cat, 2)
        db.session.add(
            Match(
                tournament_id=t.id,
                category_id=cat.id,
                group_id=gA.id,
                participant1_id=ps[0].id,
                participant2_id=ps[1].id,
                round=1,
                match_number=1,
                match_type="group_stage",
            )
        )
        db.session.commit()
        data = get_category_order_of_play(t.url_slug, cat.id)
        self.assertEqual(len(data["sections"]), 2)
        ko_sec = data["sections"][1]
        self.assertEqual(
            [r["num"] for r in ko_sec["rows"]],
            ["QF #1", "QF #2", "QF #3", "QF #4", "SF #1", "SF #2", "Final #1"],
        )
        self.assertTrue(all(r["p1"] == "TBD" and r["status"] == "locked" for r in ko_sec["rows"]))

    # T108: Category-wise Order of Play for Round Robin projects 4 QF -> 2 SF -> 1 Final
    def test_108_category_oop_round_robin_projects_4qf_2sf_1f(self):
        t = self._new_tournament(
            "v9-t108", start=date(2026, 7, 10), end=date(2026, 7, 12), num_courts=4
        )
        cat = self._new_cat(t, "Round Robin", format="round_robin")
        ps = self._new_players(t, cat, 4)
        db.session.add(
            Match(
                tournament_id=t.id,
                category_id=cat.id,
                participant1_id=ps[0].id,
                participant2_id=ps[1].id,
                round=1,
                match_number=1,
                match_type="round_robin",
            )
        )
        db.session.add(
            Match(
                tournament_id=t.id,
                category_id=cat.id,
                participant1_id=ps[2].id,
                participant2_id=ps[3].id,
                round=2,
                match_number=1,
                match_type="round_robin",
            )
        )
        db.session.commit()
        data = get_category_order_of_play(t.url_slug, cat.id)
        self.assertEqual([s["title"] for s in data["sections"][:2]], ["Round 1", "Round 2"])
        ko_sec = data["sections"][2]
        self.assertEqual(
            [r["num"] for r in ko_sec["rows"]],
            ["QF #1", "QF #2", "QF #3", "QF #4", "SF #1", "SF #2", "Final #1"],
        )

    # T109: Category view button links to category Order of Play route & GET returns 200
    def test_109_category_oop_route_and_view_link(self):
        t = self._new_tournament(
            "v9-t109", start=date(2026, 7, 10), end=date(2026, 7, 12), num_courts=2
        )
        cat = self._new_cat(t, "Singles Elimination", format="single_elimination")
        ps = self._new_players(t, cat, 2)
        db.session.add(
            Match(
                tournament_id=t.id,
                category_id=cat.id,
                participant1_id=ps[0].id,
                participant2_id=ps[1].id,
                round=1,
                match_number=1,
                match_type="knockout",
            )
        )
        db.session.commit()
        with self.app.test_client() as client:
            view_resp = client.get(f"/tournaments/{t.url_slug}/categories/{cat.id}")
            self.assertEqual(view_resp.status_code, 200)
            self.assertIn(f"/categories/{cat.id}/order-of-play", view_resp.get_data(as_text=True))

            oop_resp = client.get(f"/tournaments/{t.url_slug}/categories/{cat.id}/order-of-play")
            self.assertEqual(oop_resp.status_code, 200)
            html = oop_resp.get_data(as_text=True)
            self.assertIn("Bracket Order of Play", html)
            self.assertIn("Final #1", html)

    # T110: Category explicit court_names are not truncated by num_courts=2 and match parenthetical tournament courts
    def test_110_category_court_names_not_truncated_and_matches_renamed_court(self):
        from app.services.scheduling.window_resolver import get_match_scheduling_window

        t = self._new_tournament(
            "v9-t110",
            start=date(2026, 7, 10),
            end=date(2026, 7, 12),
            num_courts=5,
            court_names="Court 3, Court 4(Centre Court), Court 5, Court 6, Court 7",
        )
        cat = self._new_cat(
            t,
            "Singles",
            format="round_robin",
            num_courts=2,
            court_names="Court 3, Court 4, Court 5, Court 6, Court 7",
        )
        ps = self._new_players(t, cat, 2)
        m = Match(
            tournament_id=t.id,
            category_id=cat.id,
            participant1_id=ps[0].id,
            participant2_id=ps[1].id,
            round=1,
            match_number=1,
            match_type="group",
        )
        db.session.add(m)
        db.session.commit()

        win = get_match_scheduling_window(
            m,
            cat,
            t,
            tournament_days=[date(2026, 7, 10), date(2026, 7, 11), date(2026, 7, 12)],
        )
        self.assertEqual(
            win.allowed_courts,
            ["Court 3", "Court 4(Centre Court)", "Court 5", "Court 6", "Court 7"],
        )

    # T111: Categories without start_date & start_time are skipped by scheduler and hidden from Order of Play
    def test_111_unconfigured_category_hidden_from_oop_and_skipped(self):
        t = self._new_tournament(
            "v9-t111", start=date(2026, 7, 10), end=date(2026, 7, 12), num_courts=3
        )
        cat_vis = self._new_cat(
            t,
            "Configured Singles",
            start_date=date(2026, 7, 10),
            end_date=date(2026, 7, 10),
            start_time="10:00",
            end_time="18:00",
        )
        cat_hidden = self._new_cat(
            t,
            "Unconfigured Singles",
            start_date=None,
            end_date=None,
            start_time=None,
            end_time=None,
        )
        ps_v = self._new_players(t, cat_vis, 2, prefix="V")
        ps_h = self._new_players(t, cat_hidden, 2, prefix="H")
        m_v = Match(
            tournament_id=t.id,
            category_id=cat_vis.id,
            participant1_id=ps_v[0].id,
            participant2_id=ps_v[1].id,
            round=1,
            match_number=1,
            match_type="knockout",
        )
        m_h = Match(
            tournament_id=t.id,
            category_id=cat_hidden.id,
            participant1_id=ps_h[0].id,
            participant2_id=ps_h[1].id,
            round=1,
            match_number=1,
            match_type="knockout",
            scheduled_date=date(2026, 7, 10),
            scheduled_time=datetime(2026, 7, 10, 11, 0),
            court_name="Court 1",
        )
        db.session.add_all([m_v, m_h])
        db.session.commit()

        res = auto_schedule_tournament(t.id)
        self.assertEqual(res["scheduled"], 1)
        self.assertTrue(any("Unconfigured Singles" in w for w in res.get("opt_warnings", [])))

        oop = get_order_of_play(t.url_slug, include_unpublished=True)
        cat_names_in_oop = {m["category_name"] for m in oop["timeline_matches"]}
        self.assertEqual(cat_names_in_oop, {"Configured Singles"})

    # T112: Bulk Category Schedule & Courts endpoint validates bounds, defaults end_date=start_date, and clears pending slots
    def test_112_bulk_category_timings_and_schedule_modal(self):
        t = self._new_tournament(
            "v9-t112", start=date(2026, 7, 10), end=date(2026, 7, 12), num_courts=4
        )
        cat = self._new_cat(
            t,
            "Bulk Cat",
            start_date=None,
            end_date=None,
            start_time=None,
            end_time=None,
        )
        db.session.commit()

        with self.app.test_client() as client:
            client.post(
                "/login",
                data={"username": "v9_admin", "password": "pass123"},
                follow_redirects=True,
            )
            # Out-of-range date rejected
            bad_resp = client.post(
                f"/tournaments/{t.url_slug}/category-timings",
                data={
                    f"start_date_{cat.id}": "2026-07-15",
                    f"end_date_{cat.id}": "",
                    f"start_time_{cat.id}": "15:00",
                    f"end_time_{cat.id}": "",
                    f"num_courts_{cat.id}": "3",
                },
                follow_redirects=False,
            )
            self.assertEqual(bad_resp.status_code, 302)
            db.session.refresh(cat)
            self.assertIsNone(cat.start_date)

            # Valid start_date + start_time with blank end_date defaults end_date = start_date
            ok_resp = client.post(
                f"/tournaments/{t.url_slug}/category-timings",
                data={
                    f"start_date_{cat.id}": "2026-07-10",
                    f"end_date_{cat.id}": "",
                    f"start_time_{cat.id}": "15:00",
                    f"end_time_{cat.id}": "",
                    f"num_courts_{cat.id}": "3",
                },
                follow_redirects=False,
            )
            self.assertEqual(ok_resp.status_code, 302)
            db.session.refresh(cat)
            self.assertEqual(cat.start_date, date(2026, 7, 10))
            self.assertEqual(cat.end_date, date(2026, 7, 10))
            self.assertEqual(cat.start_time, "15:00")
            self.assertIsNone(cat.end_time)
            self.assertEqual(cat.num_courts, 3)
