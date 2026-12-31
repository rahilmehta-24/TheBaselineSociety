# The Baseline Society — Advanced Tournament Management Platform

[![Python](https://img.shields.io/badge/Python-3.12-blue.svg)](https://www.python.org/)
[![Framework](https://img.shields.io/badge/Framework-Flask%203.1-black.svg)](https://flask.palletsprojects.com/)
[![ORM](https://img.shields.io/badge/ORM-SQLAlchemy%202.0-red.svg)](https://www.sqlalchemy.org/)
[![Database](https://img.shields.io/badge/Database-SQLite%20%7C%20PostgreSQL-green.svg)](https://supabase.com/)
[![Tests](https://img.shields.io/badge/Tests-443%20Collected-brightgreen.svg)](tests/)
[![Code Style](https://img.shields.io/badge/Code%20Style-Ruff-purple.svg)](https://docs.astral.sh/ruff/)

**The Baseline Society** is an enterprise-grade, full-lifecycle tournament management web platform engineered for racquet sports (Lawn Tennis, Pickleball, Badminton, Padel, Table Tennis) and competitive esports. It replaces paper draw sheets, complex spreadsheets, and manual WhatsApp group coordination with an automated, mathematical tournament operating system.

> **Naming note:** the product is now **The Baseline Society** (and the repository folder is `TheBaselineSociety/`). Some legacy identifiers still use the older name to avoid breaking integrations: the manual file `TourneyPro_User_Manual.pdf`, MCP tool names `tourneypro_*`, and `tourneypro://` resource URIs. Rename them in a dedicated, tested change.

---

## 📖 Master Documentation Directory

The Baseline Society features an exhaustive, interconnected documentation suite. Every document serves as a specialized source of truth:

| Document | Description & Focus |
| :--- | :--- |
| **[`PRD.md`](PRD.md)** | **Product Requirements Document:** Target personas, tournament formats, scoring modes, court scheduling constraints, and operational goals. |
| **[`DESIGN.md`](DESIGN.md)** | **System & UX/UI Design:** Single light-theme design system: color tokens, motion, mobile and resolution rules, SVG bracket connectors, and component specifications. |
| **[`ARCHITECTURE.md`](ARCHITECTURE.md)** | **Technical Architecture:** Application factory pattern, blueprint layout, service layer, and data flow sequence diagrams. |
| **[`DATABASE.md`](DATABASE.md)** | **Database Schema & Relational Models:** Comprehensive breakdown of all 26 tables, columns, foreign keys, normalization hooks, and migration rules. |
| **[`API.md`](API.md)** | **RESTful API Specification:** JSON contracts, JWT bearer token authentication, request/response models, and live score polling. |
| **[`docs/USER_MANUAL.md`](docs/USER_MANUAL.md)** | **End-User Operational Manual:** Non-technical web guide with visual screenshots for Organizers, Umpires, Captains, and Players. Available as [PDF Download](docs/TourneyPro_User_Manual.pdf). |
| **[`AGENTS.md`](AGENTS.md)** | **AI & Developer Agent Operating Manual:** Rules of engagement, coding guidelines, security guardrails, and automated checks for AI agents. |
| **[`PLAN.md`](PLAN.md)** | **Phased Delivery Roadmap:** Milestones, completed Phase 1 capabilities, active Phase 2 items, and upcoming Phase 3 features. |
| **[`SETUP.md`](SETUP.md)** | **Installation & Environment Guide:** Local macOS/Linux/Windows setup, virtual environments, environment variables, and initial database bootstrapping. |
| **[`FEATURES.md`](FEATURES.md)** | **Functional Feature Matrix:** Detailed algorithmic breakdown of byes, seeding, dynamic $K=S+2D$ team ties, and court scheduling. |
| **[`AUTH.md`](AUTH.md)** | **Authentication & Security Architecture:** Session cookies, CSRF defense, JWT API tokens, RBAC roles, and BOLA/IDOR protection. |
| **[`MCP.md`](MCP.md)** | **Model Context Protocol Specification:** MCP tools, resources, and server integration for AI developer agents. |
| **[`INTEGRATIONS.md`](INTEGRATIONS.md)** | **External Services & Infrastructure:** Supabase PostgreSQL, Vercel serverless, xhtml2pdf vector generation, and future Stripe/Twilio integrations. |
| **[`TESTING.md`](TESTING.md)** | **Quality Assurance & Testing Strategy:** 443-test automated suite inventory across 57 modules, SQLite test fixtures, and CI gates. |
| **[`SECURITY_REVIEW.md`](SECURITY_REVIEW.md)** | **Security & Consistency Review:** findings, severity, fixes, resolution coverage matrix, and open items that need source-code verification. |
| **[`DEBUGGING.md`](DEBUGGING.md)** | **Troubleshooting & Diagnostics Playbook:** Runbooks for database connection pooling, Alembic batch desync, and court scheduling conflicts. |

---

## ⚡ Key Platform Capabilities

### 1. Mathematical Tournament Formats
* **Single & Doubles Elimination:** Automatic bracket balancing for non-power-of-2 entries ($2^{\lceil \log_2 N \rceil}$), intelligent Bye placement (including `D.` slots for unseeded byes), custom knockout draw size configuration, and explicit seed overrides.
* **Round Robin & Doubles Round Robin Leagues:** Exhaustive Berger/circle-method fixture matrices with cumulative game/point tracking, round-robin cross-matrix PDF export, and 1-click promotion of top finishers into Knockout stages (including single-group knockout options).
* **Group Stage Team Leagues:** Dynamic $K = S + 2D$ multi-rubber tie format (default $K=5$: 1 Singles + 2 Doubles with 1-player-per-match zero-repeat validation), $T=7$ summation rule, dynamic clinch threshold (`11` for $3 \times 7 = 21$), Mode A (manual ballot chit draw with per-card progress checkpoints) / Mode B (1-click auto-balanced tier draft), unified 3-tab live workspace (`1. Squads & Tiers`, `2. Lineups & Score Progress`, `3. Knockouts & Finals`), and inline tie `Save Score Progress ✓`.
* **Team Doubles Championship (3-Player Squad):** 5-step workflow (`Entries` → `Buckets A/B/C` → `Teams & Swap` → `Lineups (Chit / OUT)` → `Matches & Scoring`) with automatic Dummy slot for 2-player teams, stage-wise Points scoring (`21/+2/Cap 25`), and match suspend/resume.
* **Flexible Category Setup & Combining:** Tournament Format-first creation (`U8`–`U18` including `U16`, `Open`), automatic hiding of Gender & Age Category for league formats, Single Elimination Doubles partner policy (`require_partner_on_registration` + Admin Pair Builder), and **Combine Categories** to merge multiple setup-stage categories while deduplicating shared players.

### 2. Intelligent Court Scheduling & Order of Play
* Configurable **Order of Play modes** (`manual` default, `dynamic`, `order_of_play`) with a dedicated timeline view, court lane tracking, and a dedicated round column.
* Constraint-satisfaction scheduling engine respecting multi-day tournament calendars, daily operating hours (`08:00` to `20:00`), per-category start/end dates & times (categories without a start date & start time are skipped), and separate scheduling windows for Knockout Round 1 top and bottom halves.
* **Progression Locks:** Downstream matches are strictly locked until feeder matches complete.
* **Player Conflict Prevention:** Prevents athletes competing in multiple categories from being scheduled on two courts simultaneously, tracking player availability by date. (Rest buffers and daily per-player match caps were removed in favor of explicit category scheduling windows.)

### 3. Smart Guest Registration & Player Ecosystem
* **Zero-Friction & Third-Party Registration:** Guest athletes (or parents/coaches registering third-party participants) can register without creating user accounts, with required gender, academy, phone, and date-of-birth fields, plus cash or UPI payment options.
* **Global Player Registry, Analytics & Profile Unification:** Tracks lifetime statistics (Matches Played, Won, Lost, Win %, Career Podiums, and Draw-Size-Scaled Ranking Points) across all tournaments, with uppercase player name normalization, `ProfileUnificationService` for claiming unowned guest history, and `build_player_analytics()` powering the redesigned Public Player Portfolio (`/player/<id>`) and Player Dashboard (`/player/dashboard`) with form streaks, Singles/Doubles & Group/Knockout splits, court efficiency (games, sets, tiebreaks, bagels/breadsticks, match intensity), points progression, and a filterable match history log.

### 4. Vector PDF Export Suite
* Downloadable, publication-ready vector PDF documents rendered via `xhtml2pdf` and `reportlab`:
  * **Dynamic Draw Sheets & Combined PDFs:** Complete brackets (and round-robin matrices) with seeds, scores, and progression connectors, plus bulk combined draw PDF export.
  * **Order of Play:** Comprehensive daily court schedule matrices with start times and durations.
  * **Participant & Desk Rosters:** Player rosters, category tier rosters, payment tracking, and check-in sheets.
  * **Tournament Results:** Finalized podiums and category results PDFs.

### 5. First-Class Mobile Web App Experience
* **Native Smartphone UX:** 100% responsive architecture across iOS Safari and Android Chrome (320px to 480px phone viewports, plus tablet, desktop, and venue-display tiers) with zero regression or alteration to the desktop interface.
* **Knockout Bracket Touch Navigation:** Hardware-accelerated touch-drag panning (`touchstart`/`touchmove`/`touchend`) and round-by-round pill navigation tabs (`Round of 16` → `Quarterfinals` → `Semifinals` → `Finals`) that maintain full SVG connector geometry.
* **Mobile Bottom-Sheet Score Dialog:** Transforms match score reporting into an app-like bottom sheet on `≤ 640px` screens with dynamic viewport units (`dvh`), sticky action footers, and native numeric keypads (`inputmode="numeric"`).
* **1-Tap Mobile UPI Intent:** Direct `upi://pay` deep linking into installed UPI apps (Google Pay, PhonePe, Paytm) and 1-tap clipboard copying for frictionless on-device registrations.
* **Thumb Navigation & Safe Areas:** Off-canvas slide-out navigation drawer with backdrop blur, sticky bottom navigation quick bar, and safe-area notch compensation (`viewport-fit=cover`).

### 6. Enterprise RBAC & Delegated Tournament Operations
* **Role-Based Access Control (RBAC):** Hierarchical permission model distinguishing Platform Superadmins, Tournament Owners, Tournament Desk Managers, Match Officials / Umpires, Quick Court Scorekeepers, and Team Captains.
* **Staff Delegation:** Tournament organizers can appoint registered users as staff (`manager`, `official`, `scorer`; legacy `tournament_admin`/`desk`/`umpire` names are being migrated) with granular permissions across courts, check-ins, and match scoring.
* **Court PIN Fast-Entry Mode:** Dedicated court tablets accept a 6-digit, expiring, court-bound PIN so on-court scorers can record live games without personal accounts. PINs are stored hashed, rate-limited, and audit-logged.
* **Conflict of Interest Guard:** Active tournament competitors are strictly blocked from officiating or submitting scores for their own matches.
* **Optimistic Concurrency Control:** Enforces `lock_version` validation on match score submissions, preventing concurrent referee update overwrites with HTTP 409 Conflict handling.
* **Draft vs. Published Draw Control:** Organizers can generate, preview, and seed brackets in draft mode; brackets remain hidden from public viewers and PDF downloads until explicitly published.

---

## 🔐 Security & Responsive Support

* **Security posture:** fail-closed RBAC, Court PIN v2, mandatory optimistic locking, draft-draw gating, rate limiting, secure cookies and headers, and hardened uploads/exports are specified in [`AUTH.md`](AUTH.md) and tracked in [`SECURITY_REVIEW.md`](SECURITY_REVIEW.md). Never run production with default secrets.
* **Resolution support:** phones 320 to 480 px, large phones and small tablets 481 to 640 px, tablets 641 to 1023 px, desktop 1024 to 1599 px, and venue displays from 1600 px; landscape phones, 200 % zoom, and print are covered in [`DESIGN.md`](DESIGN.md) §7.

---

## 🛠️ Technology Stack

* **Runtime:** Python 3.12 (tested on Python 3.12.8)
* **Web Framework:** Flask 3.1.3 (Werkzeug 3.1.8)
* **ORM & Database:** SQLAlchemy 2.0.51, Flask-SQLAlchemy 3.1.1, psycopg 3.3.4
* **Database Dual Strategy:** SQLite (Development / Testing) & PostgreSQL / Supabase (Production)
* **Migrations:** Flask-Migrate 4.1.0, Alembic 1.20.0
* **API & Security:** Flask-JWT-Extended 4.7.4, Flask-WTF 1.3.0, WTForms 3.2.2
* **Frontend:** Vanilla HTML5, CSS3 (Design Tokens & Glassmorphism), Vanilla JavaScript
* **PDF Engine:** xhtml2pdf 0.2.17, ReportLab 4.5.1
* **Linter & Tests:** Ruff 0.15+, `pytest` / Python `unittest` (443 tests collected across 57 modules)
* **Security tooling (required by `AGENTS.md`):** bandit, pip-audit; recommended runtime libraries: Flask-Limiter, Flask-Talisman

---

## 🚀 Quick Start Guide

### 1. Prerequisites
* Python 3.12 or higher installed.
* Git installed.

### 2. Clone and Setup Environment
```bash
# Clone the repository
git clone <repository-url>
cd TheBaselineSociety

# Create and activate Python virtual environment
python3 -m venv venv
source venv/bin/activate  # On Windows: venv\Scripts\activate

# Install dependencies
pip install -r requirements.txt
```

### 3. Environment Configuration
Create a `.env` file in the project root (or copy `.env.example`):
```ini
FLASK_APP=run.py
FLASK_DEBUG=1                      # development only (FLASK_ENV is ignored by Flask 3)
APP_ENV=development                # set to "production" in cloud; enables strict startup checks
SECRET_KEY=dev-secret-key-change-in-production      # development only
JWT_SECRET_KEY=dev-jwt-secret-change-in-production  # development only; must differ from SECRET_KEY
SUPERADMIN_USERNAME=superadmin
SUPERADMIN_PASSWORD=adminpassword  # development only; production refuses this value
# Leave DATABASE_URL omitted or commented out to use local SQLite:
# DATABASE_URL=sqlite:///instance/tournaments.db
```

### 4. Run the Application
```bash
python run.py
```
Open your browser and navigate to `http://127.0.0.1:5000`. Log in with `superadmin` / `adminpassword` to access administrative controls (development defaults only; production refuses them, see [`SETUP.md`](SETUP.md) §3.2).

### 5. Run the Automated Test Suite
```bash
python -m unittest discover tests -v
```

---

## 📂 Project Structure

```
TheBaselineSociety/
├── app/
│   ├── api/                     # Headless RESTful API endpoints (/api/v1/)
│   ├── core/                    # Global constants, security, errors, and middleware
│   ├── domain/                  # SQLAlchemy models (26 tables), constants, and Marshmallow schemas
│   ├── services/
│   │   ├── format_engine/       # Bracket algorithms (Knockout, Round Robin, Group Stage, Team Doubles)
│   │   ├── pdf/                 # Vector PDF draw, schedule, results, and roster adapters
│   │   ├── scheduling/          # Constraint-based Order of Play & court scheduling engine
│   │   ├── utils/               # Validation, normalization, and audit helpers
│   │   ├── leaderboard.py       # Draw-size-scaled ranking & statistics calculations
│   │   ├── profile_unification_service.py # Guest history claiming & account merging
│   │   ├── rbac_service.py      # Centralized scoped RBAC permission evaluator
│   │   └── tennis_logic.py      # Tennis score parsing and tiebreak rules
│   ├── web/
│   │   ├── controllers/         # Flask modular Blueprints (tournament/, category/, auth/, etc.)
│   │   ├── static/              # Vanilla CSS stylesheets, JS scripts, and brand assets
│   │   └── templates/           # Server-side rendered Jinja2 templates
│   └── __init__.py              # Flask Application Factory (create_app)
├── docs/                        # Documentation & User manual (Markdown, HTML, PDF)
├── instance/                    # Local SQLite database files (git-ignored)
├── migrations/                  # Alembic database migration revisions
├── scripts/                     # Operational scripts (sync_db_schema.py, init_uat_db.py, etc.)
├── tests/                       # 443 automated unit & integration tests across 57 modules
├── config.py                    # Application configuration and connection pooling
├── requirements.txt             # Python dependencies
├── ruff.toml                    # Ruff linter rules and formatting configuration
├── run.py                       # WSGI entry point
└── vercel.json                  # Serverless deployment configuration
```

---

## 📄 License
The Baseline Society is proprietary software. All rights reserved.
