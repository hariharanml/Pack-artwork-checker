"""Safe local file storage helper for uploaded artwork previews."""

from __future__ import annotations

import hashlib
import uuid
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
UPLOADS_DIR = REPO_ROOT / "uploads"

ALLOWED_MIME_TYPES: dict[str, str] = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "application/pdf": ".pdf",
}

MAX_UPLOAD_BYTES = 15 * 1024 * 1024  # 15 MB


class UploadValidationError(ValueError):
    """Raised when an uploaded file fails MIME, size, or emptiness checks."""


def save_uploaded_artwork(content: bytes, content_type: str | None, filename: str | None) -> tuple[str, str, str]:
    """Validate and save uploaded bytes under uploads/.

    Returns (relative_storage_path, file_sha256, normalized_mime_type).
    """
    if not content:
        raise UploadValidationError("Uploaded file is empty.")
    if len(content) > MAX_UPLOAD_BYTES:
        raise UploadValidationError(f"File exceeds maximum allowed size ({MAX_UPLOAD_BYTES // (1024 * 1024)} MB).")

    mime = (content_type or "").split(";", 1)[0].strip().lower()
    if mime not in ALLOWED_MIME_TYPES:
        # Infer from extension only if MIME header is generic octet-stream.
        ext = Path(filename or "").suffix.lower()
        inferred = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".pdf": "application/pdf"}.get(ext)
        if mime == "application/octet-stream" and inferred:
            mime = inferred
        else:
            raise UploadValidationError(
                f"Unsupported file type '{mime or 'unknown'}'. Upload a PNG, JPEG, or PDF file."
            )

    ext = ALLOWED_MIME_TYPES[mime]
    UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
    stored_name = f"{uuid.uuid4().hex}{ext}"
    dest = UPLOADS_DIR / stored_name
    dest.write_bytes(content)

    sha256_hex = hashlib.sha256(content).hexdigest()
    rel_path = f"uploads/{stored_name}"
    return rel_path, sha256_hex, mime


def resolve_safe_storage_path(storage_path: str) -> Path | None:
    """Resolve a storage_path strictly inside REPO_ROOT (prevents path traversal)."""
    if not storage_path:
        return None
    candidate = (REPO_ROOT / storage_path).resolve()
    root = REPO_ROOT.resolve()
    if root not in candidate.parents and candidate != root:
        return None
    if not candidate.is_file():
        return None
    return candidate
