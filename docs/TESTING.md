# The Baseline Society — Quality Assurance & Testing Strategy (TESTING.md)

**Document Status:** Approved  
**Source of Truth:** Inherits from [`INTEGRATIONS.md`](file:///Users/rahilmehta24/VS_Code/Projects/TheBaselineSociety/docs/INTEGRATIONS.md), [`ARCHITECTURE.md`](file:///Users/rahilmehta24/VS_Code/Projects/TheBaselineSociety/docs/ARCHITECTURE.md), and [`FEATURES.md`](file:///Users/rahilmehta24/VS_Code/Projects/TheBaselineSociety/docs/FEATURES.md)  
**Test Framework:** `pytest` / Python Standard Library `unittest`  
**Active Test Suite:** 443 Automated Tests Collected Across 57 Modules  
**Last Updated:** December 2026  

---

## 1. Testing Philosophy & Standards

To guarantee enterprise-grade stability during high-stakes tournament finals, The Baseline Society enforces three core testing tenets:

1. **Real Database Isolation:** Unit and integration tests avoid fragile, unrealistic database mocks. Every test suite provisions an isolated, temporary SQLite database file via `tempfile.mkstemp()`, builds tables via `db.create_all()`, and executes live queries, transactions, and cascades.
2. **Deterministic Mathematical Verification:** Bracket geometries, power-of-2 Bye allocations, rubber summation math ($T=7$), and cumulative group standings are asserted with exact expected numeric outputs.
3. **Strict Regression Gates:** No code is committed to `main` or `uat` without 100% pass rates across all test suites and zero linter warnings.

---

## 2. Test Suite Inventory

The automated test suite spans **57 test modules** (`443` collected tests) including Group Stage, Team Doubles Championship, Scheduling, Leaderboard, Profile Unification, PDF, Security, and RBAC suites:

```
tests/
├── test_group_stage_workflow_upgrades.py # Dynamic K=S+2D splits, ballot chit checkpoints, setup lock, 3-tab UI & save-score-progress
├── test_team_doubles_championship.py     # 3-player squad championship, buckets, Dummy slot, Chit/OUT & stage scoring
├── test_group_structure_and_lucky_losers.py # Group split recommendation & Lucky Loser normalization
├── test_team_league.py                   # Group stage, rubber math, drafts, schedulers
├── test_round_robin_tournament_design.py # Round robin matrix scoring & standings
├── test_round_robin_groups_and_swap.py   # RR group allocation & player swapping before fixture generation
├── test_round_robin_points_and_standings.py # RR points & tiebreaker standings
├── test_traditional_sets_scoring.py      # Traditional sets, 7-pt/10-pt tiebreak rules & PDF score boxes
├── test_scheduler_v9.py                  # Scheduler v9 windows, order of play & conflict checks
├── test_order_of_play_modes.py           # Manual, dynamic, and order_of_play modes
├── test_order_of_play_redesign.py        # Timeline view, court lane tracking, round column & locked pills
├── test_knockout_half_timings.py         # Separate top/bottom half scheduling windows for KO Round 1
├── test_leaderboard_points.py            # Draw-size-scaled leaderboard point calculations
├── test_profile_unification.py           # Guest history claiming & account merging
├── test_database_standardization.py      # Model @validates normalization & uppercase player names
├── test_bulk_brackets_and_pdf_export.py  # Bulk bracket generation & combined PDF export
├── test_draw_d_slots.py                  # D. slot rendering & management for unseeded byes
├── test_partner_validation.py            # Doubles partner validation & duplicate checks
├── test_edit_entrant.py                  # Edit participant functionality in category management
├── test_tournament_analytics.py          # Stage/division analytics & cash payment tracking
├── test_player_profile_analytics.py      # Player profile & dashboard analytics, splits, scorelines & PII gating
├── test_format_rules_alignment.py        # Role-gated format options & rulebook alignment
├── test_format_scoring_isolation.py      # Per-format scoring rule isolation
├── test_security_remediation.py          # BOLA / IDOR protection, JWT tokens
├── test_migrations.py                    # Alembic migration integrity, SQLite batch mode
├── test_draw_pdf_export.py               # Bracket PDF rendering, RR matrix & ETag caching
├── test_order_of_play_pdf_export.py      # Daily court schedule PDF generation
├── test_participants_pdf_export.py       # Player rosters & check-in PDF exports
├── test_admin_approval_box.py            # Registration verification & payment transitions
├── test_rbac.py                          # RBAC roles, staff delegation, PIN, anti-conflict, locking
└── ... (28 additional integration, academy, registration, mobile API & UI suites)
```

### 2.1 Detailed Module Breakdown

#### 2.1.0 `test_group_stage_workflow_upgrades.py`
End-to-end verification of the streamlined Group Stage + Knockout workflow:
* `test_01_dynamic_singles_doubles_split_and_rubbers`: Verifies `derive_team_rubber_split` ($K = S + 2D$), custom tie clinch target calculation, dynamic rubber generation, and zero-dummy-data enforcement.
* `test_02_save_draft_progress_per_card_and_group_swaps_and_public_lock`: Verifies per-card ballot chit draft saving (`save_team_draft_progress`), reversible setup jumps while in `setup`, automatic setup locking upon `start_category`, and non-admin hiding on public views.
* `test_03_remove_under_dev_tag_and_enrolled_players_grouped`: Confirms removal of placeholder tags and verifies `Enrolled Players` grouping by athlete with `Sr. No`.
* `test_04_unified_tabs_fixtures_visible_and_tie_score_progress`: Verifies unified 3-tab Group Stage layout for admins (`1. Squads & Tiers`, `2. Lineups & Score Progress`, `3. Knockouts & Finals`), visible fixtures on `All Groups`, custom `2S + 2D` rubber labels, and JSON tie `save-score-progress` (partial progress, 3–3 tiebreak requirement, and tie clinch auto-winner).
* `test_05_create_and_manage_live_formula_preview`: Confirms `createLiveFormulaBox` / `manageLiveFormulaBox` and 1-player-per-match slot previews render properly.

#### 2.1.1 `test_team_league.py`
Comprehensive verification of the Group Stage Team League engine:
* `test_01_rubber_scoring_default_t7`: Validates summation rule ($G_1 + G_2 = 7$) and 3–3 tiebreak deciding game.
* `test_02_rubber_scoring_dynamic_t5_and_t9`: Tests alternative game totals.
* `test_03_team_fixture_status_first_to_11`: Validates 21-game total and first-to-11 tie win condition.
* `test_04_auto_create_teams_mode_b`: Verifies balanced distribution of 1 player from each of the 5 skill tiers into teams.
* `test_05_fixture_generation_with_3_rubbers`: Validates round-robin team tie generation and child rubber creation.
* `test_06_head_to_head_group_standings`: Verifies Head-to-Head is the primary tiebreaker for equal wins.
* `test_07_knockout_unified_ranking_and_seeding`: Validates group promotion into knockout stages.
* `test_08_manual_chit_draw_duplicate_prevention`: Proves Mode A blocks duplicate player drafting.
* `test_09_scheduler_respects_group_start_timing`: Verifies court scheduler synchronizes child rubbers with group session hours.
* `test_14_rubber_reporting_summation_rule`: Enforces HTTP report endpoint rejection of non-7 score sums.
* `test_15_walkover_and_retirement_remainder_scoring`: Verifies mid-match retirement awards all remaining unplayed games to opposition.

#### 2.1.2 `test_team_doubles_championship.py`
Verifies the Team Doubles Championship (3-Player Squad) engine and controller routes:
* Admin-only Buckets (`A`/`B`/`C`), 3-player squad formation with automatic Dummy slot, player swapping, Chit/OUT lineup selection, stage-wise Points scoring (`21/+2/Cap 25`), and match suspend/resume.

#### 2.1.3 `test_single_elimination_seed_placement.py` & `test_format_rules_alignment.py`
* Verifies standard tennis Single Elimination seed placement, publish-lock & redraw audit logging, `require_partner_on_registration` + `/doubles-pair`, unlocked `group_stage` (no Coming Soon badge), `U16` age category, league creation without Gender/Age Category, and `combine_categories` deduplication.
* `test_16_knockout_guard_against_pending_group_matches`: Proves start-knockout action blocks bracket generation while pool matches remain pending.
* `test_18_order_of_play_displays_full_scoreline`: Verifies completed team fixtures display complete scoreline (e.g. `17 – 4`).

#### 2.1.2 `test_security_remediation.py`
* `test_api_report_match_bola_protection`: Proves Admin 2 cannot report or modify matches in Admin 1's tournament.
* `test_web_controller_ownership_guard`: Asserts HTTP 403 on unauthorized cross-organizer mutations.
* `test_jwt_bearer_token_validation`: Verifies rejection of expired or malformed bearer tokens.

#### 2.1.3 `test_migrations.py`
* Validates that Alembic migration revisions upgrade cleanly.
* Verifies SQLite batch mode alterations (`render_as_batch=True`).
* Confirms column presence for newly introduced scheduling fields.

#### 2.1.4 `test_draw_pdf_export.py` & PDF Suites
* Verifies vector PDF byte generation for brackets, orders of play, and rosters.
* Tests HTTP 304 Not Modified ETag caching responses.

#### 2.1.5 `test_rbac.py` (Enterprise Access & Concurrency Suite)
Comprehensive verification of multi-tier RBAC, staff delegation, anti-conflict guards, and optimistic concurrency:
* `test_01_tournament_owner_full_access`: Validates that tournament owners have complete read and write access to all settings, categories, and matches.
* `test_02_superadmin_full_access`: Validates that platform superadmins can manage any tournament and category across the system.
* `test_03_unauthorized_user_forbidden`: Asserts that regular users without staff roles are rejected with HTTP 403 when attempting administrative operations.
* `test_04_staff_desk_access_and_permissions`: Proves that appointed `desk` staff can check in players, update seeds, and enter match scores.
* `test_05_staff_umpire_score_reporting`: Verifies that appointed `umpire` staff can report and advance match scores.
* `test_06_court_pin_authentication_and_scoring`: Proves that court PIN authentication grants on-court tablets direct score reporting access.
* `test_07_court_pin_wrong_pin_rejected`: Asserts that incorrect court PINs are rejected with appropriate error messaging.
* `test_08_scoring_conflict_of_interest_blocked`: Proves that active competitors are blocked (HTTP 403) from officiating or submitting scores for their own matches.
* `test_09_optimistic_locking_conflict_409`: Asserts that concurrent score updates with stale `lock_version` receive HTTP 409 Conflict, preventing overwrites.
* `test_10_draw_publish_status_enforcement`: Verifies that draft draws remain hidden from public viewers until explicitly published by an organizer.

---

## 3. Test Fixture & Isolation Architecture

Every test suite uses an isolated temporary database lifecycle:

```python
class IsolatedTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Create unique temporary SQLite file
        cls.db_fd, cls.db_path = tempfile.mkstemp(suffix='.db')
        os.close(cls.db_fd)

        class TestConfig:
            TESTING = True
            SECRET_KEY = 'test-secret'
            SQLALCHEMY_DATABASE_URI = f'sqlite:///{cls.db_path}'
            SQLALCHEMY_TRACK_MODIFICATIONS = False
            WTF_CSRF_ENABLED = False

        cls.app = create_app(TestConfig)
        cls.app_context = cls.app.app_context()
        cls.app_context.push()
        db.create_all()

    @classmethod
    def tearDownClass(cls):
        db.session.remove()
        cls.app_context.pop()
        if os.path.exists(cls.db_path):
            os.remove(cls.db_path)  # Clean up temp file
```

---

## 4. Test Execution Commands

### 4.1 Run Entire Test Suite
```bash
./venv/bin/python -m pytest -q
```
Or run the Group Stage / Category regression subset (`63 passed`):
```bash
./venv/bin/python -m pytest tests/test_group_stage_workflow_upgrades.py tests/test_migrations.py tests/test_group_structure_and_lucky_losers.py tests/test_team_league.py tests/test_format_rules_alignment.py tests/test_format_scoring_isolation.py tests/test_rbac.py tests/test_round_robin_tournament_design.py -q
```

### 4.2 Run Specific Test File
```bash
python -m unittest tests/test_team_league.py -v
```

### 4.3 Run Single Test Case
```bash
python -m unittest tests.test_team_league.TeamLeagueTestCase.test_01_rubber_scoring_default_t7
```

### 4.4 Run Test Suite with Pytest
```bash
PYTHONPATH=. pytest
```

---

## 5. Continuous Integration (CI/CD Quality Gate)

Every push and Pull Request to `main` and `uat` triggers the GitHub Actions workflow [`.github/workflows/ci.yml`](file:///Users/rahilmehta24/VS_Code/Projects/TheBaselineSociety/.github/workflows/ci.yml):

```yaml
name: CI & Quality Gate
on: [push, pull_request]

jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - name: Set up Python 3.12
        uses: actions/setup-python@v5
        with:
          python-version: '3.12'
      - name: Install dependencies
        run: |
          pip install --upgrade pip
          pip install -r requirements.txt
      - name: Lint with Ruff
        run: ruff check .
      - name: Run Test Suite
        run: python -m unittest discover tests -v
```
All pull requests require passing status checks before merging.

---

## 6. Mobile Responsiveness & Viewport Quality Assurance

To ensure zero regressions across mobile platforms, UI enhancements undergo systematic validation:

* **Viewport Range Matrix:** Audited across small mobile (`320px` to `375px`, iPhone SE), modern standard mobile (`390px` to `430px`, iPhone 14/15/16, Google Pixel, Galaxy S24), and tablet (`768px` to `992px`, iPad).
* **Safe-Area Verification:** Confirms notch, dynamic island, and bottom gesture bar spacing using `viewport-fit=cover` and `env(safe-area-inset-bottom)`.
* **Touch Event Validation:** Confirms `touchstart`, `touchmove`, `touchend` listeners pan the bracket canvas smoothly without altering horizontal SVG connector alignments.
* **Input Usability Check:** Confirms `font-size: 16px !important;` prevents iOS Safari auto-zoom on form focus, and `inputmode="numeric"` engages numeric keypads.
* **Desktop Regression Check:** Validates desktop screens (`> 992px`) maintain pixel-perfect layout, multi-column grids, and centered modal dialogs.

