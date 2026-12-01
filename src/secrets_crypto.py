"""Best-in-class encryption for secrets held at rest.

Format & Cipher Evolution
-------------------------
* **v3 (current)**: ``enc:v3:<kid>:<b64url(nonce_12 || ciphertext || tag_16)>``
  Uses **AES-256-GCM** (AEAD) with a 256-bit key, a fresh 96-bit CSPRNG nonce
  per encryption, a 128-bit authentication tag, and optional **Associated
  Authenticated Data (AAD)** binding ciphertexts to their table/column/context.
  Keys come from the dedicated ``DATA_ENCRYPTION_KEYS`` keyring env var
  (``kid1:<b64-or-hex-32-bytes>,kid0:<older-key>``) for zero-downtime key
  rotation, falling back to an **HKDF-SHA256** subkey derived from
  ``SECRET_KEY`` under ``kid="default"`` when ``DATA_ENCRYPTION_KEYS`` is unset.
* **v2 (legacy, read-only)**: ``enc:v2:<fernet>`` — PBKDF2-HMAC-SHA256 (600k)
  derived key + Fernet (AES-128-CBC + HMAC-SHA256).
* **v1 (legacy, read-only)**: ``enc:v1:<fernet>`` — bare SHA-256 + Fernet.

``migrate_legacy_values(db)`` upgrades ``v1``, ``v2``, and rotated-key ``v3``
rows to the active ``v3`` AES-256-GCM key, and scrubs any plaintext OAuth
tokens left behind in ``marketplace_accounts.token_data``.
"""

from __future__ import annotations

import base64
import hashlib
import logging
import os
import re
from typing import Dict, List, Optional, Tuple

from cryptography.exceptions import InvalidTag
from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

log = logging.getLogger(__name__)

PREFIX_V1 = "enc:v1:"
PREFIX_V2 = "enc:v2:"
PREFIX_V3 = "enc:v3:"
PREFIX = PREFIX_V3

_LABEL_V1 = b"marketplace-dashboard:secrets:v1"
_LABEL_V2 = b"marketplace-dashboard:secrets:v2"
_HKDF_SALT = b"marketplace-dashboard:hkdf:v1"
_HKDF_INFO_V3 = b"marketplace-dashboard:secrets:v3:aes256gcm"

PBKDF2_ITERATIONS = 600_000
_AESGCM_NONCE_BYTES = 12
_KID_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")

_fernets: dict = {}
_hkdf_cache: dict = {}


def _secret_key() -> str:
    """The application secret, read lazily so tests can patch config."""
    from src.config import config

    return getattr(config, "SECRET_KEY", "") or ""


def _data_encryption_keys_raw() -> str:
    from src.config import config

    return (getattr(config, "DATA_ENCRYPTION_KEYS", "") or "").strip()


def derive_subkey(info: bytes, length: int = 32, *, secret: Optional[str] = None) -> bytes:
    """Derive a domain-separated key from ``SECRET_KEY`` via HKDF-SHA256.

    Used for session HMAC peppering, email verification token HMACs, CSRF
    tokens, and the fallback AES-256-GCM key when ``DATA_ENCRYPTION_KEYS`` is
    not explicitly configured.
    """
    sec = _secret_key() if secret is None else secret
    if not sec:
        raise ValueError("SECRET_KEY is not configured")
    cache_key = (sec, info, length)
    if cache_key not in _hkdf_cache:
        hkdf = HKDF(
            algorithm=hashes.SHA256(),
            length=length,
            salt=_HKDF_SALT,
            info=info,
        )
        _hkdf_cache[cache_key] = hkdf.derive(sec.encode("utf-8"))
    return _hkdf_cache[cache_key]


def generate_data_key() -> str:
    """Generate a fresh 256-bit random key encoded as urlsafe base64."""
    return base64.urlsafe_b64encode(os.urandom(32)).decode("ascii")


def _decode_key_material(raw: str) -> bytes:
    """Decode a 32-byte key from hex (64 chars) or base64/urlsafe-base64."""
    s = raw.strip()
    if len(s) == 64:
        try:
            return bytes.fromhex(s)
        except ValueError:
            pass
    # Pad base64 if needed
    padded = s + "=" * (-len(s) % 4)
    try:
        key = base64.urlsafe_b64decode(padded.encode("ascii"))
    except Exception as exc:
        raise ValueError("Invalid base64 key material in DATA_ENCRYPTION_KEYS") from exc
    if len(key) != 32:
        raise ValueError(f"DATA_ENCRYPTION_KEYS entries must decode to 32 bytes (got {len(key)})")
    return key


def _parse_keyring() -> Tuple[Optional[str], Dict[str, bytes]]:
    """Return ``(active_kid, {kid: 32_byte_key})``.

    If ``DATA_ENCRYPTION_KEYS`` is set (e.g. ``k2:<b64>,k1:<b64>``), its first
    entry is the active write key and all entries are available for decryption.
    The HKDF-derived ``default`` key (from ``SECRET_KEY``) is always included as
    a read fallback so values encrypted before ``DATA_ENCRYPTION_KEYS`` was
    introduced remain readable and can be migrated seamlessly.
    """
    keys: Dict[str, bytes] = {}
    active_kid: Optional[str] = None

    raw = _data_encryption_keys_raw()
    if raw:
        for entry in raw.split(","):
            entry = entry.strip()
            if not entry:
                continue
            if ":" in entry:
                kid, mat = entry.split(":", 1)
                kid = kid.strip()
            else:
                kid, mat = "k1", entry
            if not _KID_RE.match(kid):
                raise ValueError(f"Invalid key id {kid!r} in DATA_ENCRYPTION_KEYS")
            keys[kid] = _decode_key_material(mat)
            if active_kid is None:
                active_kid = kid

    sec = _secret_key()
    if sec:
        default_key = derive_subkey(_HKDF_INFO_V3, 32, secret=sec)
        keys.setdefault("default", default_key)
        if active_kid is None:
            active_kid = "default"

    return active_kid, keys


def active_key_id() -> Optional[str]:
    """Return the key id currently used for new encryptions, or None."""
    kid, _ = _parse_keyring()
    return kid


def _legacy_key(secret: str) -> bytes:
    """v1: a bare SHA-256. Kept only so existing v1 values stay readable."""
    return hashlib.sha256(_LABEL_V1 + secret.encode("utf-8")).digest()


def _current_key(secret: str) -> bytes:
    """v2: PBKDF2-HMAC-SHA256 over the application secret (kept for v2 reads)."""
    return hashlib.pbkdf2_hmac(
        "sha256", secret.encode("utf-8"), _LABEL_V2,
        PBKDF2_ITERATIONS, dklen=32,
    )


def _fernet_for(version: str) -> Optional[Fernet]:
    """Cached Fernet for legacy v1/v2 decryption, or None without a key."""
    secret = _secret_key()
    if not secret:
        return None

    cache_key = (version, secret)
    if cache_key not in _fernets:
        raw = _legacy_key(secret) if version == "v1" else _current_key(secret)
        _fernets[cache_key] = Fernet(base64.urlsafe_b64encode(raw))
    return _fernets[cache_key]


def is_encrypted(value: Optional[str]) -> bool:
    return isinstance(value, str) and (
        value.startswith(PREFIX_V3)
        or value.startswith(PREFIX_V2)
        or value.startswith(PREFIX_V1)
    )


def stored_version(value: Optional[str]) -> Optional[str]:
    """``"v3"``, ``"v2"``, ``"v1"``, or None when the value is not ours."""
    if not isinstance(value, str):
        return None
    if value.startswith(PREFIX_V3):
        return "v3"
    if value.startswith(PREFIX_V2):
        return "v2"
    if value.startswith(PREFIX_V1):
        return "v1"
    return None


def stored_key_id(value: Optional[str]) -> Optional[str]:
    """For a ``v3`` ciphertext, return its ``kid``; otherwise None."""
    if not isinstance(value, str) or not value.startswith(PREFIX_V3):
        return None
    rest = value[len(PREFIX_V3):]
    if ":" not in rest:
        return None
    return rest.split(":", 1)[0]


def encrypt(plaintext: Optional[str], *, aad: Optional[bytes] = None) -> Optional[str]:
    """Encrypt a secret for storage under the active AES-256-GCM key (``v3``).

    When ``REQUIRE_HTTPS`` is enabled and no encryption key is configured,
    fails closed by raising ``RuntimeError`` instead of storing plaintext.
    """
    if plaintext is None or plaintext == "":
        return plaintext
    if is_encrypted(plaintext):
        return plaintext  # already ours; do not double-wrap

    active_kid, keys = _parse_keyring()
    if not active_kid or active_kid not in keys:
        from src.config import config
        if getattr(config, "REQUIRE_HTTPS", False):
            raise RuntimeError(
                "No encryption key configured (set DATA_ENCRYPTION_KEYS or SECRET_KEY); "
                "refusing to store credentials in plaintext."
            )
        log.warning(
            "No encryption key is set; marketplace credentials are being stored "
            "unencrypted. Set DATA_ENCRYPTION_KEYS or SECRET_KEY to enable encryption."
        )
        return plaintext

    nonce = os.urandom(_AESGCM_NONCE_BYTES)
    ct = AESGCM(keys[active_kid]).encrypt(nonce, plaintext.encode("utf-8"), aad)
    blob = base64.urlsafe_b64encode(nonce + ct).decode("ascii")
    return f"{PREFIX_V3}{active_kid}:{blob}"


def _decrypt_v3(stored: str, *, aad: Optional[bytes] = None) -> Optional[str]:
    rest = stored[len(PREFIX_V3):]
    if ":" not in rest:
        return None
    kid, blob = rest.split(":", 1)
    if not _KID_RE.match(kid):
        return None
    _, keys = _parse_keyring()
    key = keys.get(kid)
    if key is None:
        return None
    try:
        padded = blob + "=" * (-len(blob) % 4)
        raw = base64.urlsafe_b64decode(padded.encode("ascii"))
        if len(raw) < _AESGCM_NONCE_BYTES + 16:
            return None
        nonce, ct = raw[:_AESGCM_NONCE_BYTES], raw[_AESGCM_NONCE_BYTES:]
        return AESGCM(key).decrypt(nonce, ct, aad).decode("utf-8")
    except (InvalidTag, ValueError, TypeError):
        return None


def _decrypt_with(version: str, stored: str, *, aad: Optional[bytes] = None) -> Optional[str]:
    """Decrypt with one specific version. None means it did not work."""
    if version == "v3":
        return _decrypt_v3(stored, aad=aad)
    fernet = _fernet_for(version)
    if fernet is None:
        return None
    body = stored[len(PREFIX_V1):] if version == "v1" else stored[len(PREFIX_V2):]
    try:
        return fernet.decrypt(body.encode("ascii")).decode("utf-8")
    except (InvalidToken, ValueError, TypeError):
        return None


def decrypt(stored: Optional[str], *, aad: Optional[bytes] = None) -> Optional[str]:
    """Decrypt a stored secret. Never raises.

    A value without our prefix (pre-encryption plaintext) is returned as-is.
    A value that cannot be decrypted is logged and returned as-is so callers
    can detect unreadable credentials via :func:`is_encrypted`.
    """
    if stored is None or stored == "":
        return stored

    version = stored_version(stored)
    if version is None:
        return stored

    plain = _decrypt_with(version, stored, aad=aad)
    if plain is not None:
        return plain

    # If AAD was provided on a legacy v3 value written without AAD, try fallback
    # once only when explicitly none? No: AAD mismatch MUST fail authentication!
    log.error(
        "Could not decrypt a stored marketplace credential with the %s key. This "
        "normally means DATA_ENCRYPTION_KEYS or SECRET_KEY changed after the value "
        "was written, in which case the account must be re-linked.", version,
    )
    return stored


def mask(value: Optional[str], keep: int = 4) -> str:
    """A display-safe form of a secret: ``\u2022\u2022\u2022\u2022abcd``."""
    if not value:
        return ""
    bullet = "\u2022"
    plain = decrypt(value) or ""
    if is_encrypted(plain):
        return bullet * 8
    if len(plain) <= keep:
        return bullet * len(plain)
    return bullet * 8 + plain[-keep:]


# -- Migration & Rotation -------------------------------------------------

def _encrypted_columns():
    from sqlalchemy import text

    from src.models import MarketplaceAccount, UserMarketplaceCredential

    return (
        (MarketplaceAccount, "access_token",
         text("SELECT id, access_token FROM marketplace_accounts")),
        (MarketplaceAccount, "refresh_token",
         text("SELECT id, refresh_token FROM marketplace_accounts")),
        (UserMarketplaceCredential, "value",
         text("SELECT id, value FROM user_marketplace_credentials")),
    )


def migrate_legacy_values(db) -> int:
    """Re-write ``v1``, ``v2``, or rotated-key ``v3`` values under the active
    ``v3`` AES-256-GCM key. Returns how many values were upgraded.

    Also scrubs any plaintext OAuth secrets from ``marketplace_accounts.token_data``.
    """
    from sqlalchemy import update

    target_kid = active_key_id()
    migrated = 0
    for model, column, statement in _encrypted_columns():
        try:
            rows = db.execute(statement).fetchall()
        except Exception:
            db.rollback()
            continue

        for row_id, stored in rows:
            if not isinstance(stored, str) or not stored:
                continue
            ver = stored_version(stored)
            needs_upgrade = (
                ver in ("v1", "v2")
                or (ver == "v3" and target_kid and stored_key_id(stored) != target_kid)
            )
            if not needs_upgrade:
                continue
            plain = decrypt(stored)
            if plain is None or plain == stored:
                log.warning(
                    "Leaving an unreadable %s value in place rather than "
                    "overwriting the only copy of it.", ver,
                )
                continue
            db.execute(
                update(model).where(model.id == row_id).values({column: plain})
            )
            migrated += 1

        try:
            db.commit()
        except Exception:
            db.rollback()

    # Scrub any legacy plaintext OAuth tokens from marketplace_accounts.token_data
    try:
        from src.models import MarketplaceAccount
        _SENSITIVE = {"access_token", "refresh_token", "id_token", "client_secret", "token_secret"}
        scrubbed = 0
        for acct in db.query(MarketplaceAccount).filter(MarketplaceAccount.token_data.isnot(None)).all():
            td = acct.token_data
            if isinstance(td, dict) and any(str(k).lower() in _SENSITIVE for k in td):
                acct.token_data = {
                    k: v for k, v in td.items() if str(k).lower() not in _SENSITIVE
                }
                scrubbed += 1
        if scrubbed:
            db.commit()
            log.info("Scrubbed plaintext OAuth tokens from %d marketplace_accounts.token_data row(s).", scrubbed)
    except Exception:
        db.rollback()

    return migrated
