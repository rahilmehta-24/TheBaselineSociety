# The Baseline Society — Functional Feature Matrix & Algorithmic Specifications (FEATURES.md)

**Document Status:** Approved  
**Source of Truth:** Inherits from [`PRD.md`](PRD.md), [`DESIGN.md`](DESIGN.md), and [`ARCHITECTURE.md`](ARCHITECTURE.md)  
**Feature Set Version:** 2.0  
**Last Updated:** December 2026  

---

## 1. Feature Matrix Summary

| Feature Module | Implementation Status | Primary Service / Controller | Key Models Involved |
| :--- | :---: | :--- | :--- |
| **Single Elimination Knockout** | ✅ Production | `app/services/format_engine/single_elimination/` | `Tournament`, `Category`, `Match`, `Participant` |
| **Doubles Elimination** | ✅ Production | `app/services/format_engine/doubles_elimination/` | `Tournament`, `Category`, `Match`, `Participant`, `Player` |
| **Round Robin & Doubles Round Robin** | ✅ Production | `app/services/format_engine/round_robin/` | `Category`, `Match`, `Participant` |
| **Single Group Knockout & Custom KO Draw Size** | ✅ Production | `app/services/format_engine/round_robin/`, `single_elimination/` | `Category`, `Group`, `Match`, `Participant` |
| **Group Stage Team League** | ✅ Production | `app/services/format_engine/group_stage/` | `Category`, `Group`, `Match`, `PlayerCategoryTier`, `TeamMember` |
| **Team Doubles Championship (3-Player Squad)** | ✅ Production | `app/services/format_engine/team_doubles_championship/` | `Category`, `Group`, `Match`, `Participant`, `PlayerCategoryTier`, `TeamMember` |
| **Combine Multiple Categories** | ✅ Production | `app/web/controllers/category/` | `Category`, `Participant`, `Registration`, `PlayerCategoryTier` |
| **Order of Play Modes & Timeline View** | ✅ Production | `app/services/scheduling/`, `app/web/controllers/tournament/` | `Tournament`, `Category`, `Match` |
| **Team Draft (Modes A & B + Live $K=S+2D$)** | ✅ Production | `app/web/controllers/category/` | `PlayerCategoryTier`, `TeamMember`, `Participant` |
| **Multi-Rubber Tie Scoring ($T=7$ / Inline Progress)** | ✅ Production | `app/services/format_engine/group_stage/`, `tennis_logic.py` | `Match` (sub-fixtures & rubbers) |
| **Constraint Court Scheduler** | ✅ Production | `app/services/scheduling/engine.py` | `Tournament`, `Category`, `Match` |
| **Match Progression Locking** | ✅ Production | `app/services/scheduling/progression.py` | `Match` |
| **Smart Guest & Third-Party Registration** | ✅ Production | `app/web/controllers/tournament/registration.py` | `Registration`, `Player`, `Participant` |
| **Profile Unification & Guest Claiming** | ✅ Production | `app/services/profile_unification_service.py` | `User`, `Player`, `Registration`, `Participant` |
| **Global Player Registry** | ✅ Production | `app/web/controllers/player.py` | `Player`, `PlayerTournamentRecord` |
| **Academy Portals & Verification** | ✅ Production | `app/services/academy_service.py`, `app/web/controllers/academy.py` | `Academy`, `AcademyMember`, `AcademyApplication` |
| **Single Active Academy Membership** | ✅ Production | `app/services/academy_service.py` | `AcademyMember` (`membership_status`, `left_at`) |
| **Two-Stage Onboarding & Gated Entry** | ✅ Production | `app/services/user_service.py`, `app/web/controllers/auth/` | `User` (`registration_intent`, `completion_percentage`) |
| **Custom Tournament Logos & Scopes** | ✅ Production | `app/services/utils/uploads.py`, `app/web/controllers/tournament/` | `Tournament` (`logo_url`, `tournament_scope`), `Academy` |
| **Historical Affiliation Snapshot** | ✅ Production | `app/web/controllers/tournament/`, `app/api/registrations.py` | `Registration` (`academy_id_snapshot`) |
| **Audited Match Score Revisions** | ✅ Production | `app/web/controllers/tournament/`, `app/api/matches.py` | `MatchScoreRevision`, `Match` |
| **In-App Notifications Pipeline** | ✅ Production | `app/services/notification_service.py` | `InAppNotification`, `UserNotificationPreferences` |
| **Draw-Size-Scaled Qualified Leaderboard** | ✅ Production | `app/services/leaderboard.py`, `app/web/controllers/leaderboard.py` | `Player`, `Participant`, `Match` |
| **Zero Dummy Data Enforcement** | ✅ Production | `app/web/controllers/category/` | `Player`, `Category`, `Registration` |
| **Vector PDF Export Suite (Draws, Combined, Desk, Tier, Results)** | ✅ Production | `app/services/pdf/`, `app/web/controllers/export.py` | `DrawExportAdapter`, `DrawPdfService` |
| **Role-Based Access Control (RBAC)** | ✅ Production | `app/services/rbac_service.py`, `app/web/controllers/auth/` | `User`, `TournamentStaff`, `Match` |
| **Tournament Staff & Court PIN Mode** | ✅ Production | `app/web/controllers/tournament/`, `auth/` | `TournamentStaff`, `Tournament` |
| **Draw Publication State Machine** | ✅ Production | `app/web/controllers/category/`, `export.py` | `Category` |
| **Anti-Conflict Scoring Guard** | ✅ Production | `app/web/controllers/auth/`, `api/matches.py` | `Match`, `Player`, `User` |
| **Optimistic Concurrency Control** | ✅ Production (atomic compare-and-update required) | `app/web/controllers/category/`, `tournament/` | `Match` (`lock_version`) |
| **Security Hardening (fail-closed RBAC, Court PIN v2, rate limits)** | 🔒 Required; see `SECURITY_REVIEW.md` | `app/web/controllers/auth/`, `app/__init__.py` | `TournamentStaff`, `AuditLog`, `Match` |
| **Live Score Polling Feed** | ✅ Production | `app/api/live.py` | `Match`, `Tournament` |
| **Mobile Web App & Touch Engine** | ✅ Production | `app/web/static/css/style.css`, `base.html` | All Views / Presentation |
| **WebSocket Score Push** | ⚡ Phase 2 Active | `app/services/live_stream/` | `Match` |

---

## 2. In-Depth Algorithmic Specifications

### 2.1 Single Elimination & Bye Allocation Algorithm
* **Bracket Sizing:** For $N$ registered participants, the bracket capacity is determined by:
  $$C = 2^{\lceil \log_2 N \rceil}$$
* **Bye Computation:** When $N < C$, the number of Byes is:
  $$B = C - N$$
* **Seeding & Bye Placement Rules:**
  1. Participants with manual seeds (`manual_seed`) are ordered by rank ($1, 2, 3 \dots$).
  2. Seed 1 is pinned to top of upper half (Match 1, Slot 1).
  3. Seed 2 is pinned to bottom of lower half (Last Match, Slot 2).
  4. Seeds 3 and 4 are placed in alternating internal quadrants.
  5. Byes ($B$) are systematically granted to top seeds in priority order ($1 \to B$).
  6. Participants awarded a Bye advance automatically to Round 2 without a played match.
* **Winner Advancement:**
  When match at Round $R$, Match Number $M$ completes with winner $W$:
  $$\text{Next Round} = R + 1, \quad \text{Next Match Number} = \lceil M / 2 \rceil$$
  If $M$ is odd, $W$ is assigned to `participant1_id`. If $M$ is even, $W$ is assigned to `participant2_id`.

---

### 2.2 Doubles Elimination & Dual Player Linkage
* Operates on identical geometric power-of-2 bracket math as Single Elimination.
* **Dual Player Tracking:** Each participant entry maintains two foreign keys:
  * `player_id`: Primary athlete.
  * `player2_id`: Partner athlete.
* **Ranking Points Credit:** Upon tournament completion, final ranking points are calculated according to round achieved and credited independently to both athletes' global records.

---

### 2.3 Round Robin League Engine
* **Fixture Generation:** Implements cyclic polygon rotation algorithm to generate $N(N-1)/2$ pairings across $N-1$ rounds (for even $N$) or $N$ rounds (for odd $N$ with byes).
* **Cumulative Scoring:** Every point or game won in a match is summed into `Participant.group_points`.
* **Knockout Stage Transition:** Organizers can transition top $K$ finishers into a knockout stage. Top seeds in the knockout bracket are seeded directly by total accumulated points from pool play.

---

### 2.4 Group Stage Team League with Dynamic $K = S + 2D$ Rubbers

#### 2.4.1 Team Drafting Models & Lock Lifecycle
* **Mode A (Manual Ballot Chit Draw):**
  * Physical chit drawing replicated in digital UI (`team_draft.html` Stage 2B) with per-card draft progress checkpoints (`save_team_draft_progress`).
  * Organizers select 1 player per active tier slot (`A`–`L`, depending on $K$) and assign Captain & Vice-Captain roles.
  * Dynamic validation prevents any player from being drafted into more than one team.
* **Mode B (1-Click Auto-Balanced Tier Draft):**
  * Organizers assign registered athletes into Skill Tiers `A`–`L` (`A` = highest through the $K$-th tier letter).
  * System distributes 1 player from each tier into every team and balances group assignments automatically (`auto_create_teams_endpoint`).
* **Reversible Setup & Match-Start Lock:**
  * Organizers can freely jump backward and forward across Players, `1A`–`1C`, and `2A`–`2C` while `status == 'setup'`. Steps 1–4 lock automatically only once fixtures launch (`start_category`).

#### 2.4.2 Dynamic Rubber Composition ($K = S + 2D$, Zero Repeats)
Team size $K$ (2–12 players) automatically syncs with Singles ($S$) and Doubles ($D$) matches via $K = S + 2D$ (`derive_team_rubber_split`), enforcing a **1-Player-Per-Match** rule. Default $K = 5$ configures **1 Singles + 2 Doubles = 3 Rubbers**:
* **Rubber 1:** Singles (`Tier A vs Tier A`)
* **Rubber 2:** Doubles 1 (`Tier B + Tier C`)
* **Rubber 3:** Doubles 2 (`Tier D + Tier E`)

For custom sizes (e.g., $K = 6$ with $S = 2, D = 2$), four rubbers (`R1..R4`) are generated with matching tier slot mapping.

#### 2.4.3 Rubber Scoring ($T=7$ Summation Rule)
* Every rubber is played up to exactly $T$ total games (default $T = 7$):
  $$G_1 + G_2 = T$$
* **Tiebreak at $\lfloor (T - 1) / 2 \rfloor$ (default `3–3`):** A 7-point tiebreak decides the 7th game; the winning scoreline is recorded as `4-3`.
* **Retirement & Walkover Remainder Rule:** If a player retires mid-match (e.g. at `2-1`), all remaining unplayed games required to reach $T$ are automatically awarded to the opposition (e.g. `2-5` for $T=7$).

#### 2.4.4 Dynamic Team Fixture Win Condition & Inline Tie Progress
* Total possible games across $R = S + D$ rubbers: $R \times T$ games (default $3 \times 7 = 21$).
* **Clinch Threshold:** The tie is automatically decided once a team reaches $\lfloor (R \times T) / 2 \rfloor + 1$ games (first to **11** for 3 rubbers $\times$ 7 games).
* **Unified 3-Tab View (`view.html`):** Both Admin and Public share `1. Squads & Tiers`, `2. Lineups & Score Progress`, and `3. Knockouts & Finals`, with inline per-tie rubber score inputs and 1-click **`Save Score Progress ✓`** (`save_tie_score_progress`).

#### 2.4.5 Group Standings Tiebreakers
In pool play, teams are ranked by:
1. **Total Matches Won** (Team ties won).
2. **Head-to-Head Result** (direct result between tied teams). With three or more tied teams, build a mini-table from matches among only the tied teams; if still tied, continue to rule 3.
3. **Total Game Differential** ($\text{Games Won} - \text{Games Lost}$).
4. **Total Games Won**.

---

### 2.5 Court Scheduling & Order of Play Engine

The scheduling engine (`app/services/scheduling/engine.py`) solves resource constraints across multiple tournament days:

1. **Order of Play Modes (`order_of_play_mode`):**
   Tournaments default to `'manual'` (OOP off), with optional `'dynamic'` and `'order_of_play'` modes featuring a timeline view, court lane tracking, and a dedicated round column.
2. **Category Configuration Requirement:**
   Categories without explicit `start_date` and `start_time` are skipped during auto-scheduling with a warning. Knockout Round 1 supports separate scheduling windows for top and bottom halves.
3. **Prerequisite Match Locking:**
   Downstream matches evaluate `check_match_progression_allowed(match)`. If either feeder match is `pending` or `in_progress`, the downstream match cannot be scheduled or played.
4. **Player Conflict & Date Availability:**
   Tracks player availability by date so athletes competing in multiple categories are never double-booked on two courts simultaneously. (Rest buffers and daily per-player match caps were removed in favor of explicit category scheduling windows.)
5. **"Not Before" Timing:**
   Matches can be marked as `is_not_before=True` with a designated start time, allowing matches to start after the assigned time if previous court matches overrun, but never before.

---

### 2.6 Smart Guest Registration Flow
* **Zero Barrier Entry:** Players register without prior account creation or password setup.
* **Automatic Profile Provisioning:**
  1. Input name, contact number, email, and DOB.
  2. System checks `Player` registry for matching mobile/email; reuses existing athlete profile if found or creates a new `Player` record.
  3. The registration is mapped internally to a system `anonymous_registrations` user account.
* **Account Claiming:** an athlete can link a profile to a new account only after proving control of the email (verification link) or mobile number (OTP). Matching unverified details alone never links history, because that would let anyone hijack another person's records.

---

### 2.7 High-Fidelity Vector PDF Exports
* **Draw Sheets:** Vector bracket rendered via `DrawPdfService`, including tournament title, category name, seeds, participant names, match scores, and progression connectors.
* **Order of Play:** Multi-court matrix displaying daily match schedules, court assignments, and estimated match durations.
* **HTTP 304 Caching:** the ETag is derived from a cheap version stamp (latest `lock_version`/`completed_at` plus the `draw_published` flag) so an unchanged request returns `304 Not Modified` **without rendering the PDF**. Authorization is always checked before an ETag is honored, and draft draws return `403`.

---

### 2.8 Mobile Web App Experience & Touch Navigation Engine
* **Touch-Enabled Bracket Navigation:** Native `touchstart`, `touchmove`, `touchend` event bindings with momentum pan scrolling and pill-tab round selectors (`Round of 16` → `Quarterfinals` → `Semifinals` → `Finals`) that preserve SVG connector math.
* **Ergonomic Bottom Sheet Modals:** Converts centered dialogs on `≤ 640px` screens to bottom sheets using dynamic viewport units (`dvh`, with a `vh` fallback) with sticky action buttons and numeric keypads (`inputmode="numeric"`).
* **Deep-Linked Mobile UPI Intent:** Auto-detects mobile environments to render 1-tap `upi://pay` links and 1-tap clipboard copy helpers.
* **Auto-Collapsing Fluid Grids:** Global CSS safeguards for `repeat(auto-fit, minmax(...))` rules that prevent horizontal page wobble and viewport blowouts on narrow screens.
* **Zero Desktop Regression:** All mobile behaviors are strictly encapsulated in responsive media queries (`@media (max-width: ...)`), keeping the desktop experience at 1025 px and above untouched.

#### 2.8.1 Supported Resolutions
| Tier | Width | Status |
| :--- | :--- | :--- |
| Small phone | 320 to 359 px | Supported |
| Phone | 360 to 480 px (includes 440 px-wide phones) | Supported |
| Large phone / small tablet | 481 to 640 px | Supported |
| Tablet portrait | 641 to 1023 px | **Needs explicit design and test coverage** (modals centered, 2-column cards, scrollable tables) |
| Desktop | 1024 to 1599 px | Supported (baseline, never regressed) |
| Wide / venue display | 1600 px and above | Planned: Venue TV mode (PLAN WP 2.3) |
| Landscape phone | height ≤ 500 px | **Needs explicit design and test coverage** |
| Print / PDF | `@media print` | Supported |

### 2.9 Court PIN Scoring Mode (v2)
6-digit, expiring, court-bound PINs held in `tournament_staff`; stored as keyed hashes, rate-limited, audit-logged, and valid for scoring only (see [`AUTH.md`](AUTH.md) §2.3).

---

### 2.10 Flexible Tournament Registration
* **Decoupled Format Selection:** Organizers can create tournaments and launch participant registration while the category playing format remains undecided (`format_status = 'NOT_DECIDED'`).
* **Participant Transparency:** The registration and public view portals display "To Be Announced (TBA)" badges, category deadlines, and remaining slots clearly without confusing participants.
* **Non-Destructive Finalization:** Organizers can finalize or modify the playing format (`single_elimination`, `round_robin`, `group_stage`, `doubles_elimination`, `compass_draw`) at any point before or after registration closes. All existing registrations, participants, and partner pairings are preserved intact.
* **Controlled Progression:** Format finalization strictly does not auto-generate brackets or fixtures, leaving schedule and draw generation under full organizer control.
* **Category-Specific Registration Control:** Individual categories can be closed or reopened independently without affecting the entire tournament's registration status.

---

### 2.11 Organizer-Only Bulk CSV Import
* **Ingestion Pipeline:** Full bulk participant onboarding pipeline on the organizer dashboard (`manage.html`), featuring template download, CSV drag-and-drop file upload, parsing, data preview, in-file and database duplicate detection, and transactional commit.
* **Format & Relationship Validation:** Validates required headers (`First Name`, `Last Name`, `Category`), email and phone formats, category existence and availability, singles vs. doubles registrations, and doubles partner identifiers (detecting missing partners, self-partnering, and partner duplication).
* **Idempotency & Partial Acceptance:** Calculates file content SHA-256 hashes to prevent accidental duplicate submission. Allows valid rows to be committed independently of rejected rows with explicit organizer confirmation.
* **CWE-1236 Injection Defense:** Formula injection protection on all error CSV downloads, neutralizing leading `=`, `+`, `-`, `@`, `\t`, `\r`.
* **RBAC & Audit Trails:** Restricted strictly to authorized tournament organizers and superadmins with cross-tournament boundary protection. Every upload and commit operation logs an immutable audit event via `log_audit()`.

---

### 2.12 Team Doubles Championship (3-Player Squad)
* **Admin-Only Tiers / Buckets:** Organizers assign entrants into Buckets `A`, `B`, `C` and form 3-player squads (with automatic Dummy slot support for 2-player squads and manual player swapping before locking).
* **Chit / OUT Lineup Selection:** Supports `chit_draw` and `automatic` (`absent`, `unfit`, `dummy`) OUT-player selection (`p1_out_player_id`, `p2_out_player_id`, `no_draw_reason`) so the remaining 2 players form the active doubles pair.
* **Stage-Wise Points Scoring & Suspend/Resume:** Supports configurable stage scoring (`stage_scoring_config`, default `21/+2/Cap 25`) and match suspension/resumption preserving locked lineups and in-progress scores.

---

### 2.13 Category Setup, Doubles Pairing & Combining
* **Streamlined Category Creation (`create.html`):** Places **Tournament Format** first, includes `U16` between `U14` and `U18`, and hides **Gender** & **Age Category** for league formats (`round_robin`, `group_stage`, `team_doubles_championship`, defaulting both to `Open`). Group Stage + Knockout is unlocked for all organizers without a "Coming Soon" lock.
* **Single Elimination Doubles Partner Policy:** `Category.require_partner_on_registration` toggles whether doubles entrants must specify a partner at registration or register individually for admin pairing via `/doubles-pair` prior to draw generation.
* **Combine Multiple Categories (`POST /tournaments/<slug>/categories/combine`):** Allows tournament admins to merge 2 or more setup-stage categories (with no existing groups/matches) into a single category, transferring unique `Participant`, `Registration`, and `PlayerCategoryTier` records, deduplicating shared players, deleting empty source categories, and recording a `CATEGORIES_COMBINED` audit log.
* **Category-wise Order of Play:** Provides per-category scheduling views (`/categories/<id>/order-of-play`) alongside tournament-wide Order of Play.

---

### 2.14 Player Portfolio & Analytics Redesign
* **Unified Analytics Service (`app/services/player_analytics_service.py`):** Powers both the Public Player Portfolio (`/player/<id>`) and the Player Dashboard (`/player/dashboard`) via a shared `player_analytics_panel.html` component.
* **Career KPIs & Official Rank:** Displays Total Points, Overall & Age-Category Leaderboard Rank, Win Rate (`W–L`), Titles & Podiums, Current & Best Win Streaks, and Net Game Differential.
* **Form, Splits & Court Efficiency:** Includes a last-10 `W`/`L` form strip with last-5 momentum delta, Tournament Points Progression bars, **Singles vs. Doubles** and **Group / Round Robin vs. Knockout** win-rate splits, and Court Efficiency metrics (Sets, Tiebreaks, `6–0` Bagels, `6–1` Breadsticks, and Dominant/Competitive/Thriller intensity distribution), including Team League rubbers without double-counting parent ties.
* **Interactive Match History & Single Scorelines:** Client-side filterable Match History Log (`All`, `Wins`, `Losses`, `Singles`, `Doubles` + search) with clickable opponent and tournament links on `/player/<id>`, and clean single-scoreline rendering (e.g., `8-10`, `6-10`) in Recent Match History on `/player/dashboard`.
* **Privacy Controls:** Private PII (`dob`, `height`, `weight`, `blood_group`, `email`, `contact_number`, `address`) on `/player/<id>` remains strictly gated behind `is_authorized` (owning user or `superadmin`).
