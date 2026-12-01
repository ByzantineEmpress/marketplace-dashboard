"""Password hashing for local (email + password) accounts.

Uses **Argon2id** (OWASP's #1 recommendation, native in ``cryptography`` 44+)
for all newly hashed passwords: memory-hard (64 MiB), 3 iterations, 4 lanes,
resistant to GPU/ASIC cracking, with no 72-byte truncation limit.

Existing ``bcrypt`` (``$2a$`` / ``$2b$``) hashes remain transparently verifiable
and :func:`needs_rehash` lets the login path lazily upgrade them to Argon2id on
next successful sign-in without logging anyone out or forcing password resets.
"""

from __future__ import annotations

import base64
import hashlib
import os
import secrets

import bcrypt
from cryptography.hazmat.primitives.kdf.argon2 import Argon2id

# OWASP Argon2id interactive parameters (64 MiB, t=3, p=4, 32-byte digest).
ARGON2_TIME_COST = 3
ARGON2_MEMORY_KIB = 65536
ARGON2_LANES = 4
ARGON2_HASH_LEN = 32
ARGON2_SALT_LEN = 16

# Legacy bcrypt rounds (kept for reference/compatibility).
BCRYPT_ROUNDS = 12

# Minimum length we accept for a new password.
MIN_PASSWORD_LENGTH = 8

# A hard upper bound so a huge body cannot be used to burn CPU/RAM.
MAX_PASSWORD_LENGTH = 1024


def _b64_no_pad(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii").rstrip("=")


def _b64_decode_no_pad(text: str) -> bytes:
    padded = text + "=" * (-len(text) % 4)
    return base64.b64decode(padded.encode("ascii"))


def _prepare_bcrypt(password: str) -> bytes:
    """Legacy bcrypt pre-hash (fixed 44-byte SHA-256 base64 token)."""
    digest = hashlib.sha256(password.encode("utf-8")).digest()
    return base64.b64encode(digest)


def hash_password(password: str) -> str:
    """Return an Argon2id PHC-format hash for ``password``."""
    salt = os.urandom(ARGON2_SALT_LEN)
    kdf = Argon2id(
        salt=salt,
        length=ARGON2_HASH_LEN,
        iterations=ARGON2_TIME_COST,
        lanes=ARGON2_LANES,
        memory_cost=ARGON2_MEMORY_KIB,
    )
    digest = kdf.derive(password.encode("utf-8"))
    return (
        f"$argon2id$v=19$m={ARGON2_MEMORY_KIB},t={ARGON2_TIME_COST},p={ARGON2_LANES}"
        f"${_b64_no_pad(salt)}${_b64_no_pad(digest)}"
    )


def needs_rehash(password_hash: str) -> bool:
    """Return True if ``password_hash`` should be upgraded to current Argon2id params."""
    if not password_hash or not password_hash.startswith("$argon2id$"):
        return True
    expected_prefix = (
        f"$argon2id$v=19$m={ARGON2_MEMORY_KIB},t={ARGON2_TIME_COST},p={ARGON2_LANES}$"
    )
    return not password_hash.startswith(expected_prefix)


def _verify_argon2id(password: str, password_hash: str) -> bool:
    try:
        parts = password_hash.split("$")
        # ['', 'argon2id', 'v=19', 'm=...,t=...,p=...', salt_b64, hash_b64]
        if len(parts) != 6 or parts[1] != "argon2id":
            return False
        params = {}
        for kv in parts[3].split(","):
            k, v = kv.split("=", 1)
            params[k] = int(v)
        salt = _b64_decode_no_pad(parts[4])
        expected = _b64_decode_no_pad(parts[5])
        kdf = Argon2id(
            salt=salt,
            length=len(expected),
            iterations=params["t"],
            lanes=params["p"],
            memory_cost=params["m"],
        )
        candidate = kdf.derive(password.encode("utf-8"))
        return secrets.compare_digest(candidate, expected)
    except Exception:
        return False


def verify_password(password: str, password_hash: str) -> bool:
    """Check ``password`` against a stored Argon2id or legacy bcrypt hash.

    Returns False for malformed or empty hashes instead of raising, so a
    corrupt row cannot turn a login attempt into a 500.
    """
    if not password or not password_hash:
        return False
    if len(password) > MAX_PASSWORD_LENGTH:
        return False
    if password_hash.startswith("$argon2id$"):
        return _verify_argon2id(password, password_hash)
    try:
        return bcrypt.checkpw(_prepare_bcrypt(password), password_hash.encode("ascii"))
    except (ValueError, TypeError):
        return False


def validate_password_strength(password) -> str:
    """Return an error message for an unacceptable password, else ""."""
    if not isinstance(password, str) or not password:
        return "Choose a password"
    if len(password) < MIN_PASSWORD_LENGTH:
        return f"Password must be at least {MIN_PASSWORD_LENGTH} characters"
    if len(password) > MAX_PASSWORD_LENGTH:
        return "Password is too long"
    return ""
