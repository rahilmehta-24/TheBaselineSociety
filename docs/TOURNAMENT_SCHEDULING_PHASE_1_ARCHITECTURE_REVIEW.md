# Baseline Society — Tournament Scheduling & Order of Play: Phase 1 Architecture Review

> **Scope:** Read-only Phase 1 Architecture Review (`docs/TOURNAMENT_SCHEDULING_PHASE_1_ARCHITECTURE_REVIEW.md`). No source code, database schemas, migrations, tests, or configurations were modified.

---

## 1. Executive Summary

Baseline Society already has a **single-pass, tournament-wide constraint scheduler** (`auto_schedule_tournament(tournament_id)` in `app/services/scheduling/engine.py`) backed by multi-day/per-court windows, independent changeover and player rest buffers, progression profiles (`championship`, `early_completion`, `organizer`), basic team-tie simultaneous rubber placement, feasibility validation (`validate_schedule_feasibility`), Order of Play hydration (`get_order_of_play`, `get_category_order_of_play`), and live operational helpers (`apply_weather_delay`, `reassign_match_court`, `shift_unplayable_to_next_day`, `publish_next_day_order_of_play`).

However, several requirements in the full target specification are **partially implemented** or **missing**:
- **Fixed vs. Dynamic Recovery:** Recovery currently uses fixed buffer constants (`min_rest_minutes`, `sf_final_rest_minutes`, `league_ko_gap_minutes`, `third_place_gap_minutes`) rather than dynamic workload-based recovery over a rolling window.
- **No `team_next_available` Tracker:** Team availability is inferred only from individual participant keys when lineups are filled; when fewer courts than rubbers exist (`len(allowed_courts) < k_rubbers`), `engine.py` falls back to sequential staggering and does not enforce configurable team scheduling modes (`always_simultaneous`, `simultaneous_preferred`, `always_sequential`).
- **Missing Optional Stage Windows & Active Days:** `Category` has `start_date`/`end_date`/`daily_schedule`, but there is no optional per-stage window model (`Group Stage`, `Quarterfinals`, `Semifinals`, `Final`) or `active_days` skip-list.
- **Hard Overflow vs. Unscheduled Queue:** When matches cannot fit inside `target_days`, `engine.py` places them in `overflow=True` on `fb_day` rather than leaving them in an unscheduled queue with structured conflict explanations; `shift_unplayable_to_next_day` can also extend `tournament.end_date`.
- **Finale Capacity Reservation & Draft/Publish Concurrency:** Finals are prioritized via `match_priority_key` and `last_final_end_on_day`, not via upfront finale-day capacity reservation; `Tournament` lacks `schedule_version` optimistic concurrency.

**Conclusion:** The existing architecture is well-structured and **supports incremental enhancement** across Phases 2–9 without requiring a ground-up rewrite.

---

## 2. Existing Architecture Inventory

| Layer | File / Module | Key Symbols / Responsibilities |
| --- | --- | --- |
| **Scheduling Engine** | `app/services/scheduling/engine.py` | `auto_schedule_tournament`, `auto_schedule_category`, `apply_weather_delay`, `reassign_match_court`, `publish_next_day_order_of_play`, `shift_unplayable_to_next_day` |
| **Shared Primitives** | `app/services/scheduling/common.py` | `parse_time_str`, `_get_tournament_now`, `get_court_names_list`, `get_court_windows`, `get_tournament_daily_schedule`, `get_participant_player_keys`, `_get_rubber_player_keys` |
| **Progression & Windows** | `app/services/scheduling/progression.py` | `detect_progression_violations`, `enforce_order_of_play_day_progression`, `check_match_progression_allowed`, `_get_category_days`, `_get_category_day_window`, `_get_category_profile` |
| **Feasibility Validator** | `app/services/scheduling/feasibility.py` | `validate_schedule_feasibility` |
| **Order of Play** | `app/services/scheduling/order_of_play.py` | `get_order_of_play`, `get_category_order_of_play`, `extract_participant_players` |
| **Domain Models** | `app/domain/models/tournament.py`, `app/domain/models/match.py` | `Tournament`, `Category`, `TournamentSettings`, `Match`, `MatchAttachment`, `MatchScoreRevision` |
| **Format Engines** | `app/services/format_engine/` | `group_stage/`, `team_doubles_championship/`, `round_robin/`, `single_elimination/`, `double_elimination/` |
| **Controllers & Routes** | `app/web/controllers/tournament/scheduling.py` | `report_match_result`, `toggle_match_status`, `schedule_match`, `court_schedule`, `order_of_play` |
| **PDF Adapter** | `app/services/pdf/order_of_play_adapter.py` | Order of Play PDF rendering with sub-match rubber expansion |
| **Automated Tests** | `tests/test_scheduler_v9.py`, `tests/test_group_stage_workflow_upgrades.py`, `tests/test_team_league.py`, `tests/test_round_robin_tournament_design.py`, `tests/test_team_doubles_championship.py` | Scheduling, group stage, team league, round robin, and team doubles test suites |

---

## 3. Current Scheduling Workflow

### Execution Trace (`auto_schedule_tournament(tournament_id)`)
1. **Organizer Action:** Organizer triggers `POST /t/<slug>/order-of-play` (`action="reschedule_all"`) in `app/web/controllers/tournament/scheduling.py` (or category launch invokes `auto_schedule_tournament`).
2. **Progression Audit:** Calls `detect_progression_violations(tournament_id)` (read-only warning check).
3. **Config & Calendar Loading:** Builds `tournament_days` (`start_date..end_date`), `daily_schedules` (`get_tournament_daily_schedule`), `courts` (`get_court_names_list`), and gap constants (`court_buffer`, `player_rest_buffer`, `league_ko_gap`, `sf_final_rest`, `third_place_gap`, `presentation_gap`).
4. **Category Window Validation:** Intersects each category's `[start_date, end_date]` with `tournament_days` via `_get_category_days`. Records `INVALID_CATEGORY_WINDOW` or `CHAMPIONSHIP_FINAL_DAY_CONFLICT` in `hard_failures`.
5. **Match Loading & Freezing:** Queries top-level `Match` rows (`parent_match_id IS NULL`) with `sub_matches` eager-loaded. Separates `matches_to_schedule` (unlocked, non-bye, not in `ACTIVE_LOCKED_STATUSES`) from `frozen_matches`.
6. **Priority Sorting (`match_priority_key`):** Sorts by `(prof_prio, target_day_idx, category_id, type_prio, round, stage_sub, group_id, is_doubles, match_number, id)`.
7. **State Seeding:** Initializes `court_next_available`, `court_closing_dt`, `player_next_available`, `player_daily_count`, `player_cat_daily_count`, `round_ready_at`, `group_final_start_times`, `category_league_end_time`, and `last_final_end_on_day` from `frozen_matches` (using `actual_end_time` when available).
8. **Placement Loop:**
   - Resolves `target_days`, `earliest_time` (previous round + gap, 3rd-place gap, `grp.start_time`, `category_league_end_time + league_ko_gap`), and `allowed_courts` (`grp.assigned_courts` → `cat.court_names` → `courts`).
   - **Team Ties (`sub_matches`):** If `intra_disjoint` and `len(allowed_courts) >= k_rubbers`, places all rubbers at `sim_start` across `chosen_c`. Otherwise (`len(allowed_courts) < k_rubbers` or shared players), falls back to sequential staggering (`if not sim_placed:`).
   - **Standard Singles/Doubles:** Checks `default_max_daily` / `cat_max_daily`, selects `day` vs `evening` session, picks earliest valid court fitting `e_dt <= day_end_dt` and `court_closing_dt`, or places in `overflow=True` fallback (`fb_day`).
9. **Persistence:** Bulk-updates `Match` rows (`db.session.bulk_update_mappings`) and commits.

```mermaid
flowchart TD
    A[Organizer POST reschedule_all / Launch] --> B[auto_schedule_tournament]
    B --> C[Load Tournament, Categories, Courts, Daily Windows]
    C --> D[Validate Category Windows & Championship Final Day]
    D --> E[Load Top-Level Matches & Separate Frozen Matches]
    E --> F[Seed court_next_available & player_next_available]
    F --> G[Sort Pending Matches via match_priority_key]
    G --> H{Has sub_matches?}
    H -- Yes --> I{intra_disjoint & courts >= k_rubbers?}
    I -- Yes --> J[Place All Rubbers at sim_start]
    I -- No --> K[Stagger Rubbers Sequentially]
    H -- No --> L[Check Daily Limits & Session Window]
    L --> M[Place on Earliest Court or Overflow Fallback]
    J --> N[db.session.bulk_update_mappings + commit]
    K --> N
    M --> N
```

---

## 4. Database and Model Assessment

| Model (`Table`) | Key Scheduling Fields | Relationships | Constraints / Indexes | Limitations vs. Target Spec |
| --- | --- | --- | --- | --- |
| `Tournament` (`tournaments`) | `start_date`, `end_date`, `num_courts`, `court_names`, `court_operating_start/end`, `daily_operating_hours`, `avg_match_duration`, `court_buffer_minutes`, `min_rest_minutes`, `max_matches_per_player_day`, `timezone`, `court_availability`, `league_ko_gap_minutes`, `sf_final_rest_minutes`, `presentation_gap_minutes`, `third_place_gap_minutes`, `championship_final_court`, `published_order_days` | `categories`, `participants`, `matches`, `settings` | `url_slug` unique | Missing `finale_date`, `finale_start_time`, `finale_end_time`, `recovery_policy_json`, `blackout_periods_json`, `schedule_version`, `schedule_published_at` |
| `Category` (`categories`) | `start_date`, `end_date`, `start_time`, `end_time`, `daily_schedule`, `num_courts`, `court_names`, `start_date_time`, `avg_match_duration`, `preferred_start_day`, `pin_finals_to_last_day`, `scheduling_profile`, `is_championship`, `preferred_completion_day`, `qf_scheduling`, `sf_final_day`, `finals_final_day`, `max_matches_per_player_day`, `planning_duration_minutes`, `draw_published` | `participants`, `matches`, `groups` | FK `tournament_id` | Missing `active_days_json`, `preferred_courts`, `preferred_session`, `category_priority`, `recovery_override_json`, `team_scheduling_mode`, `stage_windows_json` |
| `Match` (`matches`) | `round`, `match_number`, `match_type`, `status`, `scheduled_time`, `scheduled_date`, `scheduled_end_time`, `is_not_before`, `court_name`, `completed_at`, `actual_start_time`, `actual_end_time`, `manual_lock`, `overflow`, `is_bye`, `lock_version`, `match_stage`, `is_final_group_round`, `parent_match_id`, `rubber_type`, `rubber_number`, `p1_player1_id..p2_player2_id` | `participant1`, `participant2`, `winner`, `sub_matches`, `p1_player1..p2_player2` | `idx_matches_category_round_num` | Missing `estimated_duration_minutes`, `actual_duration_minutes`, `rescheduling_history_json`, `unscheduled_reason`; `Match.lock_version` exists per match, not tournament-wide `schedule_version` |

---

## 5. Competition Format Assessment

1. **Group Stage + Knockout (`group_stage`):**
   - Generates `Group` rows, snake-distributes teams, creates round-robin ties + 3 child rubbers (`R1` Singles, `R2` Doubles 1, `R3` Doubles 2), tracks standings, and bridges qualifiers into Knockout (`knockout_bridge.py`).
   - *Gap:* `Group` and `Participant` scheduling assumes simultaneous placement only when `courts >= 3` and lacks `team_next_available` when lineups are pending.
2. **Team Doubles Championship (`team_doubles_championship`):**
   - Supported via `app/services/format_engine/team_doubles_championship/` with bucketed squads and parent/child rubber structures.
   - *Gap:* Same simultaneous/sequential mode configurability and pre-lineup conservative team tracker gaps as `group_stage`.
3. **Round Robin (`round_robin` / `doubles_round_robin`):**
   - Generates round-robin fixtures, score matrix, standings, and supports qualification → knockout progression.
   - *Gap:* Stage-specific window overrides between league and knockout rounds rely on `league_ko_gap` rather than explicit stage windows.
4. **Knockout / Single Elimination (`single_elimination`):**
   - Generates power-of-two brackets with byes (`is_bye`), seeding, walkover advancement, and `match_stage` (`quarterfinal`, `semifinal`, `final`, `third_place`).
   - *Gap:* Dependent matches (`participant1_id=None` / `participant2_id=None`) are still assigned placeholder time slots during initial scheduling rather than remaining strictly unscheduled until participants are confirmed (unless gated by progression).

---

## 6. Availability and Recovery Assessment

- **Court Availability (`court_next_available`):** Global across all categories per `(date, court_name)`, seeded from `frozen_matches` and `get_court_windows`, respecting `court_buffer`.
- **Player Availability (`player_next_available`):** Global across all categories using `get_participant_player_keys` and `_get_rubber_player_keys`, plus `player_daily_count` and `player_cat_daily_count`.
- **Team Availability (`team_next_available`):** **Missing as an explicit tracker.** If a team's rubbers have empty lineups (`p1_player1_id is None`), `_get_rubber_player_keys` falls back to `participant1_id`? (Only if `get_participant_player_keys` returns participant keys; otherwise team-level overlap before lineup confirmation is not explicitly isolated).
- **Recovery Model:** **Fixed recovery** (`min_rest_minutes=15`, `sf_final_rest_minutes=30`, `league_ko_gap_minutes=20`, `third_place_gap_minutes=30`). Uses `actual_end_time` when seeding `frozen_matches`, but does **not** dynamically calculate rest from cumulative duration, rolling workload windows, or match format weights.

---

## 7. Finale Scheduling Assessment

- **Implemented:** `Category.is_championship`, `Category.finals_final_day`, `Category.sf_final_day`, `Category.pin_finals_to_last_day`, `Tournament.championship_final_court` (`Court 1` preference), `last_final_end_on_day + presentation_gap`, and `CHAMPIONSHIP_FINAL_DAY_CONFLICT` check.
- **Missing:** Dedicated `finale_date` / finale operating hours distinct from `tournament.end_date`, upfront **protected slot reservation** (preventing ordinary earlier-priority matches from consuming finale slots), multi-final shared-player capacity pre-check, complete multi-rubber reservation check for Team Championship finals, and a Finale Capacity Report prior to publication.

---

## 8. Order of Play Assessment

- `get_order_of_play` (`app/services/scheduling/order_of_play.py`) is **strictly read-only on GET**, aggregates all top-level scheduled matches across categories, computes `unscheduled_count`, groups by date/court/time, includes `sub_matches_count` for team ties, and supports PDF export (`export.export_order_of_play_pdf`).
- `get_category_order_of_play` provides category-scoped Order of Play with `_incomplete_earlier_round` checks.
- **Gap:** `publish_next_day_order_of_play` gates on `validate_schedule_feasibility`, which is good, but there is no draft-vs-published snapshot separation (`schedule_version`) or dedicated unscheduled-match reason queue in the UI.

---

## 9. Weather and Rescheduling Assessment

- `apply_weather_delay`: Shifts `status == 'pending'` top-level matches and their `sub_matches` by `+delay_minutes`, setting `manual_lock = True`, preserving `completed` / `in_progress` matches.
  - *Limitation:* Simple uniform `+delay_minutes` shift; does **not** re-run global player recovery or court closing checks after shifting.
- `reassign_match_court`: Moves a match and its child rubbers to `new_court_name` (`manual_lock = True`).
  - *Limitation:* Does not validate player overlap, court changeover, or closing time on the target court.
- `shift_unplayable_to_next_day`: Moves overflow/pending matches to `from_date + 1`.
  - *Limitation:* Silently extends `tournament.end_date = next_day` (contradicting the strict boundary rule) and does not update `sub_matches` or re-check player recovery.

---

## 10. Requirement Coverage Matrix

| Area | Requirement | Current Implementation | Status | Evidence | Gap |
| --- | --- | --- | --- | --- | --- |
| Scheduling | Global single-pass scheduler | `auto_schedule_tournament` schedules all categories together | **IMPLEMENTED** | `app/services/scheduling/engine.py:43` | Needs dependency/deadline priority & no-overflow option |
| Categories | Independent date windows | `_get_category_days` & `_get_category_day_window` | **PARTIALLY IMPLEMENTED** | `app/services/scheduling/progression.py:293-354` | Missing `active_days` skip-list & `preferred_courts` |
| Stages | Optional stage windows | `Match.match_stage` exists, no stage window config | **MISSING** | `app/domain/models/match.py:40` | Add `stage_windows_json` + `window_resolver.py` |
| Dependencies | Qualification & round gating | `check_match_progression_allowed`, `detect_progression_violations` | **PARTIALLY IMPLEMENTED** | `app/services/scheduling/progression.py:29,252-290` | Scheduler still assigns slots to TBD knockout rounds |
| Players | Global conflict prevention | `player_next_available` across all categories | **IMPLEMENTED** | `app/services/scheduling/engine.py:291,323,401` | Needs dynamic recovery integration |
| Courts | Court conflict & closing check | `court_next_available` + `court_closing_dt` + `feasibility.py` | **IMPLEMENTED** | `app/services/scheduling/engine.py:267-290`; `feasibility.py:102-143` | Add maintenance/blackout windows & format support |
| Teams | Team availability tracker | None separate from player keys | **MISSING** | `app/services/scheduling/engine.py:291` | Add `team_next_available` tracker |
| Recovery | Dynamic workload recovery | Fixed `min_rest_minutes`, `sf_final_rest_minutes`, etc. | **PARTIALLY IMPLEMENTED** | `app/services/scheduling/engine.py:96-118` | Add `recovery.py` with rolling window & duration weights |
| Finale | Protected finale-day slots | `is_championship`, `finals_final_day`, `championship_final_court` | **PARTIALLY IMPLEMENTED** | `app/services/scheduling/engine.py:478-487,569` | Add upfront slot reservation & capacity report |
| Team ties | Simultaneous / sequential modes | Simultaneous only if `courts >= k_rubbers`, else stagger | **PARTIALLY IMPLEMENTED** | `app/services/scheduling/engine.py:575-770` | Support 3 configurable modes + 2-court same-start |
| Weather | Global rescheduling | `apply_weather_delay`, `reassign_match_court`, `shift_unplayable_to_next_day` | **PARTIALLY IMPLEMENTED** | `app/services/scheduling/engine.py:919-1115` | Revalidate recovery/courts; stop silent `end_date` extension |
| Order of Play | Consolidated schedule & PDF | `get_order_of_play`, `get_category_order_of_play`, PDF export | **IMPLEMENTED** | `app/services/scheduling/order_of_play.py:81,493` | Add Player/Team/Stage calendar views & Unscheduled queue |
| Publishing | Draft & publish workflow | `published_order_days`, `publish_next_day_order_of_play` | **PARTIALLY IMPLEMENTED** | `app/services/scheduling/engine.py:990` | Separate draft vs. published snapshot + `schedule_version` |
| Integrity | Atomic & concurrency-safe | `bulk_update_mappings` + `commit()`, `Match.lock_version` | **PARTIALLY IMPLEMENTED** | `app/services/scheduling/engine.py:881-884`; `match.py:39` | Add tournament `schedule_version` optimistic lock & audit log |
| Testing | Automated coverage | 54 tests in scheduler/RR/TDC + 25 in group stage/team league | **IMPLEMENTED** | `tests/test_scheduler_v9.py`, `tests/test_group_stage_workflow_upgrades.py` | Expand for dynamic recovery, 14-cat load, concurrency |

---

## 11. Risk and Gap Analysis

| Risk | Origin | Impact | Target Phase | Severity |
| --- | --- | --- | --- | --- |
| **Team rubbers staggered on 2 courts** | `engine.py:588` (`len(allowed_courts) >= k_rubbers`) | Causes R1/R2/R3 to get different start times when <3 courts exist | Phase 6 | **High** |
| **Fixed recovery ignores cumulative fatigue** | `engine.py:96-118` (`player_rest_buffer`) | Multi-category players get fixed 15m rest after marathon matches | Phase 4 | **High** |
| **Silent `tournament.end_date` extension on rollover** | `engine.py:1054` (`shift_unplayable_to_next_day`) | Violates hard tournament/category deadline boundaries | Phase 8 | **High** |
| **Weather delay & court reassignment skip revalidation** | `engine.py:919-987` | Can create court overlaps or closing-time violations | Phase 8 | **High** |
| **No upfront Finale-day capacity reservation** | `engine.py:478-487` | Ordinary matches can consume Finale-day court hours before finals are placed | Phase 5 | **Medium** |
| **Missing `schedule_version` optimistic lock** | `tournament.py` | Concurrent organizer edits can overwrite each other | Phase 7 | **Medium** |
| **Overflow fallback schedules past closing time** | `engine.py:859-880` | Masks capacity failures instead of surfacing unscheduled conflicts | Phase 3 | **Medium** |

---

## 12. Recommended Future Architecture & Integration

Keep `auto_schedule_tournament(tournament_id)` as the **single global orchestrator** and insert modular resolvers cleanly into its pipeline:
1. **`window_resolver.py` (Phase 3):** Resolves `Tournament → Category → Stage → Match` boundaries into a single `SchedulingWindow` object before slot search.
2. **`recovery.py` (Phase 4):** Replaces `end_dt + player_rest_buffer` with `calculate_player_recovery(player_id, history, upcoming_match, policy)` using actual completion times and rolling workload.
3. **Finale Reservation Pre-pass (Phase 5):** Reserves protected Finale-day slots before general slot assignment inside the same `auto_schedule_tournament` pass.
4. **`team_next_available` & Mode Switch (Phase 6):** Adds `team_next_available` and routes team ties through `always_simultaneous`, `simultaneous_preferred`, or `always_sequential`.

---

## 13. Phase-wise Implementation Mapping

| Requirement | Existing Component | Proposed Enhancement | Future Phase | Dependencies |
| --- | --- | --- | --- | --- |
| Category/Stage windows & court metadata | `Tournament`, `Category`, `Match` | Add `active_days_json`, `stage_windows_json`, `finale_date`, `schedule_version` | Phase 2 | Phase 1 |
| Hierarchical window & hard deadline enforcement | `progression.py`, `engine.py` | Add `window_resolver.py`, `unscheduled_reason`, post-schedule validator | Phase 3 | Phase 2 |
| Dynamic workload-based player recovery | `engine.py` (`player_next_available`) | Add `recovery.py` + `actual_duration_minutes` + override audit | Phase 4 | Phase 2, 3 |
| Protected Finale-day scheduling | `engine.py` (`_is_final_like`) | Reserve finale slots upfront + Finale Capacity Report | Phase 5 | Phase 3, 4 |
| Team-tie scheduling modes & `team_next_available` | `engine.py` (`sub_matches` block) | Support 3 modes + pre-lineup team availability | Phase 6 | Phase 3, 4 |
| Organizer Scheduling UI, Draft/Publish & Views | `scheduling.py`, templates | Config UI, multi-view calendar, unscheduled queue, optimistic locking | Phase 7 | Phase 2–6 |
| Live Weather, Overrun & Court Outage Revalidation | `apply_weather_delay`, `reassign_match_court` | Revalidate recovery/courts/sub_matches; remove silent `end_date` extension | Phase 8 | Phase 3–6 |
| Comprehensive & 14-Category Load Testing | `tests/test_scheduler_v9.py` | Full unit, integration, concurrency, and 14-category load benchmarks | Phase 9 | Phase 2–8 |

---

## 14. Recommended Implementation Sequence
1. **Phase 2 (Schema & Config)** → **Phase 3 (Global Constraints & Window Resolver)** → **Phase 4 (Dynamic Recovery)** → **Phase 5 (Finale Protection)** & **Phase 6 (Team-Tie Modes)** → **Phase 8 (Live Rescheduling)** → **Phase 7 (Organizer UI & Draft/Publish)** → **Phase 9 (Load & Regression Verification)**.
*(Implementing backend constraints and live revalidation before the full UI ensures every UI control sits on validated, atomic transitions.)*

---

## 15. Decisions Required Before Phase 2
1. **Finale-day requirement:** Mandatory vs. organizer-overrideable exception?
2. **Non-featured finals:** Only organizer-selected finals on Finale Day, or all finals?
3. **Team-tie default mode:** `simultaneous_preferred` globally, or strictly per-category choice?
4. **Delayed semi-final on Finale Day:** Auto-shift final later that day within closing hours vs. prompt organizer?
5. **Finale slot reservations:** Dynamic allocation within protected capacity vs. fixed court/time pre-locks?
6. **Dynamic recovery defaults:** Ship Baseline Society configurable defaults vs. require per-tournament setup?
7. **Publishing with unscheduled matches:** Block by default with authorized conflict-acknowledge override vs. hard block?

---

## 16. Final Phase 1 Conclusion

- **Already Working:** Single-pass `auto_schedule_tournament`, per-category date/time windows, per-court open/close windows, global `court_next_available` & `player_next_available`, progression violation detection, 4 competition format engines, Order of Play + PDF export, and 79 passing automated tests (`54` scheduler/RR/TDC + `25` group stage/team league).
- **Requires Enhancement:** Team-tie multi-court/2-court scheduling modes, hard category `end_date` enforcement (replacing silent overflow/extension), weather/court-reassignment revalidation, and schedule versioning.
- **Completely Missing:** Optional Stage-level windows, `team_next_available` tracker, dynamic workload-based recovery engine (`recovery.py`), upfront Finale-day capacity reservation, and the dedicated Schedule Configuration / Multi-View Preview / Unscheduled Queue UI.
- **Assessment:** The existing `app/services/scheduling/` architecture is modular and cleanly separated; **incremental enhancement across Phases 2–9 is recommended**—no ground-up rewrite is needed.
