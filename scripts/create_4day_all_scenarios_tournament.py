"""Create a 4-day sample tournament with all categories/formats to test scheduling scenarios."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any

from app import create_app
from app.domain.models import (
    Category,
    Group,
    Match,
    Participant,
    Player,
    TeamMember,
    Tournament,
    User,
    db,
)
from app.services.format_engine import get_format
from app.services.format_engine.group_stage.logic import GroupStageFormat
from app.services.scheduling.engine import auto_schedule_tournament
from app.services.scheduling.feasibility import validate_schedule_feasibility


def seed_4day_all_scenarios_tournament(
    start_d: date = date(2026, 12, 24),
    slug: str = "winter-grand-slam-4day",
) -> dict[str, Any]:
    """
    Create a 4-day multi-category tournament covering:
    1. Men's Open Singles (single_elimination, championship, Day 1..4 -> Final on Day 4)
    2. Men's Open Doubles (doubles_elimination, championship, Day 1..4, shares players with Singles)
    3. Women's Singles (round_robin, early_completion, Day 1..2)
    4. Mixed Doubles (doubles_round_robin, Day 2..4, shares players with Singles/Doubles)
    5. Team League Group Stage + KO (group_stage, 45 players -> 9 teams x 5, 3 groups of 3, Day 1..4)
    6. Boys U-18 Singles (single_elimination, Day 3..4, evening session)
    """
    existing = Tournament.query.filter_by(url_slug=slug).first()
    if existing:
        db.session.delete(existing)
        db.session.commit()

    owner = User.query.filter_by(role="superadmin").first() or User.query.first()
    end_d = start_d + timedelta(days=3)

    tourn = Tournament(
        user_id=owner.id if owner else None,
        creator_name=owner.username if owner else "Organizer",
        name="Baseline Society 4-Day All-Scenarios Open",
        url_slug=slug,
        description="4-day multi-category sample tournament exercising all scheduling constraints.",
        tournament_type="multi_category",
        has_categories=True,
        status="in_progress",
        registration_status="CLOSED",
        start_date=start_d,
        end_date=end_d,
        finale_date=end_d,
        num_courts=4,
        court_names="Court 1,Court 2,Court 3,Court 4",
        court_operating_start="08:00",
        court_operating_end="21:00",
        avg_match_duration=40,
        court_buffer_minutes=6,
        min_rest_minutes=15,
        sf_final_rest_minutes=30,
        presentation_gap_minutes=15,
        max_matches_per_player_day=4,
        championship_final_court="Court 1",
    )
    db.session.add(tourn)
    db.session.flush()

    # Shared & dedicated player pools
    men_players = []
    for i in range(1, 9):
        pl = Player(name=f"Mens Pro {i}", gender="Male", age_category="Open")
        db.session.add(pl)
        men_players.append(pl)

    women_players = []
    for i in range(1, 5):
        pl = Player(name=f"Womens Pro {i}", gender="Female", age_category="Open")
        db.session.add(pl)
        women_players.append(pl)

    junior_players = []
    for i in range(1, 5):
        pl = Player(name=f"Junior U18 {i}", gender="Male", age_category="U18")
        db.session.add(pl)
        junior_players.append(pl)

    team_players = []
    for i in range(1, 46):
        pl = Player(name=f"Team Squad {i}", gender="Male", age_category="Open")
        db.session.add(pl)
        team_players.append(pl)

    db.session.flush()

    # 1. Men's Open Singles (Championship -> Final pinned to Day 4)
    cat_ms = Category(
        tournament_id=tourn.id,
        name="Men's Open Singles",
        gender="Male",
        age_category="Open",
        format="single_elimination",
        format_status="FINALIZED",
        status="in_progress",
        start_date=start_d,
        end_date=end_d,
        start_time="09:00",
        end_time="19:00",
        avg_match_duration=45,
        is_championship=True,
        scheduling_profile="championship",
        finals_final_day=True,
        draw_published=True,
    )
    # 2. Men's Open Doubles (Championship, shares Men's Singles players 1..8)
    cat_md = Category(
        tournament_id=tourn.id,
        name="Men's Open Doubles",
        gender="Male",
        age_category="Open",
        format="doubles_elimination",
        format_status="FINALIZED",
        status="in_progress",
        max_players_per_team=2,
        start_date=start_d,
        end_date=end_d,
        start_time="09:00",
        end_time="19:00",
        avg_match_duration=45,
        is_championship=True,
        scheduling_profile="championship",
        finals_final_day=True,
        draw_published=True,
    )
    # 3. Women's Singles (Early Completion, Day 1..Day 2)
    cat_ws = Category(
        tournament_id=tourn.id,
        name="Women's Singles",
        gender="Female",
        age_category="Open",
        format="round_robin",
        format_status="FINALIZED",
        status="in_progress",
        start_date=start_d,
        end_date=start_d + timedelta(days=1),
        start_time="09:00",
        end_time="19:00",
        avg_match_duration=40,
        scheduling_profile="early_completion",
        finals_final_day=False,
        draw_published=True,
    )
    # 4. Mixed Doubles (Day 2..Day 4, shares men_players[0..3] and women_players[0..3])
    cat_xd = Category(
        tournament_id=tourn.id,
        name="Mixed Doubles",
        gender="Mixed",
        age_category="Open",
        format="doubles_round_robin",
        format_status="FINALIZED",
        status="in_progress",
        max_players_per_team=2,
        start_date=start_d + timedelta(days=1),
        end_date=end_d,
        start_time="09:00",
        end_time="19:00",
        avg_match_duration=40,
        draw_published=True,
    )
    # 5. Team League (Group Stage + KO, 45 players -> 9 teams x 5, 3 groups of 3, simultaneous_preferred)
    cat_tl = Category(
        tournament_id=tourn.id,
        name="Team League Trophy",
        gender="Male",
        age_category="Open",
        format="group_stage",
        format_status="FINALIZED",
        status="in_progress",
        has_group_stage=True,
        num_groups=3,
        qualifiers_per_group=2,
        allow_lucky_losers=True,
        max_players_per_team=5,
        singles_count=1,
        doubles_count=2,
        total_games=7,
        team_scheduling_mode="simultaneous_preferred",
        is_championship=True,
        scheduling_profile="championship",
        finals_final_day=True,
        start_date=start_d,
        end_date=end_d,
        start_time="09:00",
        end_time="19:00",
        avg_match_duration=45,
        draw_published=True,
    )
    # 6. Boys U-18 Singles (Day 3..Day 4)
    cat_jr = Category(
        tournament_id=tourn.id,
        name="Boys U-18 Singles",
        gender="Male",
        age_category="U18",
        format="single_elimination",
        format_status="FINALIZED",
        status="in_progress",
        start_date=start_d + timedelta(days=2),
        end_date=end_d,
        start_time="09:00",
        end_time="19:00",
        avg_match_duration=40,
        preferred_session="evening",
        draw_published=True,
    )
    db.session.add_all([cat_ms, cat_md, cat_ws, cat_xd, cat_tl, cat_jr])
    db.session.flush()

    # Populate Participants & Generate Fixtures
    def _persist(cat_obj: Category, fmt_name: str, parts: list[Participant]) -> None:
        for m_data in get_format(fmt_name).generate(cat_obj, parts):
            m_data["category_id"] = cat_obj.id
            db.session.add(Match(**m_data, tournament_id=tourn.id))

    # 1. Men's Singles (8)
    ms_parts = [
        Participant(
            tournament_id=tourn.id,
            category_id=cat_ms.id,
            player_id=pl.id,
            name=pl.name,
            seed=idx + 1,
        )
        for idx, pl in enumerate(men_players)
    ]
    db.session.add_all(ms_parts)
    db.session.flush()
    _persist(cat_ms, "single_elimination", ms_parts)

    # 2. Men's Doubles (4 pairs)
    md_parts = [
        Participant(
            tournament_id=tourn.id,
            category_id=cat_md.id,
            player_id=men_players[i * 2].id,
            player2_id=men_players[i * 2 + 1].id,
            name=f"{men_players[i * 2].name} / {men_players[i * 2 + 1].name}",
            seed=i + 1,
        )
        for i in range(4)
    ]
    db.session.add_all(md_parts)
    db.session.flush()
    _persist(cat_md, "doubles_elimination", md_parts)

    # 3. Women's Singles (4)
    ws_parts = [
        Participant(
            tournament_id=tourn.id,
            category_id=cat_ws.id,
            player_id=pl.id,
            name=pl.name,
            seed=idx + 1,
        )
        for idx, pl in enumerate(women_players)
    ]
    db.session.add_all(ws_parts)
    db.session.flush()
    _persist(cat_ws, "round_robin", ws_parts)

    # 4. Mixed Doubles (4 pairs sharing men_players[0..3] & women_players[0..3])
    xd_parts = [
        Participant(
            tournament_id=tourn.id,
            category_id=cat_xd.id,
            player_id=men_players[i].id,
            player2_id=women_players[i].id,
            name=f"{men_players[i].name} / {women_players[i].name}",
            seed=i + 1,
        )
        for i in range(4)
    ]
    db.session.add_all(xd_parts)
    db.session.flush()
    _persist(cat_xd, "doubles_round_robin", xd_parts)

    # 5. Team League (45 players -> 9 teams x 5 across 3 groups of 3 -> 9 ties x 3 rubbers = 27 rubbers)
    grp_a = Group(category_id=cat_tl.id, name="Group A")
    grp_b = Group(category_id=cat_tl.id, name="Group B")
    grp_c = Group(category_id=cat_tl.id, name="Group C")
    db.session.add_all([grp_a, grp_b, grp_c])
    db.session.flush()
    tl_groups = [grp_a, grp_b, grp_c]
    tl_teams: list[Participant] = []
    team_squads: dict[int, list[Player]] = {}
    for idx in range(9):
        squad = team_players[idx * 5 : (idx + 1) * 5]
        grp = tl_groups[idx // 3]
        tm = Participant(
            tournament_id=tourn.id,
            category_id=cat_tl.id,
            group_id=grp.id,
            player_id=squad[0].id,
            name=f"Squad {idx + 1}",
        )
        db.session.add(tm)
        db.session.flush()
        for r_order, pl in enumerate(squad, start=1):
            db.session.add(
                TeamMember(
                    participant_id=tm.id,
                    player_id=pl.id,
                    role="captain" if r_order == 1 else "member",
                    tier=chr(64 + r_order),
                    roster_order=r_order,
                )
            )
        tl_teams.append(tm)
        team_squads[tm.id] = squad
    db.session.flush()

    # Round-robin ties per group (3 teams -> 3 ties per group = 9 ties total)
    tie_num = 1
    for grp_idx, grp in enumerate(tl_groups):
        g_teams = tl_teams[grp_idx * 3 : (grp_idx + 1) * 3]
        for i in range(len(g_teams)):
            for j in range(i + 1, len(g_teams)):
                ta, tb = g_teams[i], g_teams[j]
                tie = Match(
                    tournament_id=tourn.id,
                    category_id=cat_tl.id,
                    group_id=grp.id,
                    round=1,
                    match_number=tie_num,
                    participant1_id=ta.id,
                    participant2_id=tb.id,
                    match_type="group_stage",
                )
                tie_num += 1
                db.session.add(tie)
                db.session.flush()
                ta_mems = team_squads[ta.id]
                tb_mems = team_squads[tb.id]
                db.session.add_all(
                    [
                        Match(
                            tournament_id=tourn.id,
                            category_id=cat_tl.id,
                            group_id=grp.id,
                            parent_match_id=tie.id,
                            round=1,
                            match_number=1,
                            rubber_type="singles",
                            rubber_number=1,
                            match_type="rubber",
                            p1_player1_id=ta_mems[0].id,
                            p2_player1_id=tb_mems[0].id,
                        ),
                        Match(
                            tournament_id=tourn.id,
                            category_id=cat_tl.id,
                            group_id=grp.id,
                            parent_match_id=tie.id,
                            round=1,
                            match_number=2,
                            rubber_type="doubles_1",
                            rubber_number=2,
                            match_type="rubber",
                            p1_player1_id=ta_mems[1].id,
                            p1_player2_id=ta_mems[2].id,
                            p2_player1_id=tb_mems[1].id,
                            p2_player2_id=tb_mems[2].id,
                        ),
                        Match(
                            tournament_id=tourn.id,
                            category_id=cat_tl.id,
                            group_id=grp.id,
                            parent_match_id=tie.id,
                            round=1,
                            match_number=3,
                            rubber_type="doubles_2",
                            rubber_number=3,
                            match_type="rubber",
                            p1_player1_id=ta_mems[3].id,
                            p1_player2_id=ta_mems[4].id,
                            p2_player1_id=tb_mems[3].id,
                            p2_player2_id=tb_mems[4].id,
                        ),
                    ]
                )

    # 6. Boys U-18 Singles (4)
    jr_parts = [
        Participant(
            tournament_id=tourn.id,
            category_id=cat_jr.id,
            player_id=pl.id,
            name=pl.name,
            seed=idx + 1,
        )
        for idx, pl in enumerate(junior_players)
    ]
    db.session.add_all(jr_parts)
    db.session.flush()
    _persist(cat_jr, "single_elimination", jr_parts)
    db.session.flush()

    # Complete all 9 Team League group-stage ties on Day 1..Day 2 and start Knockouts
    tl_group_ties = (
        Match.query.filter_by(category_id=cat_tl.id, parent_match_id=None, match_type="group_stage")
        .order_by(Match.match_number)
        .all()
    )
    for idx, g_tie in enumerate(tl_group_ties):
        g_day = start_d if idx < 4 else (start_d + timedelta(days=1))
        day_slot = idx if idx < 4 else (idx - 4)
        s_dt = datetime(g_day.year, g_day.month, g_day.day, 8 + day_slot * 2, 0)
        e_dt = s_dt + timedelta(minutes=45)
        g_tie.status = "completed"
        g_tie.winner_id = g_tie.participant1_id
        g_tie.score1 = "13"
        g_tie.score2 = "8"
        g_tie.scheduled_date = g_day
        g_tie.scheduled_time = s_dt
        g_tie.scheduled_end_time = e_dt
        g_tie.actual_end_time = e_dt
        g_tie.completed_at = e_dt
        g_tie.court_name = "Court 1"
        for r_idx, rb in enumerate(g_tie.sub_matches):
            rb.status = "completed"
            rb.winner_id = g_tie.participant1_id if r_idx != 1 else g_tie.participant2_id
            rb.score1 = "4" if r_idx != 1 else "3"
            rb.score2 = "3" if r_idx != 1 else "4"
            rb.scheduled_date = g_day
            rb.scheduled_time = s_dt
            rb.scheduled_end_time = e_dt
            rb.actual_end_time = e_dt
            rb.completed_at = e_dt
            rb.court_name = f"Court {(r_idx % 3) + 1}"

    db.session.flush()
    preview = GroupStageFormat.get_knockout_qualification_preview(cat_tl)
    slots_needed = preview.get("lucky_loser_slots_needed", 0)
    ll_candidates = preview.get("lucky_loser_candidates", [])
    ll_ids = (
        [c["participant_id"] for c in ll_candidates[:slots_needed]] if slots_needed > 0 else None
    )
    ko_matches_data = GroupStageFormat.generate_knockout_from_groups(cat_tl, lucky_loser_ids=ll_ids)
    for m_data in ko_matches_data:
        sub_rubbers = m_data.pop("sub_matches", None)
        ko_m = Match(**m_data, tournament_id=tourn.id)
        db.session.add(ko_m)
        if sub_rubbers:
            db.session.flush()
            for s_data in sub_rubbers:
                s_data["parent_match_id"] = ko_m.id
                s_data["category_id"] = cat_tl.id
                db.session.add(Match(**s_data, tournament_id=tourn.id))
    db.session.commit()

    sched_res = auto_schedule_tournament(tourn.id)
    feas_res = validate_schedule_feasibility(tourn.id)

    return {
        "tournament_id": tourn.id,
        "slug": tourn.url_slug,
        "scheduled": sched_res.get("scheduled", 0),
        "feasible": feas_res.get("feasible", False),
        "hard_failures": feas_res.get("hard_failures", []),
        "categories": [cat_ms.id, cat_md.id, cat_ws.id, cat_xd.id, cat_tl.id, cat_jr.id],
    }


if __name__ == "__main__":
    app = create_app()
    with app.app_context():
        summary = seed_4day_all_scenarios_tournament()
        print("Created 4-day sample tournament:", summary)
