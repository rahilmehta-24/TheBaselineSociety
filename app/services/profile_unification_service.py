"""Profile account & guest history unification service."""

import json
from typing import Any, Dict, List, Optional, Tuple

from app.domain.models import (
    AuditLog,
    Category,
    Match,
    Participant,
    Player,
    PlayerCategoryTier,
    PlayerTournamentRecord,
    Registration,
    TeamMember,
    Tournament,
    User,
    db,
)
from app.services.utils.time_utils import now_utc
from app.services.utils.validation import (
    collapse_spaces,
    normalize_email,
    normalize_username,
)


def _get_user_identity_for_claim(
    user: User,
) -> Tuple[Optional[str], Optional[Any], Optional[Player]]:
    """Return (normalized_name, dob, primary_player) for matching unowned guest Player records."""
    primary_player = Player.query.filter_by(user_id=user.id).order_by(Player.id.asc()).first()
    name = (
        collapse_spaces(primary_player.name)
        if primary_player and primary_player.name
        else collapse_spaces(user.full_name)
    )
    dob = primary_player.dob if primary_player else None
    return name, dob, primary_player


def find_claimable_guest_players(user: User) -> List[Dict[str, Any]]:
    """Find unowned guest Player rows (user_id IS NULL) matching the user's Name + DOB."""
    if not user:
        return []
    name, dob, _ = _get_user_identity_for_claim(user)
    if not name or not dob:
        return []

    candidates = (
        Player.query.filter(
            Player.user_id.is_(None),
            db.func.lower(Player.name) == name.lower(),
            Player.dob == dob,
        )
        .order_by(Player.id.asc())
        .all()
    )

    results: List[Dict[str, Any]] = []
    for cand in candidates:
        parts = Participant.query.filter(
            db.or_(Participant.player_id == cand.id, Participant.player2_id == cand.id)
        ).all()
        regs = Registration.query.filter(
            db.or_(Registration.player_id == cand.id, Registration.player2_id == cand.id)
        ).all()
        enrollments: List[Dict[str, Any]] = []
        seen_tc = set()
        for pt in parts:
            key = (pt.tournament_id, pt.category_id)
            if key in seen_tc:
                continue
            seen_tc.add(key)
            t = db.session.get(Tournament, pt.tournament_id)
            c = db.session.get(Category, pt.category_id) if pt.category_id else None
            enrollments.append(
                {
                    "tournament_name": t.name if t else f"Tournament #{pt.tournament_id}",
                    "category_name": c.name if c else "Main Draw",
                }
            )
        for r in regs:
            key = (r.tournament_id, r.category_id)
            if key in seen_tc:
                continue
            seen_tc.add(key)
            t = db.session.get(Tournament, r.tournament_id)
            c = db.session.get(Category, r.category_id) if r.category_id else None
            enrollments.append(
                {
                    "tournament_name": t.name if t else f"Tournament #{r.tournament_id}",
                    "category_name": c.name if c else "Main Draw",
                }
            )
        results.append(
            {
                "player": cand,
                "enrollments": enrollments,
            }
        )
    return results


def unify_player_into_target(
    source_player_id: int, target_player_id: int, actor_user_id: int
) -> Dict[str, Any]:
    """Transactionally transfer all FKs from source_player to target_player and delete source."""
    if source_player_id == target_player_id:
        raise ValueError("Cannot unify a player record into itself.")

    source = db.session.get(Player, source_player_id)
    target = db.session.get(Player, target_player_id)
    if not source or not target:
        raise ValueError("Source or target player record not found.")

    moved_counts = {
        "participants": 0,
        "registrations": 0,
        "tournament_records": 0,
        "category_tiers": 0,
        "team_members": 0,
        "matches": 0,
    }

    # 1. Participants
    for pt in Participant.query.filter_by(player_id=source.id).all():
        pt.player_id = target.id
        if pt.name and pt.name.strip().lower() == (source.name or "").strip().lower():
            pt.name = target.name
        moved_counts["participants"] += 1

    for pt in Participant.query.filter_by(player2_id=source.id).all():
        pt.player2_id = target.id
        moved_counts["participants"] += 1

    # 2. Registrations
    for reg in Registration.query.filter_by(player_id=source.id).all():
        reg.player_id = target.id
        moved_counts["registrations"] += 1

    for reg in Registration.query.filter_by(player2_id=source.id).all():
        reg.player2_id = target.id
        moved_counts["registrations"] += 1

    # 3. PlayerTournamentRecord (deduplicate per tournament)
    for rec in PlayerTournamentRecord.query.filter_by(player_id=source.id).all():
        existing = PlayerTournamentRecord.query.filter_by(
            player_id=target.id, tournament_id=rec.tournament_id
        ).first()
        if existing:
            db.session.delete(rec)
        else:
            rec.player_id = target.id
            moved_counts["tournament_records"] += 1

    # 4. PlayerCategoryTier (deduplicate per category)
    for tier_rec in PlayerCategoryTier.query.filter_by(player_id=source.id).all():
        existing = PlayerCategoryTier.query.filter_by(
            player_id=target.id, category_id=tier_rec.category_id
        ).first()
        if existing:
            db.session.delete(tier_rec)
        else:
            tier_rec.player_id = target.id
            moved_counts["category_tiers"] += 1

    # 5. TeamMember (deduplicate per team)
    for tm in TeamMember.query.filter_by(player_id=source.id).all():
        existing = TeamMember.query.filter_by(
            participant_id=tm.participant_id, player_id=target.id
        ).first()
        if existing:
            db.session.delete(tm)
        else:
            tm.player_id = target.id
            moved_counts["team_members"] += 1

    # 6. Matches player slots
    match_cols = (
        "p1_player1_id",
        "p1_player2_id",
        "p2_player1_id",
        "p2_player2_id",
        "p1_out_player_id",
        "p2_out_player_id",
    )
    for col in match_cols:
        col_attr = getattr(Match, col)
        for m in Match.query.filter(col_attr == source.id).all():
            setattr(m, col, target.id)
            moved_counts["matches"] += 1

    # 7. Backfill blank fields on target from source
    for attr in (
        "dob",
        "contact_number",
        "email",
        "academy",
        "coach",
        "nationality",
        "skill_level",
        "blood_group",
        "address",
        "emergency_contact_name",
        "emergency_contact_phone",
    ):
        if not getattr(target, attr, None) and getattr(source, attr, None):
            setattr(target, attr, getattr(source, attr))

    # Merge cumulative match stats if target is a fresh/empty shell or accumulating history
    target.matches_played = (target.matches_played or 0) + (source.matches_played or 0)
    target.matches_won = (target.matches_won or 0) + (source.matches_won or 0)
    target.matches_lost = (target.matches_lost or 0) + (source.matches_lost or 0)
    target.total_points = (target.total_points or 0.0) + (source.total_points or 0.0)

    audit = AuditLog(
        user_id=actor_user_id,
        action_type="PROFILE_UNIFY_PLAYER",
        target_id=target.id,
        target_name=target.name,
        reason="Unified duplicate player profile",
        explanation=f"Unified Player #{source.id} ('{source.name}') into Player #{target.id} ('{target.name}').",
        details=json.dumps(
            {
                "source_player_id": source.id,
                "target_player_id": target.id,
                "moved": moved_counts,
            }
        ),
    )
    db.session.add(audit)
    db.session.flush()
    db.session.delete(source)

    return {"source_id": source_player_id, "target_id": target_player_id, "moved": moved_counts}


def claim_guest_player_for_user(user: User, source_player_id: int) -> Tuple[bool, str]:
    """Claim and unify an unowned guest Player matching user's Name + DOB."""
    source = db.session.get(Player, source_player_id)
    if not source or source.user_id is not None:
        return False, "Guest player record is not available to claim."

    name, dob, primary_player = _get_user_identity_for_claim(user)
    if not name or not dob:
        return (
            False,
            "Please complete your Full Name and Date of Birth before claiming guest records.",
        )

    if (collapse_spaces(source.name) or "").lower() != name.lower() or source.dob != dob:
        return False, "Guest record does not match your Name and Date of Birth."

    if primary_player is None:
        source.user_id = user.id
        db.session.add(
            AuditLog(
                user_id=user.id,
                action_type="PROFILE_CLAIM_GUEST",
                target_id=source.id,
                target_name=source.name,
                reason="Claimed unowned guest player profile",
                explanation=f"Linked guest Player #{source.id} to User #{user.id}.",
            )
        )
        db.session.commit()
        return True, f"Claimed tournament history for '{source.name}'."

    unify_player_into_target(source.id, primary_player.id, user.id)
    db.session.commit()
    return True, f"Unified guest history from '{source.name}' into your profile."


def _validate_link_target(
    primary_user: User, identifier: str, password: str, totp_code: str | None = None
):
    """Validate target account credentials, role parity, and 2FA before linking."""
    ident = (identifier or "").strip()
    if not ident or not password:
        return None, "Please provide both the secondary account's username/email and password."

    norm_email = normalize_email(ident)
    norm_uname = normalize_username(ident)
    secondary = User.query.filter(
        db.or_(
            db.func.lower(User.username) == norm_uname,
            db.func.lower(User.email) == norm_email,
        )
    ).first()

    if not secondary:
        return None, "No matching account found."

    if secondary.id == primary_user.id:
        return None, "You cannot link your currently signed-in account to itself."

    if secondary.account_status != "ACTIVE":
        return None, "That account is no longer active."

    if not secondary.check_password(password):
        return None, "Incorrect password for the account you are trying to link."

    if secondary.is_2fa_enabled:
        from app.services.two_factor_service import verify_2fa_challenge

        if not totp_code or not verify_2fa_challenge(secondary, totp_code):
            return None, "Valid 2FA code from the target account is required."

    # Keep different roles separate (and never merge admin/superadmin accounts)
    if secondary.role != primary_user.role or secondary.role in ("admin", "superadmin"):
        return (
            None,
            "Accounts with different roles or administrative privileges must remain separate.",
        )

    return secondary, None


def _execute_account_merge(primary_user: User, secondary: User) -> tuple[bool, str]:
    """Perform the actual profile/registration merge and deactivate the secondary user."""
    primary_player = (
        Player.query.filter_by(user_id=primary_user.id).order_by(Player.id.asc()).first()
    )
    secondary_players = Player.query.filter_by(user_id=secondary.id).order_by(Player.id.asc()).all()

    if primary_player is None and secondary_players:
        primary_player = secondary_players[0]
        primary_player.user_id = primary_user.id
        secondary_players = secondary_players[1:]

    unified_count = 0
    for sp in secondary_players:
        unify_player_into_target(sp.id, primary_player.id, primary_user.id)
        unified_count += 1

    # Transfer Registration.user_id ownership
    for reg in Registration.query.filter_by(user_id=secondary.id).all():
        reg.user_id = primary_user.id

    secondary.account_status = "DEACTIVATED"
    from app.services.user_service import revoke_user_sessions

    revoke_user_sessions(secondary, commit=False)
    db.session.add(
        AuditLog(
            user_id=primary_user.id,
            action_type="PROFILE_LINK_ACCOUNT",
            target_id=secondary.id,
            target_name=secondary.username,
            reason="Linked and unified secondary user account",
            explanation=(
                f"Linked User #{secondary.id} ('{secondary.username}') into User #{primary_user.id} "
                f"and unified {unified_count} player profile(s)."
            ),
        )
    )
    db.session.commit()
    return True, f"Successfully unified account '{secondary.username}' into your profile."


def request_account_link(
    primary_user: User, identifier: str, password: str, totp_code: str | None = None
) -> tuple[bool, str]:
    """Validate credentials + 2FA, create a pending link token, and email secondary.email."""
    import secrets
    from datetime import timedelta
    from app.domain.models import AccountLinkRequest

    secondary, err = _validate_link_target(primary_user, identifier, password, totp_code=totp_code)
    if err:
        return False, err

    token = secrets.token_urlsafe(32)
    req = AccountLinkRequest(
        primary_user_id=primary_user.id,
        secondary_user_id=secondary.id,
        token=token,
        expires_at=now_utc() + timedelta(hours=1),
    )
    db.session.add(req)
    db.session.commit()

    try:
        from flask import current_app
        from app.services.email_service import _get_base_url, send_account_link_confirmation_email

        base_url = _get_base_url() if current_app else ""
        confirm_url = (
            f"{base_url}/profile/confirm-link/{token}"
            if base_url
            else f"/profile/confirm-link/{token}"
        )
        send_account_link_confirmation_email(secondary, primary_user, confirm_url)
    except Exception:
        pass

    return (
        True,
        f"Confirmation email sent to {secondary.email}. Click the link in that email to complete the account merge.",
    )


def confirm_account_link(token: str) -> tuple[bool, str]:
    """Complete a pending account link request after email confirmation."""
    from app.domain.models import AccountLinkRequest

    cleaned = (token or "").strip()
    if not cleaned:
        return False, "Invalid account link confirmation token."

    req = AccountLinkRequest.query.filter_by(token=cleaned).first()
    if not req or req.consumed_at is not None or req.expires_at < now_utc():
        return False, "This account link confirmation link has expired or already been used."

    primary_user = db.session.get(User, req.primary_user_id)
    secondary = db.session.get(User, req.secondary_user_id)
    if (
        not primary_user
        or not secondary
        or primary_user.account_status != "ACTIVE"
        or secondary.account_status != "ACTIVE"
    ):
        return False, "One of the accounts is no longer active."

    req.consumed_at = now_utc()
    return _execute_account_merge(primary_user, secondary)


def link_secondary_user_account(
    primary_user: User, identifier: str, password: str, totp_code: str | None = None
) -> tuple[bool, str]:
    """Verify secondary user credentials (and 2FA if enabled) and unify accounts."""
    secondary, err = _validate_link_target(primary_user, identifier, password, totp_code=totp_code)
    if err:
        return False, err
    return _execute_account_merge(primary_user, secondary)
