"""Academy, membership, application, and announcement ORM models."""

from app.services.utils.time_utils import now_ist
from app.domain.models.base import db


class Academy(db.Model):
    __tablename__ = "academies"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(200), nullable=False)
    url_slug = db.Column(db.String(200), unique=True, nullable=False)
    description = db.Column(db.Text)
    owner_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    status = db.Column(
        db.String(20), default="PENDING", nullable=False
    )  # PENDING, ACTIVE, REJECTED, SUSPENDED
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
    created_at = db.Column(db.DateTime, default=now_ist)

    # Relationships
    owner = db.relationship("User", foreign_keys=[owner_id], backref="owned_academies")
    verifier = db.relationship("User", foreign_keys=[verified_by_id])
    tournaments = db.relationship("Tournament", backref="academy", lazy=True)
    announcements = db.relationship(
        "AcademyAnnouncement", backref="academy", lazy=True, cascade="all, delete-orphan"
    )
    members = db.relationship(
        "AcademyMember", backref="academy", lazy=True, cascade="all, delete-orphan"
    )


class AcademyMember(db.Model):
    __tablename__ = "academy_members"

    id = db.Column(db.Integer, primary_key=True)
    academy_id = db.Column(db.Integer, db.ForeignKey("academies.id"), nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    role = db.Column(db.String(50), default="member")  # owner, admin, head_coach, coach, member
    assigned_coach_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    membership_status = db.Column(
        db.String(20), default="ACTIVE", nullable=False
    )  # ACTIVE, INACTIVE, TRANSFERRED, REMOVED
    joined_at = db.Column(db.DateTime, default=now_ist)
    left_at = db.Column(db.DateTime, nullable=True)

    user = db.relationship(
        "User",
        foreign_keys=[user_id],
        backref=db.backref("academy_memberships", cascade="all, delete-orphan"),
    )
    assigned_coach = db.relationship("User", foreign_keys=[assigned_coach_id])

    __table_args__ = (db.Index("idx_academy_members_user_status", "user_id", "membership_status"),)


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
    created_at = db.Column(db.DateTime, default=now_ist)

    # Relationships
    applicant = db.relationship("User", foreign_keys=[applicant_id], backref="academy_applications")
    reviewer = db.relationship("User", foreign_keys=[reviewed_by_id])
    academy = db.relationship("Academy", foreign_keys=[academy_id])


class AcademyAnnouncement(db.Model):
    __tablename__ = "academy_announcements"

    id = db.Column(db.Integer, primary_key=True)
    academy_id = db.Column(db.Integer, db.ForeignKey("academies.id"), nullable=False)
    author_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    title = db.Column(db.String(200), nullable=False)
    content = db.Column(db.Text, nullable=False)
    created_at = db.Column(db.DateTime, default=now_ist)

    author = db.relationship("User", backref="academy_announcements")
