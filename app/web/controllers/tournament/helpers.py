"""Tournament access and academy context helpers."""

from flask import (
    abort,
)

from app.domain.constants import PERM_ACADEMY_MEMBERS_MANAGE
from app.domain.models import (
    Academy,
    AcademyMember,
    db,
)
from app.services.rbac_service import has_permission


def _user_can_access_internal_academy_tournament(user, tournament) -> bool:
    """Enforces internal academy visibility: host, superadmin, or active member of tournament.academy_id."""
    if not getattr(tournament, "is_internal", False) or not tournament.academy_id:
        return True
    if not user:
        return False
    from app.core.security import is_tournament_manager

    if is_tournament_manager(tournament, user):
        return True
    return bool(
        AcademyMember.query.filter_by(
            academy_id=tournament.academy_id,
            user_id=user.id,
            membership_status="ACTIVE",
        ).first()
    )


def _resolve_academy_context(academy_id_raw, current_u):
    """Resolves optional academy_id and verifies the acting user can host events inside it."""
    if not academy_id_raw:
        return None
    try:
        acad_id_int = int(academy_id_raw)
    except (ValueError, TypeError):
        return None
    acad = db.session.get(Academy, acad_id_int)
    if not acad:
        return None
    if not (
        current_u.role == "superadmin"
        or (
            acad.status == "ACTIVE"
            and (
                acad.owner_id == current_u.id
                or has_permission(current_u, PERM_ACADEMY_MEMBERS_MANAGE, scope={"academy": acad})
            )
        )
    ):
        abort(403)
    return acad


def _get_hostable_academies(current_u):
    """Returns ACTIVE academies the user is authorized to host or link tournaments under."""
    if not current_u:
        return []
    if current_u.role == "superadmin":
        return Academy.query.filter_by(status="ACTIVE").order_by(Academy.name.asc()).all()
    managed_ids = {
        m.academy_id
        for m in AcademyMember.query.filter_by(
            user_id=current_u.id, membership_status="ACTIVE"
        ).all()
        if m.role in ("owner", "manager")
    }
    return (
        Academy.query.filter(
            Academy.status == "ACTIVE",
            db.or_(Academy.owner_id == current_u.id, Academy.id.in_(managed_ids))
            if managed_ids
            else (Academy.owner_id == current_u.id),
        )
        .order_by(Academy.name.asc())
        .all()
    )
