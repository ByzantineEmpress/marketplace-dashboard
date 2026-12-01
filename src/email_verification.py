"""Single-use email verification tokens.

The raw token goes in the emailed link; only its keyed **HMAC-SHA256** digest
(peppered via HKDF-SHA256 from ``SECRET_KEY``) is stored, so a database dump
cannot be replayed or verified offline.
"""

import hashlib
import hmac
import secrets

from src import secrets_crypto

# Byte length of the generated token (256 bits of entropy).
TOKEN_BYTES = 32

# How long a confirmation link stays valid.
VERIFICATION_TTL_MINUTES = 60

# How many times we will (re)send a confirmation mail for one signup.
MAX_VERIFICATION_SENDS = 5

_VERIFY_PEPPER_INFO = b"marketplace-dashboard:email-verify:hmac:v1"


def new_token() -> str:
    """Return a fresh URL-safe token."""
    return secrets.token_urlsafe(TOKEN_BYTES)


def token_fingerprint(token: str) -> str:
    """Return the hex HMAC-SHA256 of a token, for storage and lookup."""
    if not token:
        return ""
    pepper = secrets_crypto.derive_subkey(_VERIFY_PEPPER_INFO, 32)
    return hmac.new(pepper, token.encode("utf-8"), hashlib.sha256).hexdigest()


def tokens_match(candidate: str, stored_fingerprint: str) -> bool:
    """Constant-time comparison of a presented token against a stored digest."""
    return secrets.compare_digest(token_fingerprint(candidate), stored_fingerprint or "")
