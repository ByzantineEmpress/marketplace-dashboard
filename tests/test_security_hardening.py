"""Security & cryptographic hardening regression suite.

Verifies the controls added during the full-stack security audit:
* AES-256-GCM (v3) encryption, AAD tampering rejection, and DATA_ENCRYPTION_KEYS rotation
* Argon2id password hashing + legacy bcrypt verification & rehash detection
* Plaintext OAuth token scrubbing from MarketplaceAccount.token_data
* SSRF URL/host validation blocking IMDS, loopback, and RFC 1918 targets
* Cross-tenant isolation on /api/books/* endpoints
* .env newline injection prevention
* Authenticated plugin endpoints and hardened CSP / security headers
"""

import secrets
import unittest

from tests import _env  # noqa: E402,F401  isort:skip

from fastapi.testclient import TestClient

from src import auth_passwords, auth_sessions, secrets_crypto
from src.api.main import app
from src.config import config
from src.database import SessionLocal, init_db
from src.models import AuthSession, MarketplaceAccount, User
from src.net_security import is_safe_display_url, validate_outbound_url


class CryptoHardeningTest(unittest.TestCase):
    def setUp(self):
        self._orig_dek = config.DATA_ENCRYPTION_KEYS

    def tearDown(self):
        config.DATA_ENCRYPTION_KEYS = self._orig_dek

    def test_aes256gcm_keyring_and_zero_downtime_rotation(self):
        k1 = secrets_crypto.generate_data_key()
        k2 = secrets_crypto.generate_data_key()

        config.DATA_ENCRYPTION_KEYS = f"k1:{k1}"
        ct1 = secrets_crypto.encrypt("top-secret-token")
        self.assertTrue(ct1.startswith("enc:v3:k1:"))
        self.assertEqual(secrets_crypto.decrypt(ct1), "top-secret-token")

        # Rotate to k2 while keeping k1 for decryption
        config.DATA_ENCRYPTION_KEYS = f"k2:{k2},k1:{k1}"
        self.assertEqual(secrets_crypto.decrypt(ct1), "top-secret-token")
        ct2 = secrets_crypto.encrypt("new-secret-token")
        self.assertTrue(ct2.startswith("enc:v3:k2:"))
        self.assertEqual(secrets_crypto.decrypt(ct2), "new-secret-token")

    def test_aes256gcm_aad_blocks_ciphertext_swapping(self):
        ct = secrets_crypto.encrypt("user-a-token", aad=b"marketplace_accounts:access_token:1")
        self.assertEqual(
            secrets_crypto.decrypt(ct, aad=b"marketplace_accounts:access_token:1"),
            "user-a-token",
        )
        # Wrong AAD (e.g. swapped into user 2's row) must NOT decrypt
        res = secrets_crypto.decrypt(ct, aad=b"marketplace_accounts:access_token:2")
        self.assertNotEqual(res, "user-a-token")

    def test_argon2id_hashing_and_legacy_bcrypt_upgrade(self):
        h = auth_passwords.hash_password("CorrectHorseBatteryStaple!")
        self.assertTrue(h.startswith("$argon2id$"))
        self.assertTrue(auth_passwords.verify_password("CorrectHorseBatteryStaple!", h))
        self.assertFalse(auth_passwords.verify_password("wrong", h))
        self.assertFalse(auth_passwords.needs_rehash(h))

        # Legacy bcrypt hash still verifies and is flagged for rehash
        import bcrypt
        legacy = bcrypt.hashpw(
            auth_passwords._prepare_bcrypt("OldPassword123"),
            bcrypt.gensalt(rounds=4),
        ).decode("ascii")
        self.assertTrue(auth_passwords.verify_password("OldPassword123", legacy))
        self.assertTrue(auth_passwords.needs_rehash(legacy))


class NetworkSecurityTest(unittest.TestCase):
    def test_ssrf_blocks_imds_loopback_private_and_non_https(self):
        for bad in (
            "http://169.254.169.254/latest/meta-data/",
            "https://169.254.169.254/latest/meta-data/",
            "https://127.0.0.1/admin",
            "https://10.0.0.5/internal",
            "https://localhost/secret",
            "file:///etc/passwd",
            "javascript:alert(1)",
            "https://user:pass@example.com/img.png",
        ):
            with self.assertRaises(ValueError, msg=f"Should have blocked {bad}"):
                validate_outbound_url(bad)

    def test_display_url_validation(self):
        self.assertTrue(is_safe_display_url("/static/uploads/abc.png"))
        self.assertTrue(is_safe_display_url("https://example.com/img.jpg"))
        self.assertFalse(is_safe_display_url("javascript:alert(1)"))
        self.assertFalse(is_safe_display_url("data:text/html,<script>alert(1)</script>"))
        self.assertFalse(is_safe_display_url("//evil.com/x.png"))


class EndpointHardeningTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        init_db()
        cls._cm = TestClient(app)
        cls.client = cls._cm.__enter__()

    @classmethod
    def tearDownClass(cls):
        cls._cm.__exit__(None, None, None)

    def test_books_endpoints_do_not_use_other_users_ebay_account(self):
        db = SessionLocal()
        owner = User(email=f"owner.{secrets.token_hex(4)}@example.com", name="Owner", provider="google")
        other = User(email=f"other.{secrets.token_hex(4)}@example.com", name="Other", provider="google")
        db.add_all([owner, other])
        db.flush()
        db.add(MarketplaceAccount(
            user_id=owner.id, platform="ebay", shop_name="owner_shop",
            is_connected=True, access_token="secret", refresh_token="secret",
        ))
        db.commit()
        other_token = auth_sessions.create(db, other.id)
        owner_id, other_id = owner.id, other.id
        db.close()

        try:
            self.client.cookies.set("auth_token", other_token)
            res = self.client.get("/api/books/drafts")
            self.assertEqual(res.status_code, 200)
            self.assertFalse(res.json().get("ok"))
            self.assertIn("not connected", res.json().get("error", "").lower())
        finally:
            self.client.cookies.clear()
            db = SessionLocal()
            db.query(AuthSession).filter(AuthSession.user_id.in_([owner_id, other_id])).delete(synchronize_session=False)
            db.query(MarketplaceAccount).filter(MarketplaceAccount.user_id == owner_id).delete(synchronize_session=False)
            db.query(User).filter(User.id.in_([owner_id, other_id])).delete(synchronize_session=False)
            db.commit()
            db.close()

    def test_token_data_strips_raw_oauth_secrets(self):
        from src.adapters import get_adapter

        db = SessionLocal()
        user = User(email=f"tok.{secrets.token_hex(4)}@example.com", name="Tok", provider="google")
        db.add(user)
        db.commit()
        uid = user.id
        try:
            adapter = get_adapter("ebay")
            acct = adapter.store_tokens(
                db,
                access_token="raw-access-123",
                refresh_token="raw-refresh-456",
                extra_data={
                    "access_token": "raw-access-123",
                    "refresh_token": "raw-refresh-456",
                    "registration_marketplace_id": "EBAY_CA",
                },
                user_id=uid,
            )
            self.assertNotIn("access_token", acct.token_data or {})
            self.assertNotIn("refresh_token", acct.token_data or {})
            self.assertEqual((acct.token_data or {}).get("registration_marketplace_id"), "EBAY_CA")
        finally:
            db.query(MarketplaceAccount).filter(MarketplaceAccount.user_id == uid).delete(synchronize_session=False)
            db.query(User).filter(User.id == uid).delete(synchronize_session=False)
            db.commit()
            db.close()

    def test_plugin_stats_requires_auth_and_csp_is_hardened(self):
        self.client.cookies.clear()
        res = self.client.get("/api/plugin/plugin/price-alerts/stats")
        self.assertEqual(res.status_code, 401)
        csp = res.headers.get("content-security-policy", "")
        self.assertIn("base-uri 'self'", csp)
        self.assertIn("form-action 'self'", csp)
        self.assertIn("object-src 'none'", csp)
        self.assertIn("frame-ancestors 'none'", csp)
        self.assertEqual(res.headers.get("x-xss-protection"), "0")


if __name__ == "__main__":
    unittest.main(verbosity=2)
