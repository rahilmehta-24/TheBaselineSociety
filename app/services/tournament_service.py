"""Domain service helpers for tournament staff, court PINs, expenses, and sponsors."""

import secrets
from datetime import timedelta
from typing import Optional

from app.domain.models import (
    TournamentExpense,
    TournamentSponsor,
    TournamentStaff,
    User,
    db,
)
from app.services.utils.time_utils import now_utc
from app.services.utils.validation import parse_date_safe

ALLOWED_EXPENSE_CATEGORIES = frozenset(
    {"venue", "balls", "trophies", "prizes", "staff", "hospitality", "marketing", "other"}
)


def add_or_update_tournament_staff(
    tournament_id: int,
    identifier: str,
    role: str = "official",
    assigned_court: Optional[str] = None,
) -> tuple[bool, str, str]:
    """Assign or update a registered user as tournament staff. Returns (ok, message, flash_cat)."""
    identifier = (identifier or "").strip()
    if not identifier:
        return False, "Please provide an email or username for the staff member.", "error"

    target_user = User.query.filter(
        db.or_(User.email.ilike(identifier), User.username.ilike(identifier))
    ).first()
    if not target_user:
        return (
            False,
            f"User with identifier '{identifier}' not found. Please ask them to register first.",
            "error",
        )

    existing_staff = TournamentStaff.query.filter_by(
        tournament_id=tournament_id, user_id=target_user.id
    ).first()
    if existing_staff:
        existing_staff.role = role
        existing_staff.assigned_court = assigned_court or None
        db.session.commit()
        return (
            True,
            f"Updated staff assignment for {target_user.username} to role '{role}'.",
            "success",
        )

    staff = TournamentStaff(
        tournament_id=tournament_id,
        user_id=target_user.id,
        role=role,
        assigned_court=assigned_court or None,
    )
    db.session.add(staff)
    db.session.commit()
    return True, f"Added {target_user.username} as tournament {role}.", "success"


def generate_court_pin(
    tournament_id: int,
    role: str = "official",
    assigned_court: Optional[str] = None,
    hours_valid: int = 24,
) -> tuple[str, str]:
    """Generate a unique, cryptographically random 6-digit court access PIN."""
    now = now_utc()
    pin = None
    for _ in range(25):
        candidate = f"{secrets.randbelow(900000) + 100000}"
        conflict = TournamentStaff.query.filter(
            TournamentStaff.access_pin == candidate,
            db.or_(
                TournamentStaff.pin_expires_at.is_(None),
                TournamentStaff.pin_expires_at > now,
            ),
        ).first()
        if not conflict:
            pin = candidate
            break
    if not pin:
        raise RuntimeError("Unable to allocate a unique 6-digit court PIN. Please try again.")

    expires_at = now + timedelta(hours=hours_valid)
    staff_pin = TournamentStaff(
        tournament_id=tournament_id,
        user_id=None,
        role=role,
        assigned_court=assigned_court or None,
        access_pin=pin,
        pin_expires_at=expires_at,
    )
    db.session.add(staff_pin)
    db.session.commit()
    msg = (
        f"Generated Court Access PIN: {pin} for {assigned_court or 'All Courts'} "
        f"(valid for {hours_valid}h)."
    )
    return pin, msg


def remove_tournament_staff(tournament_id: int, staff_id: Optional[int]) -> bool:
    if not staff_id:
        return False
    staff = TournamentStaff.query.filter_by(id=staff_id, tournament_id=tournament_id).first()
    if not staff:
        return False
    db.session.delete(staff)
    db.session.commit()
    return True


def create_tournament_expense(
    tournament_id: int,
    title: str,
    category: str,
    amount_raw: str,
    payment_method: str,
    reference_number: Optional[str],
    notes: Optional[str],
    incurred_date_str: str,
) -> tuple[bool, str, str]:
    title = (title or "").strip()
    if not title or len(title) < 2:
        return False, "Expense title must be at least 2 characters.", "error"

    try:
        amount = float((amount_raw or "0").strip())
    except ValueError:
        amount = -1.0
    if amount <= 0:
        return False, "Expense amount must be greater than ₹0.", "error"

    cat = (category or "other").strip().lower()
    if cat not in ALLOWED_EXPENSE_CATEGORIES:
        cat = "other"

    expense = TournamentExpense(
        tournament_id=tournament_id,
        title=title,
        category=cat,
        amount=round(amount, 2),
        payment_method=(payment_method or "cash").strip().lower(),
        reference_number=(reference_number or "").strip() or None,
        notes=(notes or "").strip() or None,
        incurred_date=parse_date_safe((incurred_date_str or "").strip()) or now_utc().date(),
    )
    db.session.add(expense)
    db.session.commit()
    return True, f"Recorded expense: {title} (₹{amount:,.0f}).", "success"


def delete_tournament_expense(tournament_id: int, expense_id: Optional[int]) -> Optional[str]:
    if not expense_id:
        return None
    exp = TournamentExpense.query.filter_by(id=expense_id, tournament_id=tournament_id).first()
    if not exp:
        return None
    title = exp.title
    db.session.delete(exp)
    db.session.commit()
    return title


def create_tournament_sponsor(
    tournament_id: int,
    name: str,
    tier: str,
    amount_raw: str,
    status: str,
    payment_method: str,
    contact_person: Optional[str],
    contact_phone: Optional[str],
    deliverables: Optional[str],
) -> tuple[bool, str, str]:
    name = (name or "").strip()
    if not name or len(name) < 2:
        return False, "Sponsor name must be at least 2 characters.", "error"

    try:
        amount = float((amount_raw or "0").strip())
    except ValueError:
        amount = -1.0
    if amount < 0:
        return False, "Sponsorship amount cannot be negative.", "error"

    clean_status = (status or "received").strip().lower()
    if clean_status not in {"received", "pledged"}:
        clean_status = "received"

    sponsor = TournamentSponsor(
        tournament_id=tournament_id,
        name=name,
        tier=(tier or "Co-Sponsor").strip(),
        amount=round(amount, 2),
        status=clean_status,
        payment_method=(payment_method or "bank_transfer").strip().lower(),
        contact_person=(contact_person or "").strip() or None,
        contact_phone=(contact_phone or "").strip() or None,
        deliverables=(deliverables or "").strip() or None,
    )
    db.session.add(sponsor)
    db.session.commit()
    return True, f"Added sponsor '{name}' (₹{amount:,.0f}).", "success"


def toggle_tournament_sponsor(
    tournament_id: int, sponsor_id: Optional[int]
) -> Optional[tuple[str, str]]:
    if not sponsor_id:
        return None
    sp = TournamentSponsor.query.filter_by(id=sponsor_id, tournament_id=tournament_id).first()
    if not sp:
        return None
    sp.status = "received" if sp.status == "pledged" else "pledged"
    db.session.commit()
    return sp.name, sp.status


def delete_tournament_sponsor(tournament_id: int, sponsor_id: Optional[int]) -> Optional[str]:
    if not sponsor_id:
        return None
    sp = TournamentSponsor.query.filter_by(id=sponsor_id, tournament_id=tournament_id).first()
    if not sp:
        return None
    name = sp.name
    db.session.delete(sp)
    db.session.commit()
    return name
