"""Academy, batch, membership, application, announcement, and guardian consent ORM models."""

import re
from urllib.parse import urlparse

from sqlalchemy.orm import validates

from app.domain.models.base import db
from app.services.utils.time_utils import now_utc
from app.services.utils.validation import (
    blank_to_none,
    collapse_spaces,
    normalize_email,
    normalize_phone,
)


def normalize_academy_name(value: str | None) -> str:
    """Normalizes an academy name for duplicate detection and fuzzy matching."""
    cleaned = collapse_spaces(value) or ""
    return re.sub(r"[^a-z0-9\s]+", "", cleaned.lower()).strip()


def validate_http_url(value: str | None) -> str | None:
    """Allows only http:// or https:// URLs (or None when blank)."""
    cleaned = blank_to_none(value)
    if not cleaned:
        return None
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        raise ValueError("URL must start with http:// or https:// and include a valid host.")
    return cleaned


class Academy(db.Model):
    __tablename__ = "academies"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(200), nullable=False)
    normalized_name = db.Column(db.String(200), nullable=False, default="", index=True)
    url_slug = db.Column(db.String(200), unique=True, nullable=False)
    description = db.Column(db.Text)
    owner_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    merged_into_id = db.Column(db.Integer, db.ForeignKey("academies.id"), nullable=True)
    status = db.Column(
        db.String(20), default="PENDING", nullable=False
    )  # UNVERIFIED, PENDING, ACTIVE, REJECTED, SUSPENDED, MERGED
    address = db.Column(db.String(255), nullable=True)
    city = db.Column(db.String(100), nullable=True)
    state = db.Column(db.String(100), nullable=True)
    country = db.Column(db.String(100), nullable=True)
    contact_email = db.Column(db.String(120), nullable=True)
    contact_phone = db.Column(db.String(20), nullable=True)
    sports_offered = db.Column(db.Text, nullable=True)
    website_url = db.Column(db.String(255), nullable=True)
    logo_url = db.Column(db.String(255), nullable=True)
    verified_at = db.Column(db.DateTime, nullable=True)
    verified_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    created_at = db.Column(db.DateTime, default=now_utc)

    # Relationships
    owner = db.relationship("User", foreign_keys=[owner_id], backref="owned_academies")
    verifier = db.relationship("User", foreign_keys=[verified_by_id])
    merged_into = db.relationship("Academy", remote_side=[id], foreign_keys=[merged_into_id])
    tournaments = db.relationship("Tournament", backref="academy", lazy=True)
    announcements = db.relationship(
        "AcademyAnnouncement", backref="academy", lazy=True, cascade="all, delete-orphan"
    )
    batches = db.relationship(
        "AcademyBatch", backref="academy", lazy=True, cascade="all, delete-orphan"
    )
    members = db.relationship(
        "AcademyMember", backref="academy", lazy=True, cascade="all, delete-orphan"
    )

    @validates("name")
    def _validate_name(self, _key, value):
        cleaned = collapse_spaces(value)
        if cleaned is None:
            self.normalized_name = ""
            return value
        self.normalized_name = normalize_academy_name(cleaned)
        return cleaned

    @validates("city", "state", "country")
    def _validate_collapsed_fields(self, _key, value):
        return collapse_spaces(value)

    @validates("contact_email")
    def _validate_contact_email(self, _key, value):
        return normalize_email(value)

    @validates("contact_phone")
    def _validate_contact_phone(self, _key, value):
        return normalize_phone(value)

    @validates("website_url", "logo_url")
    def _validate_urls(self, _key, value):
        return validate_http_url(value)

    @validates("description", "address", "sports_offered")
    def _validate_nullable_text(self, _key, value):
        return blank_to_none(value)


class AcademyBatch(db.Model):
    __tablename__ = "academy_batches"

    id = db.Column(db.Integer, primary_key=True)
    academy_id = db.Column(db.Integer, db.ForeignKey("academies.id"), nullable=False, index=True)
    name = db.Column(db.String(120), nullable=False)
    days_of_week = db.Column(db.String(120), nullable=True)
    start_time = db.Column(db.Time, nullable=False)
    end_time = db.Column(db.Time, nullable=False)
    coach_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    created_at = db.Column(db.DateTime, default=now_utc)

    coach = db.relationship("User", foreign_keys=[coach_id])
    members = db.relationship("AcademyMember", backref="batch", lazy=True)

    @validates("name", "days_of_week")
    def _validate_batch_text(self, key, value):
        cleaned = collapse_spaces(value)
        if key == "name" and cleaned is None:
            return value
        return cleaned


class AcademyMember(db.Model):
    __tablename__ = "academy_members"

    id = db.Column(db.Integer, primary_key=True)
    academy_id = db.Column(db.Integer, db.ForeignKey("academies.id"), nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    role = db.Column(db.String(50), default="member")  # owner, manager, coach, member
    assigned_coach_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    batch_id = db.Column(db.Integer, db.ForeignKey("academy_batches.id"), nullable=True, index=True)
    membership_status = db.Column(
        db.String(20), default="ACTIVE", nullable=False
    )  # ACTIVE, PENDING, INVITED, INACTIVE, TRANSFERRED, REMOVED
    source = db.Column(
        db.String(30), default="direct", nullable=False
    )  # direct, registration, invite, csv_import, application, claim
    joined_at = db.Column(db.DateTime, default=now_utc)
    left_at = db.Column(db.DateTime, nullable=True)

    user = db.relationship(
        "User",
        foreign_keys=[user_id],
        backref=db.backref("academy_memberships", cascade="all, delete-orphan"),
    )
    assigned_coach = db.relationship("User", foreign_keys=[assigned_coach_id])

    __table_args__ = (
        db.Index("idx_academy_members_user_status", "user_id", "membership_status"),
        db.Index(
            "uq_academy_members_one_active_per_user",
            "user_id",
            unique=True,
            sqlite_where=db.text("membership_status = 'ACTIVE'"),
            postgresql_where=db.text("membership_status = 'ACTIVE'"),
        ),
        db.Index(
            "uq_academy_members_no_dup_pending",
            "academy_id",
            "user_id",
            unique=True,
            sqlite_where=db.text("membership_status = 'PENDING'"),
            postgresql_where=db.text("membership_status = 'PENDING'"),
        ),
    )


class AcademyApplication(db.Model):
    __tablename__ = "academy_applications"

    id = db.Column(db.Integer, primary_key=True)
    applicant_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    name = db.Column(db.String(200), nullable=False)
    description = db.Column(db.Text, nullable=True)
    address = db.Column(db.String(255), nullable=True)
    city = db.Column(db.String(100), nullable=True)
    state = db.Column(db.String(100), nullable=True)
    country = db.Column(db.String(100), nullable=True)
    contact_email = db.Column(db.String(120), nullable=False)
    contact_phone = db.Column(db.String(20), nullable=True)
    sports_offered = db.Column(db.Text, nullable=True)
    website_url = db.Column(db.String(255), nullable=True)
    status = db.Column(
        db.String(20), default="PENDING", nullable=False
    )  # PENDING, APPROVED, REJECTED
    reviewed_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    reviewed_at = db.Column(db.DateTime, nullable=True)
    rejection_reason = db.Column(db.Text, nullable=True)
    academy_id = db.Column(db.Integer, db.ForeignKey("academies.id"), nullable=True)
    created_at = db.Column(db.DateTime, default=now_utc)

    # Relationships
    applicant = db.relationship("User", foreign_keys=[applicant_id], backref="academy_applications")
    reviewer = db.relationship("User", foreign_keys=[reviewed_by_id])
    academy = db.relationship("Academy", foreign_keys=[academy_id])

    @validates("name", "city", "state", "country")
    def _validate_collapsed_fields(self, key, value):
        cleaned = collapse_spaces(value)
        if key == "name" and cleaned is None:
            return value
        return cleaned

    @validates("contact_email")
    def _validate_contact_email(self, _key, value):
        return normalize_email(value) or value

    @validates("contact_phone")
    def _validate_contact_phone(self, _key, value):
        return normalize_phone(value)

    @validates("website_url")
    def _validate_website_url(self, _key, value):
        return validate_http_url(value)

    @validates("description", "address", "sports_offered")
    def _validate_nullable_text(self, _key, value):
        return blank_to_none(value)


class AcademyAnnouncement(db.Model):
    __tablename__ = "academy_announcements"

    id = db.Column(db.Integer, primary_key=True)
    academy_id = db.Column(db.Integer, db.ForeignKey("academies.id"), nullable=False)
    author_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    title = db.Column(db.String(200), nullable=False)
    content = db.Column(db.Text, nullable=False)
    created_at = db.Column(db.DateTime, default=now_utc)

    author = db.relationship("User", backref="academy_announcements")


class GuardianConsent(db.Model):
    """Verifiable parental/guardian consent record for under-18 players (survives transfers)."""

    __tablename__ = "guardian_consents"

    id = db.Column(db.Integer, primary_key=True)
    player_id = db.Column(db.Integer, db.ForeignKey("players.id"), nullable=False, index=True)
    academy_id = db.Column(db.Integer, db.ForeignKey("academies.id"), nullable=True, index=True)
    guardian_name = db.Column(db.String(120), nullable=False)
    guardian_relationship = db.Column(db.String(50), nullable=False)
    guardian_phone = db.Column(db.String(20), nullable=True)
    guardian_email = db.Column(db.String(120), nullable=True)
    recorded_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    token_hash = db.Column(db.String(128), nullable=False, index=True)
    expires_at = db.Column(db.DateTime, nullable=False)
    consented_at = db.Column(db.DateTime, nullable=True)
    method = db.Column(db.String(20), default="link", nullable=False)  # link, otp
    notice_version = db.Column(db.String(30), default="v1.0", nullable=False)
    revoked_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=now_utc)

    player = db.relationship("Player", backref="guardian_consents")
    academy = db.relationship("Academy", backref="guardian_consents")
    recorded_by = db.relationship("User", foreign_keys=[recorded_by_id])

    @validates("guardian_name", "guardian_relationship")
    def _validate_guardian_text(self, _key, value):
        return collapse_spaces(value) or value

    @validates("guardian_email")
    def _validate_guardian_email(self, _key, value):
        return normalize_email(value)

    @validates("guardian_phone")
    def _validate_guardian_phone(self, _key, value):
        return normalize_phone(value)
