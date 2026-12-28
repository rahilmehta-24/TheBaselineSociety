"""
Export / backfill all existing Player records to their respective ACTIVE (verified) Academy records.

Runs as a dry run by default. Pass `--apply` to write changes to the database.
Respects:
- Verified academies only: skips UNVERIFIED or non-existent academies
- Single Active Academy Membership (never moves a user already ACTIVE elsewhere)
- Under-18 verifiable parental consent (keeps minors PENDING until consent is confirmed)
- Merged academy redirection (follows merged_into_id)
"""

import argparse
import csv
import secrets
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app import create_app, db  # noqa: E402
from app.domain.constants import ACADEMY_ROLE_MEMBER  # noqa: E402
from app.domain.models import (  # noqa: E402
    Academy,
    AcademyMember,
    AuditLog,
    Player,
    Registration,
    User,
    calculate_age_from_dob,
)
from app.domain.models.academy import normalize_academy_name  # noqa: E402
from app.services.academy_service import (  # noqa: E402
    escape_csv_cell,
    get_user_active_academy_membership,
    has_valid_guardian_consent,
)
from app.services.utils.time_utils import now_utc  # noqa: E402

INDEPENDENT_LABELS = {"", "independent", "independent / unaffiliated", "none", "n/a", "na"}


def _resolve_active_academy(academy_name: str) -> Academy | None:
    """Resolves an academy name (any case) to an existing ACTIVE academy, following merges."""
    cleaned = (academy_name or "").strip()
    norm = normalize_academy_name(cleaned)
    if not norm and not cleaned:
        return None

    acad = Academy.query.filter(
        db.or_(
            Academy.normalized_name == norm,
            db.func.lower(Academy.name) == cleaned.lower(),
        ),
        Academy.status.in_(("ACTIVE", "MERGED")),
    ).first()
    if not acad:
        return None

    while acad and acad.status == "MERGED" and acad.merged_into_id:
        acad = db.session.get(Academy, acad.merged_into_id)

    if acad and acad.status == "ACTIVE":
        return acad
    return None


def _ensure_profile_user(player: Player) -> User:
    if player.user_id:
        user = db.session.get(User, player.user_id)
        if user:
            return user

    base = normalize_academy_name(player.name).replace(" ", "_")[:35] or f"player_{player.id}"
    candidate = base
    idx = 1
    while User.query.filter_by(username=candidate).first():
        candidate = f"{base}_{idx}"
        idx += 1

    email = (player.email or "").strip().lower()
    if not email or "@" not in email or User.query.filter(db.func.lower(User.email) == email).first():
        email = f"{candidate}.{secrets.token_hex(3)}@academy.local"

    user = User(
        username=candidate,
        email=email,
        full_name=player.name,
        phone_number=player.contact_number,
        role="player",
        registration_intent="player",
        profile_completed=True,
        account_status="PROFILE_ONLY",
    )
    user.set_password(secrets.token_urlsafe(24))
    db.session.add(user)
    db.session.flush()
    player.user_id = user.id
    return user


def export_players_to_academies(apply: bool = False) -> dict:
    """
    Exports/links all Player records to their respective Academy & AcademyMember records.
    When `apply=False`, rolls back/avoids writes and returns a dry-run summary.
    """
    summary = {
        "total_players": 0,
        "skipped_independent": 0,
        "skipped_unverified": 0,
        "skipped_existing": 0,
        "linked_active": 0,
        "created_pending": 0,
        "exported_rows": [],
        "details": [],
    }

    players = Player.query.order_by(Player.id.asc()).all()
    summary["total_players"] = len(players)

    for player in players:
        acad_name = (player.academy or "").strip()
        target_acad = None

        if acad_name.lower() in INDEPENDENT_LABELS:
            reg = (
                Registration.query.filter(
                    Registration.player_id == player.id,
                    Registration.academy_id_snapshot.isnot(None),
                )
                .order_by(Registration.id.desc())
                .first()
            )
            if reg and reg.academy_id_snapshot:
                cand = db.session.get(Academy, reg.academy_id_snapshot)
                while cand and cand.status == "MERGED" and cand.merged_into_id:
                    cand = db.session.get(Academy, cand.merged_into_id)
                if cand and cand.status == "ACTIVE":
                    target_acad = cand
            if not target_acad:
                summary["skipped_independent"] += 1
                continue
        else:
            target_acad = _resolve_active_academy(acad_name)
            if not target_acad:
                summary["skipped_unverified"] += 1
                continue

        if not apply:
            existing_mem = (
                AcademyMember.query.filter_by(
                    academy_id=target_acad.id, user_id=player.user_id
                ).first()
                if player.user_id
                else None
            )
            if existing_mem:
                summary["skipped_existing"] += 1
            else:
                summary["linked_active"] += 1
                summary["details"].append(
                    f"[DRY-RUN] Player #{player.id} ({player.name}) -> Academy #{target_acad.id} ({target_acad.name})"
                )
            continue

        user = _ensure_profile_user(player)
        existing_in_target = AcademyMember.query.filter_by(
            academy_id=target_acad.id, user_id=user.id
        ).first()
        if existing_in_target:
            summary["skipped_existing"] += 1
            continue

        active_elsewhere = get_user_active_academy_membership(user.id)
        is_minor = bool(player.dob and (calculate_age_from_dob(player.dob) or 99) < 18)
        needs_consent = is_minor and not has_valid_guardian_consent(player.id, target_acad.id)

        if active_elsewhere or needs_consent:
            status = "PENDING"
            summary["created_pending"] += 1
        else:
            status = "ACTIVE"
            summary["linked_active"] += 1

        db.session.add(
            AcademyMember(
                academy_id=target_acad.id,
                user_id=user.id,
                role=ACADEMY_ROLE_MEMBER,
                membership_status=status,
                source="backfill",
                joined_at=now_utc(),
            )
        )
        dob_str = player.dob.isoformat() if player.dob else ""
        auto_age = calculate_age_from_dob(player.dob) if player.dob else ""
        raw_email = (player.email or (user.email if apply and user else "") or "").strip()
        clean_email = "" if raw_email.endswith("@academy.local") else raw_email
        row_info = {
            "name": player.name,
            "dob": dob_str,
            "age": auto_age,
            "contact_number": player.contact_number or "",
            "email": clean_email,
            "gender": player.gender or "",
            "academy": target_acad.name,
            "status": status,
        }
        summary["exported_rows"].append(row_info)
        summary["details"].append(
            f"Name={player.name} | DOB={dob_str} | Age={auto_age} | "
            f"Contact={player.contact_number or ''} | Email={clean_email} | "
            f"Gender={player.gender or ''} -> '{target_acad.name}' ({status})"
        )

    if apply:
        actor = User.query.filter_by(role="superadmin").first() or User.query.first()
        if actor:
            db.session.add(
                AuditLog(
                    user_id=actor.id,
                    action_type="PLAYERS_EXPORTED_TO_ACADEMIES",
                    target_id=0,
                    target_name="All Academies",
                    reason="Bulk player-to-academy export/backfill",
                    explanation=(
                        f"linked_active={summary['linked_active']}, "
                        f"created_pending={summary['created_pending']}, "
                        f"skipped_unverified={summary['skipped_unverified']}, "
                        f"skipped_existing={summary['skipped_existing']}"
                    ),
                )
            )
        db.session.commit()

    return summary


def main():
    parser = argparse.ArgumentParser(description="Export all players to their respective academies.")
    parser.add_argument("--apply", action="store_true", help="Persist changes to the database.")
    parser.add_argument("--export-csv", type=str, default="", help="Optional CSV output path for exported players.")
    args = parser.parse_args()

    app = create_app()
    with app.app_context():
        result = export_players_to_academies(apply=args.apply)
        mode = "APPLY" if args.apply else "DRY-RUN"
        print(f"[{mode}] Export Players to Academies Summary:")
        for k in (
            "total_players",
            "linked_active",
            "created_pending",
            "skipped_unverified",
            "skipped_existing",
            "skipped_independent",
        ):
            print(f"  {k}: {result[k]}")
        for line in result["details"][:50]:
            print(" ", line)
        if args.export_csv and result["exported_rows"]:
            with open(args.export_csv, "w", newline="", encoding="utf-8") as f:
                writer = csv.writer(f)
                writer.writerow(["Name", "DOB", "Age", "Contact Number", "Email", "Gender", "Academy", "Status"])
                for r in result["exported_rows"]:
                    writer.writerow([
                        escape_csv_cell(r["name"]),
                        escape_csv_cell(r["dob"]),
                        escape_csv_cell(r["age"]),
                        escape_csv_cell(r["contact_number"]),
                        escape_csv_cell(r["email"]),
                        escape_csv_cell(r["gender"]),
                        escape_csv_cell(r["academy"]),
                        escape_csv_cell(r["status"]),
                    ])
            print(f"  Exported CSV written to: {args.export_csv}")


if __name__ == "__main__":
    main()
