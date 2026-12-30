"""Two-Factor Authentication (TOTP + Backup Codes) service for privileged accounts."""

import base64
import io
import json
import secrets
from typing import List, Optional, Tuple

import pyotp
import qrcode
import qrcode.image.svg
from werkzeug.security import check_password_hash, generate_password_hash

from app.domain.models import User, db

ISSUER_NAME = "The Baseline Society"
PRIVILEGED_2FA_ROLES = ("superadmin", "organizer", "admin")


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


def verify_totp_code(secret: Optional[str], code: str) -> bool:
    """Verify a 6-digit TOTP code with a 1-step (30s) clock drift window."""
    if not secret or not isinstance(code, str):
        return False
    cleaned = code.strip().replace(" ", "").replace("-", "")
    if not cleaned.isdigit() or len(cleaned) != 6:
        return False
    totp = pyotp.TOTP(secret)
    return bool(totp.verify(cleaned, valid_window=1))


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
    """Verify either a TOTP code or a one-time backup code for the user."""
    if not user or not user.is_2fa_enabled:
        return False
    if verify_totp_code(user.totp_secret, code):
        return True
    return verify_and_consume_backup_code(user, code)
