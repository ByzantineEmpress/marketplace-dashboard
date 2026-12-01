"""Login sessions, with the bearer token never stored.

Only a **keyed HMAC-SHA256** digest (peppered via HKDF-SHA256 from
``SECRET_KEY``) is stored in the database (``hmac-sha256:<64 hex>``). Even if a
backup leaks, an attacker without the server-side pepper cannot verify tokens
offline.

Rows written under older formats (unkeyed ``sha256:`` or raw plaintext) are
transparently matched once by :func:`find` and upgraded in place, and
:func:`hash_existing` converts any remaining plaintext rows at startup.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from datetime import datetime, timedelta
from typing import Optional

from src import secrets_crypto

HASH_PREFIX = "hmac-sha256:"
LEGACY_SHA256_PREFIX = "sha256:"
_PEPPER_INFO = b"marketplace-dashboard:sessions:hmac:v1"

SESSION_DAYS = 7


def _pepper() -> bytes:
    return secrets_crypto.derive_subkey(_PEPPER_INFO, 32)


def hash_token(token: str) -> str:
    """Return the keyed HMAC-SHA256 digest of ``token``."""
    digest = hmac.new(_pepper(), token.encode("utf-8"), hashlib.sha256).hexdigest()
    return HASH_PREFIX + digest


def _legacy_sha256(token: str) -> str:
    return LEGACY_SHA256_PREFIX + hashlib.sha256(token.encode("utf-8")).hexdigest()


def new_token() -> str:
    """A fresh cookie value: 48 bytes, 64 URL-safe characters."""
    return secrets.token_urlsafe(48)


def create(db, user_id: int, days: int = SESSION_DAYS) -> str:
    """Start a session and return the token to put in the cookie."""
    from src.models import AuthSession

    token = new_token()
    db.add(AuthSession(
        token=hash_token(token),
        user_id=user_id,
        expires_at=datetime.utcnow() + timedelta(days=days),
    ))
    db.commit()
    return token


def find(db, token: str):
    """The session for a presented token, or None.

    Matches keyed ``hmac-sha256:`` first, then transparently falls back to
    legacy ``sha256:`` or plaintext rows and upgrades them in place.
    """
    from src.models import AuthSession

    if not token:
        return None

    hashed = hash_token(token)
    row = db.query(AuthSession).filter(AuthSession.token == hashed).first()
    if row:
        return row

    legacy_sha = _legacy_sha256(token)
    legacy = (
        db.query(AuthSession)
        .filter(AuthSession.token.in_([legacy_sha, token]))
        .first()
    )
    if legacy is None:
        return None

    try:
        legacy.token = hashed
        db.commit()
    except Exception:
        db.rollback()
    return legacy


def hash_existing(db) -> int:
    """Rewrite any session token still stored verbatim as a keyed HMAC digest,
    and prune expired sessions."""
    from src.models import AuthSession

    migrated = 0
    try:
        # Prune expired sessions while we're here.
        db.query(AuthSession).filter(AuthSession.expires_at < datetime.utcnow()).delete(
            synchronize_session=False
        )
        rows = db.query(AuthSession).all()
    except Exception:
        return 0

    for row in rows:
        token = row.token or ""
        if (
            not token
            or token.startswith(HASH_PREFIX)
            or token.startswith(LEGACY_SHA256_PREFIX)
        ):
            continue
        row.token = hash_token(token)
        migrated += 1

    try:
        db.commit()
    except Exception:
        db.rollback()
        return 0
    return migrated


def destroy(db, token: str) -> int:
    """Log out: delete the session for a presented token (any format)."""
    from src.models import AuthSession

    if not token:
        return 0
    candidates = [hash_token(token), _legacy_sha256(token), token]
    deleted = (
        db.query(AuthSession)
        .filter(AuthSession.token.in_(candidates))
        .delete(synchronize_session=False)
    )
    db.commit()
    return deleted
