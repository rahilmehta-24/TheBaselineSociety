"""AuditLog, ParticipantImportBatch, TournamentExpense, and TournamentSponsor ORM models."""

from datetime import date

from sqlalchemy.orm import validates

from app.domain.models.base import db
from app.services.utils.time_utils import now_utc
from app.services.utils.validation import blank_to_none, collapse_spaces, normalize_phone


class AuditLog(db.Model):
    __tablename__ = "audit_logs"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    action_type = db.Column(db.String(100), nullable=False)
    target_id = db.Column(db.Integer)
    target_name = db.Column(db.String(200))
    reason = db.Column(db.String(100), nullable=False)
    explanation = db.Column(db.Text)
    details = db.Column(db.Text)  # JSON diffs or additional metadata
    created_at = db.Column(db.DateTime, default=now_utc)

    user = db.relationship(
        "User", backref=db.backref("audit_logs", cascade="all, delete-orphan"), lazy=True
    )


class ParticipantImportBatch(db.Model):
    __tablename__ = "import_batches"

    id = db.Column(db.Integer, primary_key=True)
    tournament_id = db.Column(
        db.Integer, db.ForeignKey("tournaments.id", ondelete="CASCADE"), nullable=False
    )
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    filename = db.Column(db.String(255), nullable=False)
    file_hash = db.Column(db.String(64), nullable=False, index=True)
    total_rows = db.Column(db.Integer, default=0)
    valid_rows = db.Column(db.Integer, default=0)
    invalid_rows = db.Column(db.Integer, default=0)
    duplicate_rows = db.Column(db.Integer, default=0)
    imported_rows = db.Column(db.Integer, default=0)
    status = db.Column(db.String(30), default="PENDING_CONFIRMATION", nullable=False)
    error_data = db.Column(db.Text, nullable=True)  # JSON-encoded array of row errors
    created_at = db.Column(db.DateTime, default=now_utc)
    completed_at = db.Column(db.DateTime, nullable=True)

    tournament = db.relationship(
        "Tournament", backref=db.backref("import_batches", cascade="all, delete-orphan"), lazy=True
    )
    user = db.relationship(
        "User", backref=db.backref("import_batches", cascade="all, delete-orphan"), lazy=True
    )


class TournamentExpense(db.Model):
    __tablename__ = "tournament_expenses"

    id = db.Column(db.Integer, primary_key=True)
    tournament_id = db.Column(
        db.Integer, db.ForeignKey("tournaments.id", ondelete="CASCADE"), nullable=False, index=True
    )
    title = db.Column(db.String(200), nullable=False)
    category = db.Column(
        db.String(50), nullable=False, default="other"
    )  # venue, balls, trophies, prizes, staff, hospitality, marketing, other
    amount = db.Column(db.Float, nullable=False, default=0.0)
    payment_method = db.Column(db.String(50), default="cash")  # cash, upi, bank_transfer, card
    reference_number = db.Column(db.String(100), nullable=True)
    notes = db.Column(db.Text, nullable=True)
    incurred_date = db.Column(db.Date, default=date.today)
    created_at = db.Column(db.DateTime, default=now_utc)

    tournament = db.relationship(
        "Tournament", backref=db.backref("expenses", cascade="all, delete-orphan", lazy=True)
    )

    @validates("reference_number")
    def _validate_reference_number(self, _key, value):
        cleaned = blank_to_none(value)
        return cleaned.replace(" ", "").upper() if cleaned else None


class TournamentSponsor(db.Model):
    __tablename__ = "tournament_sponsors"

    id = db.Column(db.Integer, primary_key=True)
    tournament_id = db.Column(
        db.Integer, db.ForeignKey("tournaments.id", ondelete="CASCADE"), nullable=False, index=True
    )
    name = db.Column(db.String(200), nullable=False)
    tier = db.Column(
        db.String(50), default="Co-Sponsor"
    )  # Title Sponsor, Co-Sponsor, Equipment, Nutrition, Medical, Associate
    amount = db.Column(db.Float, nullable=False, default=0.0)
    status = db.Column(db.String(20), default="received")  # received, pledged
    payment_method = db.Column(db.String(50), default="bank_transfer")
    contact_person = db.Column(db.String(100), nullable=True)
    contact_phone = db.Column(db.String(20), nullable=True)
    deliverables = db.Column(db.String(255), nullable=True)
    created_at = db.Column(db.DateTime, default=now_utc)

    tournament = db.relationship(
        "Tournament", backref=db.backref("sponsors", cascade="all, delete-orphan", lazy=True)
    )

    @validates("name", "contact_person")
    def _validate_collapsed(self, key, value):
        cleaned = collapse_spaces(value)
        if key == "name" and cleaned is None:
            return value
        return cleaned

    @validates("contact_phone")
    def _validate_contact_phone(self, _key, value):
        return normalize_phone(value)
