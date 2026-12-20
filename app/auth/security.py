"""Password hashing (Argon2) and opaque token / CSRF helpers."""

from __future__ import annotations

import hashlib
import hmac
import secrets

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

_hasher = PasswordHasher()


def hash_password(password: str) -> str:
    """Hash a plaintext password using Argon2id."""
    return _hasher.hash(password)


def verify_password(password_hash: str, plaintext: str) -> bool:
    """Verify plaintext password against an Argon2 hash."""
    try:
        return _hasher.verify(password_hash, plaintext)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


def generate_opaque_token() -> str:
    """Generate a cryptographically secure URL-safe opaque session token."""
    return secrets.token_urlsafe(32)


def hash_token(token: str) -> str:
    """Return SHA-256 hex digest of an opaque session token."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def generate_csrf_token() -> str:
    """Generate a per-session CSRF token."""
    return secrets.token_urlsafe(32)


def constant_time_equals(expected: str, provided: str) -> bool:
    """Compare two secrets in constant time."""
    if not expected or not provided:
        return False
    return hmac.compare_digest(expected.encode("utf-8"), provided.encode("utf-8"))
