"""User, Player, Registration, TeamMember, and age-helper ORM models."""

from datetime import date

from sqlalchemy.orm import validates

from app.domain.models.base import db
from app.services.utils.time_utils import now_utc
from app.services.utils.validation import (
    blank_to_none,
    collapse_spaces,
    normalize_email,
    normalize_gender,
    normalize_phone,
    normalize_player_name,
    normalize_skill_level,
    normalize_username,
)


class User(db.Model):
    __tablename__ = "users"

    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(80), unique=True, nullable=False)
    email = db.Column(db.String(120), unique=True, nullable=False)
    password_hash = db.Column(db.String(256), nullable=False)
    role = db.Column(db.String(20), default="user")  # 'superadmin', 'admin', 'user', 'player'
    admin_requested = db.Column(db.Boolean, default=False)
    created_at = db.Column(db.DateTime, default=now_utc)

    # Identity & Two-Stage Onboarding extensions
    full_name = db.Column(db.String(120), nullable=True)
    phone_number = db.Column(db.String(20), nullable=True)
    is_email_verified = db.Column(db.Boolean, default=False)
    email_verification_token = db.Column(db.String(100), nullable=True, index=True)
    email_verified_at = db.Column(db.DateTime, nullable=True)
    password_reset_token = db.Column(db.String(100), nullable=True)
    password_reset_expires_at = db.Column(db.DateTime, nullable=True)
    registration_intent = db.Column(db.String(20), default="user")  # 'user', 'player'
    profile_completed = db.Column(db.Boolean, default=False)
    completion_percentage = db.Column(db.Integer, default=0)
    account_status = db.Column(
        db.String(20), default="ACTIVE"
    )  # 'ACTIVE', 'SUSPENDED', 'DEACTIVATED'
    token_version = db.Column(db.Integer, default=1, nullable=False)
    totp_secret = db.Column(db.String(255), nullable=True)
    is_2fa_enabled = db.Column(db.Boolean, default=False, nullable=False)
    last_totp_timestep = db.Column(db.Integer, nullable=True)
    two_factor_backup_codes = db.Column(db.Text, nullable=True)

    tournaments = db.relationship("Tournament", backref="owner", lazy=True)
    players = db.relationship("Player", backref="owner", lazy=True)
    devices = db.relationship(
        "DeviceRegistration", backref="user", lazy=True, cascade="all, delete-orphan"
    )
    notifications = db.relationship(
        "InAppNotification", backref="user", lazy=True, cascade="all, delete-orphan"
    )
    notification_preferences = db.relationship(
        "UserNotificationPreferences", backref="user", uselist=False, cascade="all, delete-orphan"
    )

    def set_password(self, password):
        from werkzeug.security import generate_password_hash

        self.password_hash = generate_password_hash(password)

    def check_password(self, password):
        from werkzeug.security import check_password_hash

        return check_password_hash(self.password_hash, password)

    @property
    def is_authenticated(self):
        return True

    @property
    def is_active(self):
        return self.account_status == "ACTIVE"

    @property
    def is_anonymous(self):
        return False

    @validates("username")
    def _validate_username(self, _key, value):
        return normalize_username(value) or value

    @validates("email")
    def _validate_email(self, _key, value):
        return normalize_email(value) or value

    @validates("phone_number")
    def _validate_phone_number(self, _key, value):
        return normalize_phone(value)

    @validates("full_name")
    def _validate_full_name(self, _key, value):
        return collapse_spaces(value)

    @validates("account_status")
    def _validate_account_status(self, _key, value):
        cleaned = blank_to_none(value)
        return cleaned.upper() if cleaned else "ACTIVE"


class RefreshToken(db.Model):
    """Tracks issued refresh tokens for rotation and reuse detection."""

    __tablename__ = "refresh_tokens"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    jti = db.Column(db.String(64), unique=True, nullable=False, index=True)
    family_id = db.Column(db.String(64), nullable=False, index=True)
    is_revoked = db.Column(db.Boolean, default=False, nullable=False)
    expires_at = db.Column(db.DateTime, nullable=False)
    created_at = db.Column(db.DateTime, default=now_utc, nullable=False)


class UserSession(db.Model):
    """Tracks individual web sessions and API access tokens for per-device logout."""

    __tablename__ = "user_sessions"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    session_id = db.Column(db.String(64), unique=True, nullable=False, index=True)
    is_revoked = db.Column(db.Boolean, default=False, nullable=False)
    expires_at = db.Column(db.DateTime, nullable=False)
    created_at = db.Column(db.DateTime, default=now_utc, nullable=False)


class AccountLinkRequest(db.Model):
    """Pending confirmation token for linking/merging a secondary user account."""

    __tablename__ = "account_link_requests"

    id = db.Column(db.Integer, primary_key=True)
    primary_user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    secondary_user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    token = db.Column(db.String(100), unique=True, nullable=False, index=True)
    expires_at = db.Column(db.DateTime, nullable=False)
    consumed_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=now_utc, nullable=False)


class Player(db.Model):
    __tablename__ = "players"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    name = db.Column(db.String(100), nullable=False)
    registration_no = db.Column(db.String(100), nullable=True)
    dob = db.Column(db.Date, nullable=True)
    email = db.Column(db.String(120), nullable=True)
    contact_number = db.Column(db.String(50), nullable=True)
    height = db.Column(db.String(50), nullable=True)
    weight = db.Column(db.String(50), nullable=True)
    gender = db.Column(db.String(20), nullable=False, default="Male")  # e.g. Male, Female, Other
    blood_group = db.Column(db.String(10), nullable=True)
    nationality = db.Column(db.String(100), nullable=True)
    address = db.Column(db.Text, nullable=True)
    coach = db.Column(db.String(100), nullable=True)
    academy = db.Column(db.String(100), nullable=True)
    registration_details = db.Column(db.Text, nullable=True)
    registration_date = db.Column(db.Date, nullable=True)
    registration_validity = db.Column(db.Date, nullable=True)
    current_status = db.Column(db.String(50), default="Active")
    age_category = db.Column(
        db.String(50), nullable=False, default="Open"
    )  # Canonical Age Category
    avatar_url = db.Column(db.String(500), nullable=True)
    bio = db.Column(db.Text, nullable=True)
    total_points = db.Column(db.Float, default=0.0)
    matches_played = db.Column(db.Integer, default=0)
    matches_won = db.Column(db.Integer, default=0)
    matches_lost = db.Column(db.Integer, default=0)
    created_at = db.Column(db.DateTime, default=now_utc)

    # Onboarding & Athletic profile extensions
    profile_status = db.Column(db.String(20), default="incomplete")  # 'incomplete', 'complete'
    emergency_contact_name = db.Column(db.String(100), nullable=True)
    emergency_contact_phone = db.Column(db.String(20), nullable=True)
    primary_sport = db.Column(db.String(50), default="Tennis")
    skill_level = db.Column(db.String(20), nullable=True)
    preferred_competition_category = db.Column(db.String(50), nullable=True)
    is_dummy = db.Column(db.Boolean, default=False, nullable=False)

    # Relationships
    tournament_records = db.relationship(
        "PlayerTournamentRecord", backref="player", lazy=True, cascade="all, delete-orphan"
    )
    participants = db.relationship(
        "Participant", foreign_keys="Participant.player_id", backref="player", lazy=True
    )

    @property
    def mobile(self):
        return self.contact_number

    @mobile.setter
    def mobile(self, val):
        self.contact_number = val

    @property
    def age(self):
        if self.dob:
            from datetime import date

            today = date.today()
            return (
                today.year
                - self.dob.year
                - ((today.month, today.day) < (self.dob.month, self.dob.day))
            )
        return None

    @validates("name", "academy", "coach", "nationality")
    def _validate_collapsed_fields(self, key, value):
        if key == "name":
            cleaned = normalize_player_name(value)
            return value if cleaned is None else cleaned
        return collapse_spaces(value)

    @validates("email")
    def _validate_email(self, _key, value):
        return normalize_email(value)

    @validates("contact_number", "emergency_contact_phone")
    def _validate_phones(self, _key, value):
        return normalize_phone(value)

    @validates("gender")
    def _validate_gender(self, _key, value):
        return normalize_gender(value, default="Male")

    @validates("skill_level")
    def _validate_skill_level(self, _key, value):
        return normalize_skill_level(value)

    @validates("blood_group", "address", "bio", "avatar_url", "emergency_contact_name")
    def _validate_nullable_text(self, _key, value):
        return blank_to_none(value)


def calculate_age_from_dob(dob):
    if not dob:
        return None

    today = date.today()
    return today.year - dob.year - ((today.month, today.day) < (dob.month, dob.day))


def estimate_dob_from_age(age):
    if age is None:
        return None
    try:
        age_int = int(age)
        from datetime import date

        today = date.today()
        return date(today.year - age_int, 1, 1)
    except (ValueError, TypeError):
        return None


def determine_age_category(age=None, dob=None):
    from app.domain.constants import calculate_canonical_age_category

    if dob:
        return calculate_canonical_age_category(dob)
    if age is None:
        return "Open"
    try:
        age_int = int(age)
    except (ValueError, TypeError):
        return "Open"

    synthetic_dob = date(date.today().year - age_int, 1, 1)
    return calculate_canonical_age_category(synthetic_dob)


class PlayerTournamentRecord(db.Model):
    __tablename__ = "player_tournament_records"

    id = db.Column(db.Integer, primary_key=True)
    player_id = db.Column(db.Integer, db.ForeignKey("players.id"), nullable=False)
    tournament_name = db.Column(db.String(200), nullable=False)
    level = db.Column(db.String(50), default="Regular")  # Regular, State, National
    round_reached = db.Column(db.String(50))  # Round 1, Round 2, QF, SF, Runner-up, Winner
    points_earned = db.Column(db.Float, default=0.0)
    is_manual = db.Column(db.Boolean, default=False)
    date_recorded = db.Column(db.DateTime, default=now_utc)


class PlayerCategoryTier(db.Model):
    __tablename__ = "player_category_tiers"

    id = db.Column(db.Integer, primary_key=True)
    category_id = db.Column(db.Integer, db.ForeignKey("categories.id"), nullable=False)
    player_id = db.Column(db.Integer, db.ForeignKey("players.id"), nullable=False)
    tier = db.Column(db.String(10), nullable=False)  # 'A', 'B', 'C', 'D', 'E'
    role = db.Column(db.String(20), default="player")  # 'captain', 'vice_captain', 'player'
    is_drafted = db.Column(db.Boolean, default=False)
    created_at = db.Column(db.DateTime, default=now_utc)

    player = db.relationship(
        "Player", backref=db.backref("category_tiers", cascade="all, delete-orphan")
    )
    category = db.relationship(
        "Category", backref=db.backref("player_tiers", cascade="all, delete-orphan")
    )


class TeamMember(db.Model):
    __tablename__ = "team_members"

    id = db.Column(db.Integer, primary_key=True)
    participant_id = db.Column(db.Integer, db.ForeignKey("participants.id"), nullable=False)
    player_id = db.Column(db.Integer, db.ForeignKey("players.id"), nullable=False)
    role = db.Column(db.String(20), default="member")  # 'captain', 'vice_captain', 'member'
    tier = db.Column(db.String(10))  # 'A', 'B', 'C', 'D', 'E'
    roster_order = db.Column(db.Integer, default=1)  # 1 to 5
    is_absent = db.Column(db.Boolean, default=False, nullable=False)
    is_unfit = db.Column(db.Boolean, default=False, nullable=False)
    created_at = db.Column(db.DateTime, default=now_utc)

    participant = db.relationship(
        "Participant", backref=db.backref("team_members", cascade="all, delete-orphan")
    )
    player = db.relationship(
        "Player", backref=db.backref("team_memberships", cascade="all, delete-orphan")
    )


class Registration(db.Model):
    __tablename__ = "registrations"
    __table_args__ = (
        db.UniqueConstraint(
            "tournament_id", "category_id", "player_id", name="uq_tournament_category_player"
        ),
        db.Index("idx_registrations_user_tourn", "user_id", "tournament_id"),
    )

    id = db.Column(db.Integer, primary_key=True)
    tournament_id = db.Column(db.Integer, db.ForeignKey("tournaments.id"), nullable=False)
    category_id = db.Column(db.Integer, db.ForeignKey("categories.id"), nullable=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    player_id = db.Column(db.Integer, db.ForeignKey("players.id"), nullable=False)
    player2_id = db.Column(db.Integer, db.ForeignKey("players.id"), nullable=True)
    partner_name = db.Column(db.String(100))
    partner_mobile = db.Column(db.String(20))
    status = db.Column(db.String(20), default="pending")  # pending, approved, rejected
    payment_status = db.Column(db.String(20), default="pending")  # pending, paid, refunded
    amount_due = db.Column(db.Float, default=0.0)
    transaction_id = db.Column(db.String(100))  # User's submitted UPI transaction ID
    payment_method = db.Column(db.String(50), nullable=True)  # online, cash, free
    academy_id_snapshot = db.Column(
        db.Integer, db.ForeignKey("academies.id"), nullable=True
    )  # Snapshot of player's academy at registration
    created_at = db.Column(db.DateTime, default=now_utc)

    # Relationships
    tournament = db.relationship(
        "Tournament", backref=db.backref("registrations", cascade="all, delete-orphan")
    )
    category = db.relationship(
        "Category", backref=db.backref("registrations", cascade="all, delete-orphan")
    )
    user = db.relationship(
        "User", backref=db.backref("registrations", cascade="all, delete-orphan")
    )
    player = db.relationship("Player", foreign_keys=[player_id])
    player2 = db.relationship("Player", foreign_keys=[player2_id])
    academy_snapshot = db.relationship("Academy", foreign_keys=[academy_id_snapshot])

    @validates("partner_name")
    def _validate_partner_name(self, _key, value):
        return normalize_player_name(value)

    @validates("partner_mobile")
    def _validate_partner_mobile(self, _key, value):
        return normalize_phone(value)

    @validates("transaction_id")
    def _validate_transaction_id(self, _key, value):
        cleaned = blank_to_none(value)
        return cleaned.replace(" ", "").upper() if cleaned else None

    @validates("status", "payment_status", "payment_method")
    def _validate_lowercase_fields(self, _key, value):
        cleaned = blank_to_none(value)
        return cleaned.lower() if cleaned else None
