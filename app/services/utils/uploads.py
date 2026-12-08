"""
Secure File Upload Utility
The Baseline Society
"""

import logging
import os
import urllib.error
import urllib.request
import uuid
from typing import Optional

from flask import current_app
from werkzeug.datastructures import FileStorage

ALLOWED_IMAGE_EXTENSIONS = {"png", "jpg", "jpeg", "webp"}
ALLOWED_IMAGE_MIME_TYPES = {
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "webp": "image/webp",
}
MAX_FILE_SIZE = 5 * 1024 * 1024  # 5MB

logger = logging.getLogger(__name__)


def is_allowed_image(filename: str) -> bool:
    if "." not in filename:
        return False
    ext = filename.rsplit(".", 1)[1].lower()
    return ext in ALLOWED_IMAGE_EXTENSIONS


def _matches_image_magic_bytes(data: bytes, ext: str) -> bool:
    if ext == "png":
        return data.startswith(b"\x89PNG\r\n\x1a\n")
    if ext in ("jpg", "jpeg"):
        return data.startswith(b"\xff\xd8\xff")
    if ext == "webp":
        return len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP"
    return False


def _upload_to_supabase_storage(data: bytes, object_path: str, content_type: str) -> Optional[str]:
    """Upload bytes to Supabase Storage if configured; return public URL or None."""
    supabase_url = (os.environ.get("SUPABASE_URL") or "").strip().rstrip("/")
    service_key = (os.environ.get("SUPABASE_SERVICE_ROLE_KEY") or "").strip()
    if not supabase_url or not service_key:
        return None

    bucket = (os.environ.get("SUPABASE_STORAGE_BUCKET") or "uploads").strip()
    upload_url = f"{supabase_url}/storage/v1/object/{bucket}/{object_path}"
    req = urllib.request.Request(
        upload_url,
        data=data,
        method="POST",
        headers={
            "Authorization": f"Bearer {service_key}",
            "apikey": service_key,
            "Content-Type": content_type,
            "x-upsert": "true",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            if 200 <= resp.status < 300:
                return f"{supabase_url}/storage/v1/object/public/{bucket}/{object_path}"
    except (urllib.error.URLError, TimeoutError) as exc:
        logger.error(f"Supabase Storage upload failed for {object_path}: {exc}")
        raise ValueError("Cloud storage upload failed. Please try again.") from exc
    return None


def save_uploaded_logo(
    file_storage: Optional[FileStorage], subfolder: str = "tournaments/logos"
) -> Optional[str]:
    """
    Validate and securely store an uploaded logo image (PNG, JPG, JPEG, WEBP; max 5MB).
    Uses Supabase Storage in production when configured, otherwise saves locally.
    """
    if not file_storage or not file_storage.filename or file_storage.filename.strip() == "":
        return None

    filename = file_storage.filename.strip()
    if not is_allowed_image(filename):
        raise ValueError("Invalid file format. Allowed formats: PNG, JPG, JPEG, WEBP.")

    ext = filename.rsplit(".", 1)[1].lower()
    stream = file_storage.stream
    stream.seek(0)
    data = stream.read(MAX_FILE_SIZE + 1)
    stream.seek(0)

    if len(data) == 0:
        raise ValueError("Uploaded file is empty.")
    if len(data) > MAX_FILE_SIZE:
        raise ValueError("File exceeds maximum allowed size of 5MB.")
    if not _matches_image_magic_bytes(data, ext):
        raise ValueError("Uploaded file contents do not match the declared image format.")

    safe_subfolder = subfolder.strip("/")
    unique_name = f"{uuid.uuid4().hex}.{ext}"
    object_path = f"{safe_subfolder}/{unique_name}"

    cloud_url = _upload_to_supabase_storage(data, object_path, ALLOWED_IMAGE_MIME_TYPES[ext])
    if cloud_url:
        return cloud_url

    base_dir = os.path.join(current_app.root_path, "web", "static", "uploads", safe_subfolder)
    os.makedirs(base_dir, exist_ok=True)
    file_path = os.path.join(base_dir, unique_name)
    with open(file_path, "wb") as f:
        f.write(data)

    return f"/static/uploads/{safe_subfolder}/{unique_name}"
