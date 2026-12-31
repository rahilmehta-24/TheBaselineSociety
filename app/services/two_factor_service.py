"""Two-Factor Authentication (TOTP + Backup Codes) service for privileged accounts."""

import base64
import hashlib
import io
import json
import os
import secrets
import time
from typing import List, Optional, Tuple

import pyotp
import qrcode
import qrcode.image.svg
from cryptography.fernet import Fernet, InvalidToken
from flask import current_app
from werkzeug.security import check_password_hash, generate_password_hash

from app.domain.models import User, db

ISSUER_NAME = "The Baseline Society"
PRIVILEGED_2FA_ROLES = ("superadmin", "organizer", "admin")
_ENC_PREFIX = "enc:"


def _get_fernet() -> Fernet:
    raw_key = (
        os.environ.get("TOTP_ENCRYPTION_KEY")
        or (current_app.config.get("SECRET_KEY") if current_app else None)
        or os.environ.get("SECRET_KEY")
        or "dev-totp-fallback-key"
    )
    digest = hashlib.sha256(str(raw_key).encode("utf-8")).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def encrypt_totp_secret(secret: str) -> str:
    """Encrypt a Base32 TOTP secret for at-rest storage."""
    if not secret:
        return secret
    if secret.startswith(_ENC_PREFIX):
        return secret
    token = _get_fernet().encrypt(secret.encode("utf-8")).decode("ascii")
    return f"{_ENC_PREFIX}{token}"


def decrypt_totp_secret(stored: Optional[str]) -> Optional[str]:
    """Decrypt an at-rest TOTP secret (backward-compatible with plaintext Base32)."""
    if not stored:
        return None
    if not stored.startswith(_ENC_PREFIX):
        return stored
    try:
        raw = stored[len(_ENC_PREFIX) :].encode("ascii")
        return _get_fernet().decrypt(raw).decode("utf-8")
    except (InvalidToken, ValueError):
        return None


def generate_totp_secret() -> str:
    """Generate a new Base32 TOTP secret."""
    return pyotp.random_base32()


def get_totp_uri(user: User, secret: str) -> str:
    """Return an otpauth:// provisioning URI for authenticator apps."""
    label = user.email or user.username
    return pyotp.totp.TOTP(secret).provisioning_uri(name=label, issuer_name=ISSUER_NAME)


def get_totp_qr_data_uri(otpauth_uri: str) -> str:
    """Generate a CSP-safe data:image/svg+xml;base64 QR code for an otpauth:// URI."""
    img = qrcode.make(otpauth_uri, image_factory=qrcode.image.svg.SvgPathImage)
    buf = io.BytesIO()
    img.save(buf)
    encoded = base64.b64encode(buf.getvalue()).decode("ascii")
    return f"data:image/svg+xml;base64,{encoded}"


def verify_totp_code_with_timestep(
    secret: Optional[str], code: str, min_timestep: Optional[int] = None
) -> Tuple[bool, Optional[int]]:
    """Verify a 6-digit TOTP code with 1-step drift window and optional replay check."""
    plain_secret = decrypt_totp_secret(secret)
    if not plain_secret or not isinstance(code, str):
        return False, None
    cleaned = code.strip().replace(" ", "").replace("-", "")
    if not cleaned.isdigit() or len(cleaned) != 6:
        return False, None
    totp = pyotp.TOTP(plain_secret)
    now_ts = int(time.time())
    for offset in (-1, 0, 1):
        step = (now_ts // totp.interval) + offset
        if min_timestep is not None and step <= min_timestep:
            continue
        if totp.verify(cleaned, for_time=now_ts + (offset * totp.interval), valid_window=0):
            return True, step
    return False, None


def verify_totp_code(secret: Optional[str], code: str) -> bool:
    """Verify a 6-digit TOTP code with a 1-step (30s) clock drift window."""
    ok, _ = verify_totp_code_with_timestep(secret, code)
    return ok


def generate_backup_codes(count: int = 8) -> Tuple[List[str], str]:
    """Generate human-readable one-time backup codes and their hashed JSON storage."""
    plain_codes = [
        f"{secrets.token_hex(2).upper()}-{secrets.token_hex(2).upper()}" for _ in range(count)
    ]
    hashed_codes = [generate_password_hash(code) for code in plain_codes]
    return plain_codes, json.dumps(hashed_codes)


def verify_and_consume_backup_code(user: User, code: str) -> bool:
    """Verify a one-time backup code and remove it if valid."""
    if not user.two_factor_backup_codes or not isinstance(code, str):
        return False
    cleaned = code.strip().upper()
    try:
        hashed_list = json.loads(user.two_factor_backup_codes)
    except (ValueError, TypeError):
        return False
    if not isinstance(hashed_list, list):
        return False

    for idx, hashed in enumerate(hashed_list):
        if isinstance(hashed, str) and check_password_hash(hashed, cleaned):
            hashed_list.pop(idx)
            user.two_factor_backup_codes = json.dumps(hashed_list)
            db.session.commit()
            return True
    return False


def verify_2fa_challenge(user: User, code: str) -> bool:
    """Verify either a non-replayed TOTP code or a one-time backup code for the user."""
    if not user or not user.is_2fa_enabled:
        return False
    ok, matched_step = verify_totp_code_with_timestep(
        user.totp_secret, code, min_timestep=user.last_totp_timestep
    )
    if ok and matched_step is not None:
        user.last_totp_timestep = matched_step
        db.session.commit()
        return True
    return verify_and_consume_backup_code(user, code)
