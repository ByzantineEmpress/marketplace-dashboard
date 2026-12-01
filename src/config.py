"""Configuration - all app settings loaded from environment variables."""

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict

from dotenv import load_dotenv

# Project root = the folder that contains src/ (this file lives in src/).
# The .env lives there, and loading it here (at import time) means every
# module that imports `config` sees the real values — the previous version
# never called load_dotenv() at all, so .env was silently ignored.
# load_dotenv does NOT override real environment variables (override=False).
PROJECT_ROOT = Path(__file__).resolve().parent.parent
ENV_PATH = PROJECT_ROOT / ".env"
load_dotenv(dotenv_path=ENV_PATH)


@dataclass
class Config:
    """Central configuration, read from environment variables."""

    # -- Server --
    APP_HOST: str = "0.0.0.0"
    APP_PORT: int = 8000
    APP_DEBUG: bool = False
    APP_NAME: str = "Marketplace Dashboard"
    # Base URL the browser uses to reach the app. Google's OAuth client
    # must have f"{APP_BASE_URL}/auth/google/callback" registered as an
    # authorised redirect URI — keep the two in sync.
    APP_BASE_URL: str = "http://localhost:8000"

    # -- Database (SQLite by default) --
    DATABASE_URL: str = "sqlite:///./marketplace.db"

    # -- Security / Auth --
    SECRET_KEY: str = "change-this-in-production-generate-a-real-one"
    # Dedicated keyring for at-rest AES-256-GCM encryption of stored credentials.
    # Format: "kid1:<base64-32-byte-key>,kid0:<older-key>" (first key is active
    # for new writes; older keys remain active for decryption and rotation).
    DATA_ENCRYPTION_KEYS: str = ""
    ADMIN_USERNAME: str = "admin"
    ADMIN_PASSWORD: str = "changeme123"  # Change on first login

    # -- Google sign-in (OAuth 2.0 / OpenID Connect) --
    # Create a Web-application OAuth client at
    # https://console.cloud.google.com/apis/credentials and enter the
    # client id/secret here (or on the Admin page → Google Sign-In).
    # GOOGLE_ALLOWED_EMAILS: comma-separated list of Google emails that may
    # sign in; empty = any Google account (fine for a single-user setup).
    GOOGLE_CLIENT_ID: str = ""
    GOOGLE_CLIENT_SECRET: str = ""
    GOOGLE_ALLOWED_EMAILS: list = field(default_factory=list)
    # Disabled by default (fail-closed). Set GOOGLE_DEV_MODE=true only in local
    # development or automated test suites.
    GOOGLE_DEV_MODE: bool = False
    # Verify eBay's X-EBAY-SIGNATURE ECDSA header on account-deletion POSTs.
    EBAY_VERIFY_SIGNATURE: bool = True
    # Peer IPs/CIDRs trusted to supply CF-Connecting-IP / X-Forwarded-For / X-Real-IP.
    TRUSTED_PROXY_IPS: list = field(default_factory=lambda: ["127.0.0.1", "::1"])

    # -- OAuth keys for marketplace APIs (standard naming) --
    EBAY_CLIENT_ID: str = ""
    EBAY_CLIENT_SECRET: str = ""
    EBAY_APP_ID: str = ""
    # eBay "redirect URL name". Required for the authorize URL: eBay takes the
    # RuName as redirect_uri and looks up the real callback URL from it.
    EBAY_RUNAME: str = ""

    # -- eBay Marketplace Account Deletion notifications --
    # eBay will not enable a keyset that uses User tokens until an HTTPS
    # endpoint for account-deletion notifications is registered and verified.
    # This token is a secret you invent and paste into the eBay portal; it is
    # hashed with the challenge code and the endpoint URL (in that order) to
    # prove we control the endpoint.
    EBAY_VERIFICATION_TOKEN: str = ""
    # Override only if the public endpoint differs from APP_BASE_URL; the hash
    # is computed over this exact string, so it must match the portal entry.
    EBAY_DELETION_ENDPOINT: str = ""
    ETSY_API_KEY: str = ""
    ETSY_API_SECRET: str = ""

    # -- Poshmark integration --
    POSHMARK_USERNAME: str = ""
    POSHMARK_API_KEY: str = ""

    # -- Amazon Seller Central (SP-API) --
    AMAZON_SELLER_ID: str = ""
    AMAZON_CLIENT_ID: str = ""
    AMAZON_CLIENT_SECRET: str = ""
    AMAZON_REFRESH_TOKEN: str = ""
    AMAZON_MARKETPLACE_ID: str = "ATVPDKIKX0DER"  # Default US marketplace

    # Legacy aliases (backwards compatibility for previous AI generation)
    EBUY_CLIENT_ID: str = ""
    EBUY_CLIENT_SECRET: str = ""
    EBUY_APP_ID: str = ""
    ESY_API_KEY: str = ""
    ESY_API_SECRET: str = ""

    # -- Currency & Localization --
    DEFAULT_CURRENCY: str = "CAD"
    DEFAULT_CURRENCY_SYMBOL: str = "$"

    # -- Uploads --
    # Where listing images are stored.
    #   "local" — static/uploads/ on disk. Only durable if that path is a
    #             persistent volume; on an ephemeral filesystem images vanish
    #             on every redeploy.
    #   "s3"    — an S3 (or S3-compatible) bucket.
    UPLOAD_BACKEND: str = "local"
    S3_BUCKET: str = ""
    S3_REGION: str = ""
    # Optional custom endpoint for S3-compatible services (MinIO, R2, Wasabi).
    S3_ENDPOINT_URL: str = ""
    # Credentials. On EC2/Lightsail an instance role is preferable — leave
    # these blank and boto3 will use the role automatically.
    S3_ACCESS_KEY_ID: str = ""
    S3_SECRET_ACCESS_KEY: str = ""
    # Public base URL objects are served from. Defaults to the bucket's own
    # HTTPS URL. Set this to a CDN/custom domain if you front the bucket.
    S3_PUBLIC_BASE_URL: str = ""
    # Adds Content-Disposition: attachment, which can mitigate stored-XSS if
    # the bucket is ever served from the app's own origin.
    S3_FORCE_DOWNLOAD: bool = False

    # -- Outbound Email --
    # Backend: "smtp" (any SMTP server) or "http" (a provider API).
    # Leave both this and the keys below empty to disable outbound email;
    # email signup then refuses to create accounts rather than pretending.
    MAIL_BACKEND: str = ""          # "smtp" | "http" | "" (disabled)
    # For MAIL_BACKEND=http, pick the API shape:
    #   resend | brevo | postmark | generic
    MAIL_PROVIDER: str = ""
    MAIL_API_KEY: str = ""
    # Only needed for MAIL_PROVIDER=generic: the endpoint to POST JSON to.
    MAIL_API_URL: str = ""
    # The address recipients see. Use your own domain, e.g.
    # noreply@mail.yourdomain.com — never a personal mailbox.
    MAIL_FROM: str = ""

    # -- SMTP (used when MAIL_BACKEND=smtp) --
    SMTP_HOST: str = ""
    SMTP_PORT: int = 587
    SMTP_USER: str = ""
    SMTP_PASSWORD: str = ""
    SMTP_FROM: str = ""
    SMTP_USE_TLS: bool = True

    # -- Cache / polling --
    DEFAULT_REFRESH_INTERVAL_S: int = 300  # 5 minutes
    MAX_CACHED_LISTINGS: int = 10000

    # -- Remote access (Docker / Nginx) --
    ALLOWED_ORIGINS: str = "http://localhost"
    REQUIRE_HTTPS: bool = False  # Set True behind Nginx reverse proxy

    # -- Plugin settings --
    PLUGIN_DIR: str = "plugins"
    ENABLED_PLUGINS: list = field(default_factory=lambda: [])  # empty = auto-discover

    # -- Scheduled syncing --
    # Off unless switched on explicitly. A background job that reaches out to live
    # marketplaces must never start by accident in a test run or on a developer's
    # machine, where it would spend API quota and write to the database unattended.
    SCHEDULED_SYNC_ENABLED: bool = False
    # How often every connected marketplace is synced, in minutes.
    SCHEDULED_SYNC_INTERVAL_MINUTES: int = 60
    # Delay before the first pass, so a deploy is not immediately followed by a
    # burst of API calls, and a restart loop cannot become a request loop.
    SCHEDULED_SYNC_STARTUP_DELAY_SECONDS: int = 120

    def load_from_env(self):
        """Override defaults with environment variables (from .env file)."""
        for key, value in os.environ.items():
            if hasattr(self, key):
                # Convert type
                default = getattr(self, key)
                if isinstance(default, bool):
                    value = value.lower() in ("true", "1", "yes")
                elif isinstance(default, int):
                    value = int(value)
                elif isinstance(default, list):
                    val_str = str(value).strip()
                    if val_str.startswith("[") and val_str.endswith("]"):
                        val_str = val_str[1:-1].strip()
                    if val_str:
                        value = [v.strip().strip("'\"") for v in val_str.split(",") if v.strip()]
                    else:
                        value = []
                else:
                    value = str(value)
                setattr(self, key, value)

        # Sync standardized keys and legacy typos in both directions
        if not self.EBAY_CLIENT_ID and self.EBUY_CLIENT_ID:
            self.EBAY_CLIENT_ID = self.EBUY_CLIENT_ID
        elif not self.EBUY_CLIENT_ID and self.EBAY_CLIENT_ID:
            self.EBUY_CLIENT_ID = self.EBAY_CLIENT_ID

        if not self.EBAY_CLIENT_SECRET and self.EBUY_CLIENT_SECRET:
            self.EBAY_CLIENT_SECRET = self.EBUY_CLIENT_SECRET
        elif not self.EBUY_CLIENT_SECRET and self.EBAY_CLIENT_SECRET:
            self.EBUY_CLIENT_SECRET = self.EBAY_CLIENT_SECRET

        if not self.EBAY_APP_ID and self.EBUY_APP_ID:
            self.EBAY_APP_ID = self.EBUY_APP_ID
        elif not self.EBUY_APP_ID and self.EBAY_APP_ID:
            self.EBUY_APP_ID = self.EBAY_APP_ID

        if not self.ETSY_API_KEY and self.ESY_API_KEY:
            self.ETSY_API_KEY = self.ESY_API_KEY
        elif not self.ESY_API_KEY and self.ETSY_API_KEY:
            self.ESY_API_KEY = self.ETSY_API_KEY

        if not self.ETSY_API_SECRET and self.ESY_API_SECRET:
            self.ETSY_API_SECRET = self.ESY_API_SECRET
        elif not self.ESY_API_SECRET and self.ETSY_API_SECRET:
            self.ESY_API_SECRET = self.ETSY_API_SECRET

        # Secret key: generate a stable random one if not set
        if not self.SECRET_KEY or self.SECRET_KEY == "change-this-in-production-generate-a-real-one":
            import secrets
            self.SECRET_KEY = secrets.token_hex(32)


# Singleton config
config = Config()
config.load_from_env()


def persist_env(updates: Dict[str, object]) -> None:
    """Write settings back to .env so they survive a server restart.

    Existing KEY=VALUE lines are updated in place (comments and untouched
    lines are preserved); new keys are appended at the bottom.

    Rejects keys/values containing CR, LF, or NUL bytes so an admin setting
    cannot inject new environment variables into .env.
    """
    sanitized: Dict[str, str] = {}
    for key, value in updates.items():
        k = str(key).strip()
        v = "" if value is None else str(value)
        if not k or any(ch in k for ch in ("\r", "\n", "\x00", "=")):
            raise ValueError(f"Invalid environment key: {k!r}")
        if any(ch in v for ch in ("\r", "\n", "\x00")):
            raise ValueError(f"Setting {k!r} cannot contain newline or control characters")
        sanitized[k] = v

    lines = ENV_PATH.read_text(encoding="utf-8").splitlines() if ENV_PATH.exists() else []
    pending = dict(sanitized)
    out = []
    for line in lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in line:
            key = line.split("=", 1)[0].strip()
            if key in pending:
                out.append(f"{key}={pending.pop(key)}")
                continue
        out.append(line)
    for key, value in pending.items():
        out.append(f"{key}={value}")
    ENV_PATH.write_text("\n".join(out) + "\n", encoding="utf-8")
    try:
        os.chmod(ENV_PATH, 0o600)
    except OSError:
        pass
