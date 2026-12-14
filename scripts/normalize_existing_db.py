"""Idempotent database normalization and duplicate-detection CLI script.

Usage:
    ./venv/bin/python scripts/normalize_existing_db.py --dry-run
    ./venv/bin/python scripts/normalize_existing_db.py --report-duplicates
    ./venv/bin/python scripts/normalize_existing_db.py --apply
"""

import argparse
from collections import defaultdict
import os
import sys
from typing import Any, Dict, List, Tuple

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app import create_app
from app.domain.models import (
    Academy,
    AcademyApplication,
    Category,
    Match,
    Participant,
    Player,
    Registration,
    Tournament,
    TournamentExpense,
    TournamentSponsor,
    User,
    db,
)
from app.services.utils.validation import (
    blank_to_none,
    collapse_spaces,
    normalize_court_name,
    normalize_court_names_csv,
    normalize_email,
    normalize_gender,
    normalize_phone,
    normalize_skill_level,
    normalize_username,
)


def find_duplicates() -> Dict[str, List[Dict[str, Any]]]:
    """Scan existing DB tables for potential duplicates after normalization (read-only)."""
    report: Dict[str, List[Dict[str, Any]]] = {
        "users_by_email": [],
        "users_by_username": [],
        "players_by_email": [],
        "players_by_phone": [],
        "players_by_name": [],
        "participants_in_category": [],
    }

    users_email_map: Dict[str, List[int]] = defaultdict(list)
    users_uname_map: Dict[str, List[int]] = defaultdict(list)
    for u in User.query.order_by(User.id.asc()).all():
        em = normalize_email(u.email)
        un = normalize_username(u.username)
        if em:
            users_email_map[em].append(u.id)
        if un:
            users_uname_map[un].append(u.id)

    for key, ids in users_email_map.items():
        if len(ids) > 1:
            report["users_by_email"].append({"key": key, "ids": ids})
    for key, ids in users_uname_map.items():
        if len(ids) > 1:
            report["users_by_username"].append({"key": key, "ids": ids})

    players_email_map: Dict[str, List[int]] = defaultdict(list)
    players_phone_map: Dict[str, List[int]] = defaultdict(list)
    players_name_map: Dict[str, List[int]] = defaultdict(list)
    for p in Player.query.order_by(Player.id.asc()).all():
        em = normalize_email(p.email)
        ph = normalize_phone(p.contact_number)
        nm = (collapse_spaces(p.name) or "").lower()
        if em:
            players_email_map[em].append(p.id)
        if ph:
            players_phone_map[ph].append(p.id)
        if nm:
            players_name_map[nm].append(p.id)

    for key, ids in players_email_map.items():
        if len(ids) > 1:
            report["players_by_email"].append({"key": key, "ids": ids})
    for key, ids in players_phone_map.items():
        if len(ids) > 1:
            report["players_by_phone"].append({"key": key, "ids": ids})
    for key, ids in players_name_map.items():
        if len(ids) > 1:
            report["players_by_name"].append({"key": key, "ids": ids})

    part_map: Dict[Tuple[Any, Any, str], List[int]] = defaultdict(list)
    for part in Participant.query.order_by(Participant.id.asc()).all():
        nm = (collapse_spaces(part.name) or "").lower()
        if nm:
            part_map[(part.tournament_id, part.category_id, nm)].append(part.id)
    for (tid, cid, nm), ids in part_map.items():
        if len(ids) > 1:
            report["participants_in_category"].append(
                {"tournament_id": tid, "category_id": cid, "name": nm, "ids": ids}
            )

    return report


def normalize_database(apply: bool = False) -> Dict[str, Any]:
    """Normalize existing database rows in-place without deleting any records."""
    changes: Dict[str, int] = defaultdict(int)
    warnings: List[str] = []

    seen_emails = set()
    seen_usernames = set()

    for u in User.query.order_by(User.id.asc()).all():
        new_uname = normalize_username(u.username) or u.username
        new_email = normalize_email(u.email) or u.email
        new_phone = normalize_phone(u.phone_number)
        new_full_name = collapse_spaces(u.full_name)
        new_status = (blank_to_none(u.account_status) or "ACTIVE").upper()

        if new_uname in seen_usernames:
            warnings.append(
                f"Skipped User(id={u.id}) username='{u.username}' -> '{new_uname}' (collision)"
            )
            new_uname = u.username
        seen_usernames.add(new_uname)

        if new_email in seen_emails:
            warnings.append(
                f"Skipped User(id={u.id}) email='{u.email}' -> '{new_email}' (collision)"
            )
            new_email = u.email
        seen_emails.add(new_email)

        row_changed = (
            u.username != new_uname
            or u.email != new_email
            or u.phone_number != new_phone
            or u.full_name != new_full_name
            or u.account_status != new_status
        )
        if row_changed:
            changes["users"] += 1
            if apply:
                u.username = new_uname
                u.email = new_email
                u.phone_number = new_phone
                u.full_name = new_full_name
                u.account_status = new_status

    for p in Player.query.order_by(Player.id.asc()).all():
        updates = {
            "name": collapse_spaces(p.name) or p.name,
            "email": normalize_email(p.email),
            "contact_number": normalize_phone(p.contact_number),
            "emergency_contact_phone": normalize_phone(p.emergency_contact_phone),
            "gender": normalize_gender(p.gender, default="Male"),
            "skill_level": normalize_skill_level(p.skill_level),
            "academy": collapse_spaces(p.academy),
            "coach": collapse_spaces(p.coach),
            "nationality": collapse_spaces(p.nationality),
            "blood_group": blank_to_none(p.blood_group),
            "address": blank_to_none(p.address),
            "bio": blank_to_none(p.bio),
            "avatar_url": blank_to_none(p.avatar_url),
            "emergency_contact_name": blank_to_none(p.emergency_contact_name),
        }
        if any(getattr(p, k) != v for k, v in updates.items()):
            changes["players"] += 1
            if apply:
                for k, v in updates.items():
                    setattr(p, k, v)

    for part in Participant.query.order_by(Participant.id.asc()).all():
        updates = {
            "name": collapse_spaces(part.name) or part.name,
            "partner_name": collapse_spaces(part.partner_name),
            "email": normalize_email(part.email),
            "mobile": normalize_phone(part.mobile),
            "partner_mobile": normalize_phone(part.partner_mobile),
            "gender": normalize_gender(part.gender),
            "payment_method": (blank_to_none(part.payment_method) or "").lower() or None,
            "payment_status": (blank_to_none(part.payment_status) or "").lower() or None,
        }
        if any(getattr(part, k) != v for k, v in updates.items()):
            changes["participants"] += 1
            if apply:
                for k, v in updates.items():
                    setattr(part, k, v)

    for reg in Registration.query.order_by(Registration.id.asc()).all():
        tx = blank_to_none(reg.transaction_id)
        updates = {
            "partner_name": collapse_spaces(reg.partner_name),
            "partner_mobile": normalize_phone(reg.partner_mobile),
            "transaction_id": tx.replace(" ", "").upper() if tx else None,
            "status": (blank_to_none(reg.status) or "").lower() or None,
            "payment_status": (blank_to_none(reg.payment_status) or "").lower() or None,
            "payment_method": (blank_to_none(reg.payment_method) or "").lower() or None,
        }
        if any(getattr(reg, k) != v for k, v in updates.items()):
            changes["registrations"] += 1
            if apply:
                for k, v in updates.items():
                    setattr(reg, k, v)

    for t in Tournament.query.order_by(Tournament.id.asc()).all():
        updates = {
            "name": collapse_spaces(t.name) or t.name,
            "payment_upi_id": normalize_email(t.payment_upi_id),
            "court_names": normalize_court_names_csv(t.court_names),
            "description": blank_to_none(t.description),
            "game_info": blank_to_none(t.game_info),
            "status": (blank_to_none(t.status) or "setup").lower(),
        }
        if any(getattr(t, k) != v for k, v in updates.items()):
            changes["tournaments"] += 1
            if apply:
                for k, v in updates.items():
                    setattr(t, k, v)

    for c in Category.query.order_by(Category.id.asc()).all():
        updates = {
            "name": collapse_spaces(c.name) or c.name,
            "court_names": normalize_court_names_csv(c.court_names),
            "status": (blank_to_none(c.status) or "setup").lower(),
        }
        if any(getattr(c, k) != v for k, v in updates.items()):
            changes["categories"] += 1
            if apply:
                for k, v in updates.items():
                    setattr(c, k, v)

    for model, table_key in ((Academy, "academies"), (AcademyApplication, "academy_applications")):
        for rec in model.query.order_by(model.id.asc()).all():
            updates = {
                "name": collapse_spaces(rec.name) or rec.name,
                "city": collapse_spaces(rec.city),
                "state": collapse_spaces(rec.state),
                "country": collapse_spaces(rec.country),
                "contact_email": normalize_email(rec.contact_email) or rec.contact_email,
                "contact_phone": normalize_phone(rec.contact_phone),
                "description": blank_to_none(rec.description),
                "address": blank_to_none(rec.address),
                "website_url": blank_to_none(rec.website_url),
                "sports_offered": blank_to_none(rec.sports_offered),
            }
            if any(getattr(rec, k) != v for k, v in updates.items()):
                changes[table_key] += 1
                if apply:
                    for k, v in updates.items():
                        setattr(rec, k, v)

    for m in Match.query.order_by(Match.id.asc()).all():
        updates = {
            "court_name": normalize_court_name(m.court_name),
            "score1": blank_to_none(m.score1),
            "score2": blank_to_none(m.score2),
        }
        if any(getattr(m, k) != v for k, v in updates.items()):
            changes["matches"] += 1
            if apply:
                for k, v in updates.items():
                    setattr(m, k, v)

    for exp in TournamentExpense.query.order_by(TournamentExpense.id.asc()).all():
        ref = blank_to_none(exp.reference_number)
        new_ref = ref.replace(" ", "").upper() if ref else None
        if exp.reference_number != new_ref:
            changes["tournament_expenses"] += 1
            if apply:
                exp.reference_number = new_ref

    for sp in TournamentSponsor.query.order_by(TournamentSponsor.id.asc()).all():
        updates = {
            "name": collapse_spaces(sp.name) or sp.name,
            "contact_person": collapse_spaces(sp.contact_person),
            "contact_phone": normalize_phone(sp.contact_phone),
        }
        if any(getattr(sp, k) != v for k, v in updates.items()):
            changes["tournament_sponsors"] += 1
            if apply:
                for k, v in updates.items():
                    setattr(sp, k, v)

    if apply:
        db.session.commit()

    return {"applied": apply, "changes": dict(changes), "warnings": warnings}


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Normalize existing database values and optionally report duplicate records."
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Commit normalized values to the database (default is read-only --dry-run).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview changes without modifying the database (default).",
    )
    parser.add_argument(
        "--report-duplicates",
        action="store_true",
        help="Print a read-only report of potential duplicate records after normalization.",
    )
    args = parser.parse_args()

    app = create_app()
    with app.app_context():
        if args.report_duplicates:
            dup_report = find_duplicates()
            print("=== Duplicate Detection Report ===")
            total_groups = 0
            for section, items in dup_report.items():
                print(f"{section}: {len(items)} group(s)")
                for item in items:
                    print(f"  - {item}")
                total_groups += len(items)
            if total_groups == 0:
                print("No duplicates found.")

        result = normalize_database(apply=bool(args.apply))
        mode = "APPLY" if result["applied"] else "DRY-RUN"
        print(f"=== Database Normalization ({mode}) ===")
        if result["changes"]:
            for table, count in sorted(result["changes"].items()):
                print(
                    f"  {table}: {count} row(s) {'updated' if result['applied'] else 'to update'}"
                )
        else:
            print("  No rows require normalization.")
        for w in result["warnings"]:
            print(f"  WARNING: {w}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
