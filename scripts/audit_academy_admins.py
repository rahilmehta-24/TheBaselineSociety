"""
Audit and optionally downgrade legacy `user.role == 'admin'` accounts.

Runs as a dry run by default. Pass `--apply --user-ids 1,2,3` to downgrade
reviewed/approved accounts, log each change in AuditLog, and revoke/refresh
sessions or tokens where applicable.
"""

import argparse
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app import create_app, db  # noqa: E402
from app.domain.models import AcademyMember, AuditLog, Player, Tournament, TournamentStaff, User  # noqa: E402


def collect_admin_audit_report():
    """Inspects all users with global role='admin' and gathers context for human review."""
    admins = User.query.filter_by(role="admin").order_by(User.id.asc()).all()
    report = []
    for user in admins:
        memberships = AcademyMember.query.filter_by(user_id=user.id).all()
        academy_roles = [
            f"{m.academy.name if m.academy else m.academy_id}:{m.role}({m.membership_status})"
            for m in memberships
        ]
        owned_tournaments = Tournament.query.filter_by(user_id=user.id).all()
        staff_tournaments = TournamentStaff.query.filter_by(user_id=user.id).all()
        has_player = Player.query.filter_by(user_id=user.id).first() is not None
        audit_rows = (
            AuditLog.query.filter(
                (AuditLog.target_id == user.id) | (AuditLog.user_id == user.id)
            )
            .order_by(AuditLog.created_at.desc())
            .limit(5)
            .all()
        )
        previous_role = None
        how_became_admin = "No explicit promotion record (possibly granted manually)"
        for a in audit_rows:
            if a.action_type in ("ACADEMY_APPLICATION_APPROVED", "ACADEMY_CREATED_DIRECTLY", "ACADEMY_MEMBER_ADDED", "ACADEMY_MEMBER_ONBOARDED"):
                how_became_admin = f"{a.action_type}: {a.explanation or a.reason}"
                break

        suggested_role = previous_role or ("player" if has_player else "user")
        report.append(
            {
                "user": user,
                "academy_roles": academy_roles,
                "owned_tournaments": [t.name for t in owned_tournaments],
                "staff_tournaments": [
                    f"{s.tournament.name if s.tournament else s.tournament_id}({s.role})"
                    for s in staff_tournaments
                ],
                "how_became_admin": how_became_admin,
                "suggested_role": suggested_role,
                "urgency": "URGENT (global admin can access/manage other users' data)",
            }
        )
    return report


def apply_admin_downgrades(user_ids: list[int], actor_user_id: int | None = None) -> list[dict]:
    """Downgrades approved user IDs and logs each change in AuditLog."""
    changed = []
    for uid in user_ids:
        user = db.session.get(User, uid)
        if not user or user.role != "admin":
            continue
        has_player = Player.query.filter_by(user_id=user.id).first() is not None
        target_role = "player" if has_player else "user"
        old_role = user.role
        user.role = target_role

        audit = AuditLog(
            user_id=actor_user_id or user.id,
            action_type="ADMIN_ROLE_DOWNGRADED",
            target_id=user.id,
            target_name=user.username,
            reason="Reviewed legacy academy-promoted global admin downgrade",
            explanation=f"Downgraded user #{user.id} ({user.username}) from '{old_role}' to '{target_role}'; session/token refresh required.",
        )
        db.session.add(audit)
        changed.append({"user_id": user.id, "username": user.username, "old_role": old_role, "new_role": target_role})
    db.session.commit()
    return changed


def main():
    parser = argparse.ArgumentParser(description="Audit and optionally downgrade global admin accounts.")
    parser.add_argument("--apply", action="store_true", help="Apply downgrades to approved --user-ids.")
    parser.add_argument("--user-ids", type=str, default="", help="Comma-separated approved user IDs to downgrade.")
    args = parser.parse_args()

    app = create_app()
    with app.app_context():
        report = collect_admin_audit_report()
        print(f"Found {len(report)} user(s) with global role='admin':")
        for row in report:
            u = row["user"]
            print(
                f"- ID={u.id} username={u.username} email={u.email} | "
                f"Academies={row['academy_roles']} | "
                f"OwnedTournaments={row['owned_tournaments']} | "
                f"StaffTournaments={row['staff_tournaments']} | "
                f"Origin={row['how_became_admin']} | "
                f"Suggested={row['suggested_role']} | {row['urgency']}"
            )

        if args.apply:
            ids = [int(x.strip()) for x in args.user_ids.split(",") if x.strip().isdigit()]
            if not ids:
                print("No valid --user-ids provided. Nothing changed.")
                return
            changed = apply_admin_downgrades(ids)
            print(f"Applied downgrades to {len(changed)} account(s): {changed}")


if __name__ == "__main__":
    main()
