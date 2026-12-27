"""Tournament, Category, Group, Participant, and Settings ORM models."""

from sqlalchemy.orm import validates

from app.domain.models.base import db
from app.services.utils.time_utils import now_utc
from app.services.utils.validation import (
    blank_to_none,
    collapse_spaces,
    normalize_court_names_csv,
    normalize_email,
    normalize_gender,
    normalize_phone,
    normalize_player_name,
)


class Tournament(db.Model):
    __tablename__ = "tournaments"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    creator_name = db.Column(db.String(100))
    name = db.Column(db.String(200), nullable=False)
    url_slug = db.Column(db.String(200), unique=True, nullable=False)
    venue_name = db.Column(db.String(200), nullable=True)
    description = db.Column(db.Text)
    game_info = db.Column(db.String(200))
    format = db.Column(db.String(50))  # Legacy field, kept for backward compatibility
    format_status = db.Column(
        db.String(20), default="NOT_DECIDED", nullable=False
    )  # NOT_DECIDED, FINALIZED
    tournament_type = db.Column(db.String(20), default="single_stage")
    status = db.Column(
        db.String(20), default="setup"
    )  # setup, registration, in_progress, completed
    registration_status = db.Column(
        db.String(20), default="DRAFT", nullable=False
    )  # DRAFT, UPCOMING, OPEN, CLOSED
    max_participants = db.Column(db.Integer)
    is_private = db.Column(db.Boolean, default=False)
    is_published = db.Column(db.Boolean, default=True, nullable=False)
    has_categories = db.Column(db.Boolean, default=False)  # True if using category system
    created_at = db.Column(db.DateTime, default=now_utc)
    started_at = db.Column(db.DateTime)
    completed_at = db.Column(db.DateTime)
    num_sets = db.Column(db.Integer, default=1)  # 1, 2 or 3 sets
    games_per_set = db.Column(db.Integer, default=6)  # games to win a set
    payment_upi_id = db.Column(db.String(100))  # Admin's UPI ID for manual payments
    registration_opens_at = db.Column(db.DateTime, nullable=True)
    registration_closes_at = db.Column(db.DateTime)
    registration_views = db.Column(db.Integer, default=0, nullable=False)
    # Academy Integration
    academy_id = db.Column(db.Integer, db.ForeignKey("academies.id"), nullable=True)
    is_internal = db.Column(db.Boolean, default=False)
    logo_url = db.Column(db.String(255), nullable=True)

    # Court scheduling & Multi-day fields
    start_date = db.Column(db.Date)  # Tournament start date
    end_date = db.Column(db.Date)  # Tournament end date
    num_courts = db.Column(db.Integer, default=1)
    court_names = db.Column(db.Text)  # JSON or comma-separated list of court names
    court_operating_start = db.Column(db.String(5), default="08:00")  # Default HH:MM e.g. '09:00'
    court_operating_end = db.Column(db.String(5), default="20:00")  # Default HH:MM e.g. '19:00'
    daily_operating_hours = db.Column(
        db.Text
    )  # JSON mapping date -> {"start": "HH:MM", "end": "HH:MM"}
    avg_match_duration = db.Column(db.Integer, default=40)  # minutes
    court_buffer_minutes = db.Column(db.Integer, default=6)  # court changeover minutes
    min_rest_minutes = db.Column(db.Integer, default=15)  # rest buffer between matches for player
    max_matches_per_player_day = db.Column(
        db.Integer, default=3
    )  # safety match capping per day per player
    timezone = db.Column(db.String(64), default="Asia/Kolkata")
    court_availability = db.Column(
        db.Text, nullable=True
    )  # JSON per-court open/close windows {"Court 8": {"open": "10:00", "close": "15:00"}}
    league_ko_gap_minutes = db.Column(db.Integer, default=20)
    sf_final_rest_minutes = db.Column(db.Integer, default=30)
    presentation_gap_minutes = db.Column(db.Integer, default=15)
    third_place_gap_minutes = db.Column(db.Integer, default=30)
    championship_final_court = db.Column(db.String(100), default="Court 1")
    published_order_days = db.Column(db.Text, nullable=True)  # JSON list of YYYY-MM-DD strings
    finale_date = db.Column(db.Date, nullable=True)
    finale_start_time = db.Column(db.String(5), nullable=True)
    finale_end_time = db.Column(db.String(5), nullable=True)
    recovery_policy_json = db.Column(db.Text, nullable=True)
    blackout_periods_json = db.Column(db.Text, nullable=True)
    schedule_version = db.Column(db.Integer, default=1, nullable=False)
    schedule_published_at = db.Column(db.DateTime, nullable=True)
    order_of_play_mode = db.Column(
        db.String(20), default="manual", nullable=False
    )  # 'manual' (default, OOP off), 'dynamic', 'order_of_play'

    # Relationships
    categories = db.relationship(
        "Category", backref="tournament", lazy=True, cascade="all, delete-orphan"
    )
    participants = db.relationship(
        "Participant", backref="tournament", lazy=True, cascade="all, delete-orphan"
    )
    matches = db.relationship(
        "Match", backref="tournament", lazy=True, cascade="all, delete-orphan"
    )
    settings = db.relationship(
        "TournamentSettings", backref="tournament", uselist=False, cascade="all, delete-orphan"
    )

    @property
    def unique_registered_people_count(self) -> int:
        """Count unique individual people registered across all categories (pending + approved, including partners)."""
        seen_keys: set[str] = set()

        def _add_person(pid, mobile, name):
            if pid:
                seen_keys.add(f"pid:{pid}")
                return
            mob = (mobile or "").strip()
            if mob:
                seen_keys.add(f"mob:{mob}")
                return
            nm = (name or "").strip().lower()
            if nm and nm not in ("tbd", "bye"):
                seen_keys.add(f"name:{nm}")

        for p in self.participants or []:
            _add_person(p.player_id, p.mobile, p.name)
            if p.player2_id or p.partner_name:
                _add_person(p.player2_id, p.partner_mobile, p.partner_name)

        for r in getattr(self, "registrations", None) or []:
            if r.status in ("pending", "approved"):
                p_mob = r.player.contact_number if r.player else None
                p_name = r.player.name if r.player else None
                _add_person(r.player_id, p_mob, p_name)
                if r.player2_id or r.partner_name:
                    _add_person(r.player2_id, r.partner_mobile, r.partner_name)

        return len(seen_keys)

    @property
    def is_registration_currently_open(self) -> bool:
        """Return True only when tournament registration is open, within deadline, and has an open category."""
        reg_status = (getattr(self, "registration_status", None) or "").upper()
        if self.status == "completed" or reg_status == "CLOSED":
            return False
        if reg_status != "OPEN" and self.status != "registration":
            return False

        now = now_utc()
        if (
            reg_status != "OPEN"
            and self.registration_opens_at is not None
            and now < self.registration_opens_at
        ):
            return False
        if self.registration_closes_at is not None and now > self.registration_closes_at:
            return False
        if self.categories and not any(
            getattr(c, "is_registration_open", True) for c in self.categories
        ):
            return False
        return True

    @validates("name")
    def _validate_name(self, _key, value):
        return collapse_spaces(value) or value

    @validates("payment_upi_id")
    def _validate_upi_id(self, _key, value):
        return normalize_email(value)

    @validates("court_names")
    def _validate_court_names(self, _key, value):
        return normalize_court_names_csv(value)

    @validates("description", "game_info")
    def _validate_nullable_text(self, _key, value):
        return blank_to_none(value)

    @validates("status")
    def _validate_status(self, _key, value):
        cleaned = blank_to_none(value)
        return cleaned.lower() if cleaned else "setup"


class Category(db.Model):
    __tablename__ = "categories"

    id = db.Column(db.Integer, primary_key=True)
    tournament_id = db.Column(db.Integer, db.ForeignKey("tournaments.id"), nullable=False)
    name = db.Column(db.String(200), nullable=False)  # e.g., "Men's Singles", "Women's Doubles"
    gender = db.Column(db.String(50), default="Unspecified")
    age_category = db.Column(db.String(50), default="Unspecified")
    format = db.Column(
        db.String(50), nullable=True
    )  # single_elimination, double_elimination, round_robin, group_stage, or None if undecided
    format_status = db.Column(
        db.String(20), default="NOT_DECIDED", nullable=False
    )  # NOT_DECIDED, FINALIZED
    status = db.Column(db.String(20), default="setup")  # setup, in_progress, completed
    registration_status = db.Column(db.String(20), default="OPEN", nullable=False)  # OPEN, CLOSED
    is_registration_open = db.Column(db.Boolean, default=True, nullable=False)
    max_participants = db.Column(db.Integer)
    created_at = db.Column(db.DateTime, default=now_utc)
    started_at = db.Column(db.DateTime)
    completed_at = db.Column(db.DateTime)
    num_sets = db.Column(db.Integer, default=1)  # 1, 2 or 3 sets
    games_per_set = db.Column(db.Integer, default=6)  # games to win a set
    entry_fee = db.Column(db.Float, default=0.0)  # Entry fee per person

    # Group stage specific fields
    has_group_stage = db.Column(db.Boolean, default=False)
    num_groups = db.Column(db.Integer)
    teams_per_group = db.Column(db.Integer)
    matches_per_team_pair = db.Column(
        db.Integer, default=1
    )  # Custom matches between teams in group
    qualifiers_per_group = db.Column(db.Integer)  # How many advance to knockout
    allow_lucky_losers = db.Column(db.Boolean, default=False)
    group_structure_mode = db.Column(
        db.String(20), default="auto"
    )  # 'auto' (recommend from N) or 'manual'
    max_players_per_team = db.Column(db.Integer)
    singles_count = db.Column(db.Integer, default=1)
    doubles_count = db.Column(db.Integer, default=2)
    draft_progress = db.Column(db.Text, nullable=True)  # JSON checkpoint for manual chit draw
    total_games = db.Column(db.Integer)
    scoring_format = db.Column(db.String(20), default="games")  # 'games' or 'points'
    points_to_win = db.Column(db.Integer, default=11)
    knockout_scoring_format = db.Column(db.String(20), default="same")  # 'same', 'games', 'points'
    win_by_margin = db.Column(db.Integer, default=2)  # Margin required to win
    score_cap = db.Column(db.Integer, nullable=True)  # Hard score cap (e.g. 25)
    semifinal_target = db.Column(db.Integer, nullable=True)  # Points or games target for semifinal
    final_target = db.Column(db.Integer, nullable=True)  # Points or games target for final
    has_third_place_match = db.Column(db.Boolean, default=False)
    tiebreak_at = db.Column(db.Integer, default=6)  # Games score triggering tiebreak (e.g. 6 or 7)
    tiebreak_points = db.Column(db.Integer, default=7)  # Tiebreak target (7 or 10)
    final_num_sets = db.Column(db.Integer, nullable=True)  # Sets for final if different from group

    # Court scheduling fields
    start_date = db.Column(db.Date)  # Category start date
    end_date = db.Column(db.Date)  # Category end date
    start_time = db.Column(db.String(5), nullable=True)  # Optional daily start HH:MM
    end_time = db.Column(db.String(5), nullable=True)  # Optional daily end HH:MM
    daily_schedule = db.Column(db.Text)  # JSON mapping date -> {"start": "HH:MM", "end": "HH:MM"}
    num_courts = db.Column(db.Integer, default=1)
    court_names = db.Column(
        db.Text
    )  # JSON or comma-separated list of court names e.g. 'Court 1, Court 2'
    start_date_time = db.Column(db.DateTime)
    avg_match_duration = db.Column(db.Integer, default=60)  # minutes
    preferred_start_day = db.Column(db.Integer, default=1)  # Day 1, Day 2, etc.
    pin_finals_to_last_day = db.Column(
        db.Boolean, default=True
    )  # Keep final match on the concluding tournament day
    scheduling_profile = db.Column(
        db.String(30), default="organizer"
    )  # 'early_completion', 'championship', 'organizer'
    is_championship = db.Column(db.Boolean, default=False)
    preferred_completion_day = db.Column(db.Integer, nullable=True)
    qf_scheduling = db.Column(db.String(20), default="configurable")
    sf_final_day = db.Column(db.Boolean, default=False)
    finals_final_day = db.Column(db.Boolean, default=True)
    max_matches_per_player_day = db.Column(db.Integer, nullable=True)
    planning_duration_minutes = db.Column(db.Integer, nullable=True)
    draw_published = db.Column(db.Boolean, default=False, nullable=False)
    require_partner_on_registration = db.Column(db.Boolean, default=True, nullable=False)
    stage_scoring_config = db.Column(db.Text, nullable=True)
    active_days_json = db.Column(db.Text, nullable=True)
    preferred_courts = db.Column(db.Text, nullable=True)
    preferred_session = db.Column(db.String(20), nullable=True)
    category_priority = db.Column(db.Integer, default=1)
    recovery_override_json = db.Column(db.Text, nullable=True)
    team_scheduling_mode = db.Column(db.String(30), default="simultaneous_preferred")
    stage_windows_json = db.Column(db.Text, nullable=True)

    # Relationships
    participants = db.relationship(
        "Participant", backref="category", lazy=True, cascade="all, delete-orphan"
    )
    matches = db.relationship("Match", backref="category", lazy=True, cascade="all, delete-orphan")
    groups = db.relationship("Group", backref="category", lazy=True, cascade="all, delete-orphan")

    INDIVIDUAL_TEAM_FORMATS = ("group_stage", "team_doubles_championship")

    @property
    def is_doubles(self) -> bool:
        """Determines if this category is a 2-player doubles pair event."""
        format_lower = (self.format or "").lower()
        if format_lower in self.INDIVIDUAL_TEAM_FORMATS:
            return False
        if self.max_players_per_team and self.max_players_per_team == 2:
            return True
        name_lower = (self.name or "").lower()
        return "double" in name_lower or "doubles" in format_lower

    @property
    def requires_partner_registration(self) -> bool:
        """For Single Elimination Doubles, respects organizer checkbox; team-draft formats take individual entries."""
        if not self.is_doubles:
            return False
        if self.format in ("single_elimination", "doubles_elimination"):
            return bool(self.require_partner_on_registration)
        return True

    @property
    def fee_multiplier(self) -> int:
        """Multiplier for entry fee (2 when registering a doubles pair, 1 for individual entries)."""
        return 2 if self.requires_partner_registration else 1

    @property
    def player_count(self) -> int:
        """Actual individual player count (summing TeamMember rows for team formats, else Participant count)."""
        if self.format in ("group_stage", "team_doubles_championship"):
            member_total = sum(len(p.team_members or []) for p in self.participants)
            if member_total > 0:
                return member_total
        if self.is_doubles:
            return sum(2 if (p.player2_id or p.partner_name) else 1 for p in self.participants)
        return len(self.participants)

    @property
    def team_entry_fee(self) -> float:
        """Total entry fee for the team/entry (per-person fee * multiplier)."""
        return float(self.entry_fee or 0.0) * self.fee_multiplier

    @validates("name")
    def _validate_name(self, _key, value):
        return collapse_spaces(value) or value

    @validates("court_names")
    def _validate_court_names(self, _key, value):
        return normalize_court_names_csv(value)

    @validates("status")
    def _validate_status(self, _key, value):
        cleaned = blank_to_none(value)
        return cleaned.lower() if cleaned else "setup"


class Group(db.Model):
    __tablename__ = "groups"

    id = db.Column(db.Integer, primary_key=True)
    category_id = db.Column(db.Integer, db.ForeignKey("categories.id"), nullable=False)
    name = db.Column(db.String(50), nullable=False)  # "Group A", "Group B", etc.
    start_time = db.Column(db.String(10), nullable=True)  # e.g. "09:00", "11:30"
    assigned_courts = db.Column(db.String(100), nullable=True)  # e.g. "Court 1, Court 2, Court 3"
    session_label = db.Column(db.String(80), nullable=True)  # e.g. "Day 1 • Morning"
    created_at = db.Column(db.DateTime, default=now_utc)

    # Relationships
    participants = db.relationship("Participant", backref="group", lazy=True)
    matches = db.relationship("Match", backref="group", lazy=True)


class Participant(db.Model):
    __tablename__ = "participants"

    id = db.Column(db.Integer, primary_key=True)
    tournament_id = db.Column(db.Integer, db.ForeignKey("tournaments.id"), nullable=False)
    category_id = db.Column(
        db.Integer, db.ForeignKey("categories.id")
    )  # Nullable for backward compatibility
    group_id = db.Column(db.Integer, db.ForeignKey("groups.id"))  # For group stage
    player_id = db.Column(db.Integer, db.ForeignKey("players.id"))  # Link to global player
    player2_id = db.Column(
        db.Integer, db.ForeignKey("players.id")
    )  # Link to global player 2 for Doubles
    player2 = db.relationship("Player", foreign_keys=[player2_id])
    partner_name = db.Column(db.String(100))  # Name of partner for Doubles (Self Registration)
    partner_mobile = db.Column(db.String(20))  # Mobile of partner for Doubles (Self Registration)
    name = db.Column(db.String(100), nullable=False)
    email = db.Column(db.String(120))
    mobile = db.Column(db.String(20))
    gender = db.Column(db.String(20))
    dob = db.Column(db.Date)
    seed = db.Column(db.Integer)  # Auto-assigned seed
    manual_seed = db.Column(db.Integer)  # Manually assigned seed (takes priority)
    checked_in = db.Column(db.Boolean, default=False)
    eliminated = db.Column(db.Boolean, default=False)
    withdrawal_status = db.Column(db.String(20), nullable=True)  # walkover, retired, withdrawal
    final_rank = db.Column(db.Integer)  # 1=Winner, 2=Runner-up, 3-4=Semi-finalists

    # Group stage stats
    group_wins = db.Column(db.Integer, default=0)
    group_losses = db.Column(db.Integer, default=0)
    group_points = db.Column(db.Integer, default=0)
    group_points_conceded = db.Column(db.Integer, default=0)
    group_point_diff = db.Column(db.Integer, default=0)
    group_sets_won = db.Column(db.Integer, default=0)
    group_sets_lost = db.Column(db.Integer, default=0)

    # Payment info
    payment_status = db.Column(db.String(20), default="paid")
    payment_method = db.Column(db.String(50), nullable=True)  # online, cash, free
    dummy_active = db.Column(db.Boolean, default=False, nullable=False)

    created_at = db.Column(db.DateTime, default=now_utc)

    @property
    def real_player_count(self) -> int:
        return sum(
            1
            for m in (self.team_members or [])
            if m.player and not getattr(m.player, "is_dummy", False)
        )

    @property
    def age(self):
        """Return participant age from participant.dob or linked player.age."""
        if self.dob:
            from datetime import date

            today = date.today()
            return (
                today.year
                - self.dob.year
                - ((today.month, today.day) < (self.dob.month, self.dob.day))
            )
        if self.player and self.player.age is not None:
            return self.player.age
        return None

    @property
    def display_age(self):
        """Return age string ('25' for singles, '25 / 28' for doubles, or None if unavailable)."""
        age1 = self.age
        if self.player2_id or self.partner_name:
            age2 = self.player2.age if self.player2 and self.player2.age is not None else None
            if age1 is None and age2 is None:
                return None
            return f"{age1 if age1 is not None else '-'} / {age2 if age2 is not None else '-'}"
        return str(age1) if age1 is not None else None

    @property
    def display_mobile(self):
        """Return primary contact number from participant.mobile or linked player."""
        return self.mobile or (self.player.contact_number if self.player else None)

    @property
    def captain_name(self):
        """Returns the captain name for team participants or player name for individual participants."""
        if hasattr(self, "team_members") and self.team_members:
            cap = next(
                (
                    m.player.name
                    for m in self.team_members
                    if getattr(m, "role", "") == "captain" and m.player
                ),
                None,
            )
            if cap:
                return cap
            tier_a = next(
                (
                    m.player.name
                    for m in self.team_members
                    if getattr(m, "tier", "") == "A" and m.player
                ),
                None,
            )
            if tier_a:
                return tier_a
            if self.team_members[0].player:
                return self.team_members[0].player.name
        if hasattr(self, "player") and self.player:
            return self.player.name
        return None

    @property
    def display_name_with_captain(self):
        """Returns 'Team Name - Captain Name' for team participants, or self.name otherwise."""
        if hasattr(self, "team_members") and self.team_members:
            cap = (self.captain_name or "").strip()
            raw_name = (self.name or "").strip()
            if cap and raw_name:
                import re
                from difflib import SequenceMatcher

                base = raw_name
                if " - " in base:
                    left, right = base.split(" - ", 1)
                    if SequenceMatcher(None, right.strip().lower(), cap.lower()).ratio() >= 0.75:
                        base = left.strip()

                cap_words = cap.split()
                base_words = base.split()
                if len(base_words) > len(cap_words):
                    tail = " ".join(base_words[-len(cap_words) :])
                    if SequenceMatcher(None, tail.lower(), cap.lower()).ratio() >= 0.78:
                        prefix = " ".join(base_words[: -len(cap_words)]).strip(" -–—")
                        if prefix:
                            base = prefix

                if re.fullmatch(r"team\s+\d+", base, flags=re.IGNORECASE):
                    base = "Team"

                if base.lower() == cap.lower():
                    return cap
                return f"{base} - {cap}"
            if cap and not raw_name:
                return cap
        return self.name

    @property
    def display_name_with_players(self):
        """Returns 'Team Name - Player 1 / Player 2 / ...' for team participants, or self.name."""
        if hasattr(self, "team_members") and self.team_members:
            sorted_members = sorted(
                self.team_members,
                key=lambda m: (getattr(m, "roster_order", None) or 99, getattr(m, "id", 0)),
            )
            player_names = [m.player.name for m in sorted_members if m.player and m.player.name]
            if player_names:
                return f"{self.display_name_with_captain} ({' / '.join(player_names)})"
        return self.name

    @validates("name", "partner_name")
    def _validate_names(self, key, value):
        cleaned = collapse_spaces(value)
        if key == "partner_name":
            return normalize_player_name(value)
        if cleaned is None:
            return value
        if getattr(self, "team_members", None) or (
            getattr(self, "player_id", None) is None
            and getattr(self, "partner_name", None) is None
            and cleaned.lower().startswith(("team ", "squad "))
        ):
            return cleaned
        return normalize_player_name(value) or value

    @validates("email")
    def _validate_email(self, _key, value):
        return normalize_email(value)

    @validates("mobile", "partner_mobile")
    def _validate_mobiles(self, _key, value):
        return normalize_phone(value)

    @validates("gender")
    def _validate_gender(self, _key, value):
        return normalize_gender(value)

    @validates("payment_method", "payment_status")
    def _validate_payment_fields(self, _key, value):
        cleaned = blank_to_none(value)
        return cleaned.lower() if cleaned else None


class TournamentSettings(db.Model):
    __tablename__ = "tournament_settings"

    id = db.Column(db.Integer, primary_key=True)
    tournament_id = db.Column(
        db.Integer, db.ForeignKey("tournaments.id"), unique=True, nullable=False
    )
    allow_self_registration = db.Column(db.Boolean, default=False)
    require_check_in = db.Column(db.Boolean, default=False)
    allow_match_attachments = db.Column(db.Boolean, default=False)
    hide_seeds = db.Column(db.Boolean, default=False)
    quick_advance = db.Column(db.Boolean, default=False)
    custom_round_labels = db.Column(db.Text)  # JSON string
    registration_fields = db.Column(db.Text)  # JSON string
