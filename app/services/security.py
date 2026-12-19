"""Password hashing (Argon2id), signed session cookies, CSRF tokens, and safe redirects."""

from __future__ import annotations

import hashlib
import secrets
from urllib.parse import urlsplit

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerifyMismatchError
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

from app.config import Settings

SESSION_SALT = "sk-user-session-v1"
_password_hasher = PasswordHasher()
# Precomputed dummy hash to equalize timing when login email does not exist.
_DUMMY_PASSWORD_HASH = _password_hasher.hash("dummy-password-for-timing-mitigation")


def hash_password(password: str) -> str:
    """Hash a plaintext password using Argon2id."""
    return _password_hasher.hash(password)


def verify_password(password_hash: str, password: str) -> bool:
    """Verify a password against an Argon2 hash."""
    if not password_hash or not password:
        return False
    try:
        return _password_hasher.verify(password_hash, password)
    except (VerifyMismatchError, InvalidHashError):
        return False


def dummy_verify_password(password: str) -> None:
    """Run an Argon2 verification against a dummy hash to resist timing side-channels."""
    verify_password(_DUMMY_PASSWORD_HASH, password or "invalid")


def _session_serializer(settings: Settings) -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(settings.secret_key, salt=SESSION_SALT)


def create_session_token(user_id: int, settings: Settings) -> str:
    """Create a signed session cookie value for the given user ID."""
    serializer = _session_serializer(settings)
    return serializer.dumps({"uid": user_id})


def read_session_token(
    token: str | None,
    settings: Settings,
    max_age: int | None = None,
) -> int | None:
    """Validate and decode a signed session cookie value, returning user_id or None."""
    if not token:
        return None
    serializer = _session_serializer(settings)
    ttl = settings.session_max_age_seconds if max_age is None else max_age
    try:
        payload = serializer.loads(token, max_age=ttl)
    except (BadSignature, SignatureExpired):
        return None
    if not isinstance(payload, dict):
        return None
    uid = payload.get("uid")
    return uid if isinstance(uid, int) and uid > 0 else None


def generate_csrf_token() -> str:
    """Generate a cryptographically strong CSRF token."""
    return secrets.token_urlsafe(32)


def verify_csrf_token(cookie_token: str | None, form_token: str | None) -> bool:
    """Constant-time check comparing CSRF cookie token and submitted form token."""
    if not cookie_token or not form_token:
        return False
    return secrets.compare_digest(cookie_token, form_token)


def hash_reset_token(raw_token: str) -> str:
    """Return the SHA-256 hex digest of a password reset token."""
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def safe_next_url(next_url: str | None, fallback: str = "/conta") -> str:
    """Allow only internal relative paths starting with a single '/'."""
    if not next_url:
        return fallback
    candidate = next_url.strip()
    if not candidate.startswith("/") or candidate.startswith("//") or "\\" in candidate:
        return fallback
    parsed = urlsplit(candidate)
    if parsed.scheme or parsed.netloc:
        return fallback
    return candidate
