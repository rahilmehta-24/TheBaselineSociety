# Baseline Society — Tournament Scheduling Logical Verification Report

> **Scope:** Verification-only audit (`docs/TOURNAMENT_SCHEDULING_LOGICAL_VERIFICATION_REPORT.md`). Zero modifications were made to application source code, database schemas, migrations, configurations, or existing tests. All live scenario and scale tests ran in an isolated `sqlite:///:memory:` database (`TESTING=True`).

---

## 1. Executive Summary

- **Overall Logical Correctness:** The core global scheduler (`auto_schedule_tournament` in `app/services/scheduling/engine.py`) is **architecturally sound for single-pass multi-category scheduling** and scales cleanly (`0.329s`, `18` SQL queries for `1,000` matches). Global court/player overlap prevention, independent category date/time windows, progression gating, and completed/locked match preservation work well in standard flows.
- **Major Risks Identified:**
  1. **Manual Scheduling Bypasses All Validation (`Critical`):** `schedule_match` (`app/web/controllers/tournament/scheduling.py:381-434`) commits arbitrary times without checking court overlap, player overlap, category/tournament bounds, or closing times.
  2. **Silent Boundary Violations on Overflow & Rollover (`High`):** `engine.py:859-880` schedules unplaceable matches into `overflow=True` past closing times (wrapping past midnight in 1,000-match capacity overflow), and `shift_unplayable_to_next_day` (`engine.py:1054-1055`) silently mutates `tournament.end_date`.
  3. **2-Court Team Ties Stagger Rubbers & Pre-Lineup Team Availability Gap (`High`):** `engine.py:588` skips simultaneous placement when `len(allowed_courts) < k_rubbers` (verified in Scenario 4: `09:00`, `09:00`, `10:06`), and no `team_next_available` tracker exists before lineups are confirmed.
  4. **Fixed Recovery & No Rolling Workload (`High`):** Recovery uses fixed constants (`min_rest_minutes`, `sf_final_rest_minutes`) rather than dynamic workload/duration-based recovery.
  5. **`simulate_duration_sweep` Commits Side Effects (`Medium`):** `feasibility.py:165-181` claims not to alter the persisted schedule permanently, yet calls `auto_schedule_tournament`, which commits to DB (`engine.py:884`).
  6. **Weather Delay & Court Reassignment Skip Conflict Revalidation (`High`):** `apply_weather_delay` (`engine.py:919-953`) and `reassign_match_court` (`engine.py:956-987`) mutate `Match` rows without checking downstream court/player overlaps or closing times.
- **Phase 2 Readiness:** **READY FOR PHASE 2 WITH DOCUMENTED RISKS.**

---

## 2. Verification Coverage

| Metric | Count |
| --- | ---: |
| **Total Checklist Items Evaluated** | **112** |
| **PASS** | 46 |
| **PARTIAL** | 29 |
| **FAIL** | 11 |
| **NOT IMPLEMENTED** | 26 |
| **NOT VERIFIED** | 0 |
| **NOT APPLICABLE** | 0 |

---

## 3. Detailed Checklist Results

### Section 2 — Tournament & Category Scheduling Logic
| ID | Requirement | Status | Actual Behavior & Explanation | Evidence |
| --- | --- | --- | --- | --- |
| S2.01 | Tournament start/end dates respected | **PARTIAL** | `auto_schedule_tournament` builds `tournament_days = [start_d..end_d]`, but `shift_unplayable_to_next_day` can extend `tournament.end_date`. | `engine.py:74-80, 1054-1055` |
| S2.02 | No match outside tournament dates without exception | **PARTIAL** | `auto_schedule_tournament` clamps to `tournament_days`, except `schedule_match` allows any date. | `engine.py:74-80`; `scheduling.py:418` |
| S2.03 | Independent category scheduling window | **PASS** | Verified in Scenario 1 (Cat A `Jan 1-5`, Cat B `Jan 3-7`, Cat C `Jan 5-7`). | `progression.py:293-312` |
| S2.04 | Category start/end inside tournament dates | **PASS** | `_get_category_days` intersects with `tournament_days` and emits `INVALID_CATEGORY_WINDOW` on mismatch. | `progression.py:301-312`; `engine.py:130-143` |
| S2.05 | Different categories run simultaneously | **PASS** | Verified in Scenario 1 (Cat A on `C1` and Cat D on `C2` both at `09:00` on `Jan 1`). | `engine.py:820-853` |
| S2.06 | Category restrictions don't block others | **PASS** | `cat_days_cache[cat.id]` and `allowed_courts` are resolved per match. | `engine.py:459, 553-566` |
| S2.07 | Category-specific courts & hours respected | **PASS** | Uses `cat.court_names`, `cat.daily_schedule`, `cat.start_time`/`end_time`. | `engine.py:562-566`; `progression.py:315-354` |
| S2.08 | Inactive days, holidays, blackouts, maintenance | **NOT IMPLEMENTED** | Only `d_start >= d_end` (`day_closed_flags`) exists; no `active_days` skip-list, blackout, or court maintenance windows. | `engine.py:271-280`; `tournament.py:175-183` |
| S2.09 | Match duration, end time, court buffers, closing time | **PARTIAL** | Enforced in primary loop (`e_dt <= day_end_dt` & `court_closing_dt`), but bypassed in `overflow` fallback. | `engine.py:846-880` |
| S2.10 | Conflict reported; no silent extension | **FAIL** | Overflow fallback places unplaceable matches past closing time (`overflow=True`, `feasible=False`) instead of leaving them unscheduled with reasons. | `engine.py:859-880`; Scenario 7 |

### Section 3 — Global Player Availability
| ID | Requirement | Status | Actual Behavior & Explanation | Evidence |
| --- | --- | --- | --- | --- |
| S3.01 | No simultaneous player matches across categories/formats | **PASS** | `player_next_available` keys `player_<id>` / `name_<str>` globally across all categories. | `engine.py:291, 401-404`; `common.py:158-197` |
| S3.02 | Doubles partners checked independently | **PASS** | `get_participant_player_keys` extracts both `player_id` and `player2_id` (or splits `/` / `&`). | `common.py:165-197` |
| S3.03 | Completed & `actual_end_time` seeded | **PASS** | `frozen_matches` seeds `player_next_available` using `fm.actual_end_time or fm.scheduled_end_time`. | `engine.py:312-330` |
| S3.04 | Daily player & category limits enforced | **PASS** | `player_daily_count` & `player_cat_daily_count` checked before placement. | `engine.py:789-798` |
| S3.05 | Manual scheduling / reassignment / weather revalidate players | **FAIL** | `schedule_match`, `reassign_match_court`, and `apply_weather_delay` do **not** check `player_next_available` or overlaps. | `scheduling.py:384-434`; `engine.py:919-987` |
| S3.06 | Suspended matches don't release player availability | **PARTIAL** | `in_progress` is in `ACTIVE_LOCKED_STATUSES` and seeded if `scheduled_time` exists; no explicit `suspended` status exists. | `engine.py:40, 187-193` |

### Section 4 — Dynamic Player Recovery Logic
| ID | Requirement | Status | Actual Behavior & Explanation | Evidence |
| --- | --- | --- | --- | --- |
| S4.01 | Recovery per player & from `actual_end_time` | **PASS** | Computed per `pk` from `fm.actual_end_time` in `frozen_matches` (verified in Scenario 5). | `engine.py:312-330`; Scenario 5 |
| S4.02 | Dynamic workload (duration, rolling window, format weights) | **NOT IMPLEMENTED** | Only fixed buffers (`min_rest_minutes`, `sf_final_rest_minutes`, `league_ko_gap_minutes`, `third_place_gap_minutes`) exist. | `engine.py:96-118` |
| S4.03 | Category recovery overrides & audit overrides | **NOT IMPLEMENTED** | No `recovery_override_json` on `Category` or recovery override endpoint/audit. | `tournament.py:120-203` |
| S4.04 | Court availability never overrides player recovery | **PASS** | `s_dt = max(s_dt, player_next_available[pk])` is enforced even when a court is free earlier. | `engine.py:840-845` |

### Section 5 — Court Availability & Resource Management
| ID | Requirement | Status | Actual Behavior & Explanation | Evidence |
| --- | --- | --- | --- | --- |
| S5.01 | Global court availability, operating hours, buffers | **PASS** | `court_next_available` & `court_closing_dt` tracked globally per `(day, court)`. | `engine.py:267-290, 396-399`; `feasibility.py:102-143` |
| S5.02 | Court maintenance, blackouts, format restrictions | **NOT IMPLEMENTED** | `court_availability` JSON supports only `open`/`close` times, not maintenance windows or supported formats. | `common.py:76-105` |
| S5.03 | Court reassignment & outage revalidation | **FAIL** | `reassign_match_court` assigns `new_court_name` without checking destination court conflicts or closing time. | `engine.py:956-987` |

### Section 6 & 7 — Competition Formats, Progression & Team Ties
| ID | Requirement | Status | Actual Behavior & Explanation | Evidence |
| --- | --- | --- | --- | --- |
| S6.01 | Group Stage, Round Robin, Single Elim, Team Doubles generation | **PASS** | All 4 format engines exist and pass existing format tests (`54` + `25` tests passing). | `app/services/format_engine/` |
| S6.02 | Dependent TBD knockout matches not prematurely playable | **PARTIAL** | `check_match_progression_allowed` blocks starting TBD/earlier-round matches, but `auto_schedule_tournament` still schedules TBD matches (`participant1_id=None`). | `progression.py:252-290`; `engine.py:180-186` |
| S7.01 | 3 Team scheduling modes (`always_simultaneous`, `simultaneous_preferred`, `always_sequential`) | **NOT IMPLEMENTED** | Only hardcoded simultaneous (`len(allowed_courts) >= k_rubbers`) or sequential fallback exists; 2-court ties stagger `R3`. | `engine.py:588, 666`; Scenario 4 |
| S7.02 | `team_next_available` independent from players | **NOT IMPLEMENTED** | No `team_next_available` tracker; unallotted ties have empty `_get_rubber_player_keys` and can overlap. | `engine.py:291, 580-585`; `common.py:200-215` |
| S7.03 | Parent tie does not reserve an extra court | **PARTIAL** | `commit_placement` sets `chosen_c[0]` on parent match but does not add a separate court slot beyond `sub_matches` loop. | `engine.py:632-651` |

### Section 8 & 9 — Semifinal/Final Progression & Finale-Day Scheduling
| ID | Requirement | Status | Actual Behavior & Explanation | Evidence |
| --- | --- | --- | --- | --- |
| S8.01 | SF-to-Final rest & 3rd-place gap enforced | **PASS** | `sf_final_rest` (30m) and `third_place_gap` (30m) enforced via `round_ready_at` and `earliest_time`. | `engine.py:514-530` |
| S9.01 | Featured finals & `finals_final_day` priority | **PARTIAL** | `is_championship`, `finals_final_day`, `championship_final_court` exist, but no upfront slot reservation or Finale Capacity Report. | `engine.py:146-159, 478-487, 569` |
| S9.02 | Separate `finale_date` & presentation/prize buffers | **PARTIAL** | `presentation_gap` exists between finals on same day, but finale is hardcoded to `tournament_days[-1]`. | `engine.py:425-426, 838-839` |

### Section 10, 11, 12, 13 & 14 — Order of Play, Weather, Overrides & Data Integrity
| ID | Requirement | Status | Actual Behavior & Explanation | Evidence |
| --- | --- | --- | --- | --- |
| S10.01 | Consolidated global & category Order of Play + PDF | **PASS** | Read-only hydration in `order_of_play.py` + PDF adapter; agrees with DB `Match` rows. | `order_of_play.py:81, 493` |
| S10.02 | Draft vs. Published snapshot separation | **PARTIAL** | `published_order_days` gates day visibility, but `auto_schedule_tournament` mutates live `Match` rows directly. | `engine.py:881-884, 990-1045` |
| S11.01 | Weather delay & live ops preserve completed/locked matches | **PARTIAL** | `apply_weather_delay` filters `Match.status == "pending"`, but skips global recovery/closing revalidation. | `engine.py:919-953` |
| S12.01 | Manual edits validated & concurrency-safe | **FAIL** | `schedule_match` has zero conflict validation; `Tournament` lacks `schedule_version` optimistic lock. | `scheduling.py:381-434` |
| S14.01 | `simulate_duration_sweep` non-mutating | **FAIL** | Calls `auto_schedule_tournament` which commits to DB despite docstring claiming non-mutation. | `feasibility.py:165-181` |

---

## 4. Scenario Execution Results

| Scenario | Execution Mode | Expected Result | Actual Result | Status |
| --- | --- | --- | --- | --- |
| **Test 1: Multi-category (5 cats, shared player, 3 courts)** | **Executed** (`:memory:`) | Independent windows, global player availability, no court overlaps | `5` scheduled, `feasible=True`, `failures=[]`. Cat A `Jan 1 09:00 C1`, Cat D `Jan 1 09:00 C2`, Cat E `Jan 2 09:00 C1`, Cat B `Jan 3 09:00 C1`, Cat C `Jan 5 09:00 C1` | **PASS** |
| **Test 2: Group Stage to Knockout** | **Executed** (`pytest`) | Valid progression, qualification, knockout generation | `test_group_stage_workflow_upgrades.py` + `test_team_league.py` (`25 passed`) + `test_scheduler_v9.py` (`39 passed`) | **PASS** |
| **Test 3: Multiple Finals (shared player)** | **Traced** | Dynamic recovery + finale slot reservation | `last_final_end_on_day + presentation_gap` & `player_next_available` prevent overlap; fixed rest only, no upfront slot reservation | **PARTIAL** |
| **Test 4: Team Doubles (3 rubbers, 2 courts)** | **Executed** (`:memory:`) | Configurable simultaneous vs. sequential mode | `[(1, '09:00', 'C1'), (2, '09:00', 'C2'), (3, '10:06', 'C1')]` — R3 staggered; no mode switch or `team_next_available` | **PARTIAL** |
| **Test 5: Actual Match Overrun** | **Executed** (`:memory:`) | Next match recalculated from `actual_end_time` (`10:45`) | Next match (`m2`, Round 2 final) scheduled at `11:15` (`10:45 + 30m sf_final_rest`) | **PASS** |
| **Test 6: Weather Disruption** | **Executed** (`pytest`) + **Traced** | Pending shifted, completed preserved, global revalidation | `test_97_weather_delay_shifts_pending` passes, but `apply_weather_delay` does not revalidate closing times or player overlaps | **PARTIAL** |
| **Test 7: Strict Category Deadline** | **Executed** (`:memory:`) | Unscheduled conflicts with reasons; no overflow past closing | `overflow=3, unscheduled=0, feasible=False` — placed at `10:06`, `11:12`, `12:18` past `11:00` closing | **FAIL** |
| **Test 8: Regeneration & Manual Locks** | **Executed** (`pytest`) | Locked & completed matches preserved | `test_86` passes; `ACTIVE_LOCKED_STATUSES` & `manual_lock` preserved | **PASS** |
| **Test 9: Concurrent Organizer Operations** | **Traced** | Optimistic concurrency prevents lost updates | `Tournament` has no `schedule_version`; `schedule_match` ignores `lock_version` | **FAIL** |
| **Test 10: Order of Play & PDF Consistency** | **Executed** (`pytest`) | DB, global OOP, category OOP, PDF agree | `test_109` & `test_12` pass; read-only hydration matches DB | **PASS** |

---

## 5. Section 16 — Scale & Performance Benchmark Results

Executed in isolated `sqlite:///:memory:` across 10 categories, 8 courts (`08:00–20:00`), 7 days, `avg_match_duration=45m`, `court_buffer=5m`:

| Matches ($N$) | Schedule Time | Schedule SQL Queries | Validation Time | Validation SQL Queries | Scheduled | Overflow | Feasible |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | :---: |
| **100** | `0.053s` | `17` | `0.007s` | `3` | `100` | `0` | `True` |
| **250** | `0.039s` | `17` | `0.009s` | `3` | `250` | `0` | `True` |
| **500** | `0.104s` | `17` | `0.017s` | `3` | `500` | `0` | `True` |
| **1,000** | `0.329s` | `18` | `0.035s` | `3` | `1000` | `328` | `False` |

*Finding:* Query complexity is **O(1)** (`17–18` queries) due to eager loading and `bulk_update_mappings`. At `N=1000` (exceeding `672` slot capacity), `overflow` wrapped past `20:00` into `00:10–04:20` of the next day.

---

## 6. Critical Logical Bugs (Prioritized)

1. **[Critical] Unvalidated Manual Scheduling (`scheduling.py:381-434`):** `schedule_match` commits arbitrary `scheduled_time` without checking court overlaps, player overlaps, category bounds, or closing times.
2. **[High] Unconstrained Overflow Placement & `end_date` Mutation (`engine.py:859-880, 1054-1055`):** `engine.py` schedules overflow matches past midnight instead of leaving them in an unscheduled queue, and `shift_unplayable_to_next_day` mutates `tournament.end_date`.
3. **[High] 2-Court Team Tie Staggering & Missing `team_next_available` (`engine.py:588, 666`):** Teams with `<3` courts stagger rubbers; unconfirmed lineups have no team-level overlap protection.
4. **[High] Live Rescheduling Skips Global Revalidation (`engine.py:919-987`):** `apply_weather_delay` and `reassign_match_court` do not revalidate recovery or court closing/overlaps.
5. **[Medium] `simulate_duration_sweep` Mutates DB (`feasibility.py:165-181`):** Calls `auto_schedule_tournament` directly, committing changes instead of rolling back.

---

## 7. Missing Business Rules (Require Confirmation)
1. Finale-day mandatory vs. exception override policy.
2. Whether non-featured category finals are pinned to Finale Day.
3. Default Team-tie scheduling mode (`always_simultaneous`, `simultaneous_preferred`, `always_sequential`).
4. Delayed semi-final on Finale Day behavior (auto-shift vs. organizer prompt).
5. Finale slot reservation method (dynamic protected capacity vs. fixed pre-locks).
6. Dynamic recovery thresholds & rolling window defaults.
7. Publication policy when unscheduled matches remain.

---

## 8. Existing Functionality That Must Be Preserved
- `auto_schedule_tournament` O(1) SQL batching (`17–18` queries) and `joinedload`/`selectinload` patterns.
- `ACTIVE_LOCKED_STATUSES` & `manual_lock` preservation (`test_86`).
- `actual_end_time` seeding on `frozen_matches`.
- Read-only `get_order_of_play` & `get_category_order_of_play` hydration.
- All `54` passing scheduler/RR/TDC tests and `25` passing group-stage/team-league tests.

---

## 9. Phase 2 Readiness & Final Recommendation

- **Must Resolve Before/At Start of Phase 2:** Finalize the 7 policy decisions (Section 7); fix `simulate_duration_sweep` transaction rollback if kept active.
- **Address in Phase 2–3:** Schema extensions (`finale_date`, `active_days_json`, `stage_windows_json`, `schedule_version`), `window_resolver.py`, replace overflow-past-midnight with structured `unscheduled_reason` queue, and add validation to `schedule_match`.
- **Address in Phase 4–8:** Dynamic recovery (`recovery.py`), upfront finale reservation, `team_next_available` + 3 team-tie modes, and global revalidation in `apply_weather_delay` / `reassign_match_court` / `shift_unplayable_to_next_day`.

### Final Recommendation: **READY FOR PHASE 2 WITH DOCUMENTED RISKS**
The existing `app/services/scheduling/` engine is fast (`0.33s` at 1,000 matches), modular, and already enforces global court/player availability and category date intersections. Proceeding incrementally from Phase 2 onward—while fixing the 6 documented bugs in their mapped phases—is safe and avoids a risky rewrite.
