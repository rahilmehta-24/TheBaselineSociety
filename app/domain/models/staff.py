"""Tournament staff, device registration, and notification ORM models."""

from app.services.utils.time_utils import now_utc
import enum
from app.domain.models.base import db


class TournamentStaffRole(enum.Enum):
    MANAGER = "manager"  # Can edit schedule, categories, matches
    OFFICIAL = "official"  # Can score matches & manage courts
    SCORER = "scorer"  # Can only enter scores for assigned matches


class TournamentStaff(db.Model):
    __tablename__ = "tournament_staff"

    id = db.Column(db.Integer, primary_key=True)
    tournament_id = db.Column(
        db.Integer, db.ForeignKey("tournaments.id", ondelete="CASCADE"), nullable=False
    )
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=True)
    role = db.Column(db.String(20), default="official", nullable=False)
    assigned_court = db.Column(db.String(50), nullable=True)
    access_pin = db.Column(db.String(6), nullable=True)
    pin_expires_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=now_utc)

    tournament = db.relationship(
        "Tournament", backref=db.backref("staff_members", cascade="all, delete-orphan")
    )
    user = db.relationship(
        "User", backref=db.backref("staff_assignments", cascade="all, delete-orphan")
    )

    __table_args__ = (
        db.UniqueConstraint("tournament_id", "user_id", name="uq_tournament_user_staff"),
    )


class DeviceRegistration(db.Model):
    __tablename__ = "device_registrations"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    device_token = db.Column(db.String(512), unique=True, nullable=False)
    platform = db.Column(db.String(20), nullable=False)  # 'android', 'ios'
    device_name = db.Column(db.String(100), nullable=True)
    os_version = db.Column(db.String(50), nullable=True)
    app_version = db.Column(db.String(50), nullable=True)
    is_active = db.Column(db.Boolean, default=True)
    created_at = db.Column(db.DateTime, default=now_utc)
    updated_at = db.Column(db.DateTime, default=now_utc, onupdate=now_utc)

    __table_args__ = (
        db.Index("idx_device_reg_user", "user_id"),
        db.Index("idx_device_reg_token", "device_token"),
    )


class InAppNotification(db.Model):
    __tablename__ = "in_app_notifications"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    title = db.Column(db.String(150), nullable=False)
    body = db.Column(db.Text, nullable=False)
    notification_type = db.Column(
        db.String(50), nullable=False
    )  # match_call, draw_published, registration_update, etc.
    reference_type = db.Column(db.String(50), nullable=True)  # match, tournament, category, academy
    reference_id = db.Column(db.Integer, nullable=True)
    is_read = db.Column(db.Boolean, default=False)
    read_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=now_utc)

    __table_args__ = (
        db.Index("idx_notifications_user_unread", "user_id", "is_read", "created_at"),
    )


class UserNotificationPreferences(db.Model):
    __tablename__ = "user_notification_preferences"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), unique=True, nullable=False
    )
    notify_match_called = db.Column(db.Boolean, default=True)
    notify_draw_published = db.Column(db.Boolean, default=True)
    notify_registration_updates = db.Column(db.Boolean, default=True)
    notify_match_results = db.Column(db.Boolean, default=True)
    notify_academy_announcements = db.Column(db.Boolean, default=True)
    updated_at = db.Column(db.DateTime, default=now_utc, onupdate=now_utc)
