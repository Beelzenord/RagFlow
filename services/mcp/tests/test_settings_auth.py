"""Start-up refusals and the token checks (ported from rsr-mcp-sql's auth tests)."""
from __future__ import annotations

import asyncio
import time
import unittest

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

from app.auth import EntraTokenVerifier, dev_key_resolver
from app.settings import SettingsError, load_settings

from .helpers import dev_settings, token

ENTRA = {
    "AUTH_MODE": "entra",
    "APP_ENV": "production",
    "MCP_PUBLIC_URL": "https://docs-mcp.example.com/mcp",
    "AUTH_TENANT_ID": "d3fd40e7-0000-4000-8000-000000000001",
    "AUTH_AUDIENCE": "a1b2c3d4-0000-4000-8000-000000000002",
    "AUTH_ALLOWED_CLIENT_IDS": "685bd436-0000-4000-8000-000000000003",
    "AUTH_SCOPES": "https://docs-mcp.example.com/mcp/access_as_user",
    "QUERY_URL": "http://ragflow-query",
    "SERVICE_API_KEY": "k",
}


class SettingsTests(unittest.TestCase):
    def test_entra_settings_load(self):
        s = load_settings(ENTRA)
        self.assertEqual(s.issuer, "https://login.microsoftonline.com/d3fd40e7-0000-4000-8000-000000000001/v2.0")

    def refused(self, **changes):
        env = {**ENTRA, **changes}
        with self.assertRaises(SettingsError):
            load_settings({k: v for k, v in env.items() if v is not None})

    def test_dev_sign_in_refused_in_production(self):
        self.refused(AUTH_MODE="dev")

    def test_api_uri_audience_refused(self):
        self.refused(AUTH_AUDIENCE="api://a1b2c3d4-0000-4000-8000-000000000002")

    def test_public_url_must_be_https_mcp(self):
        self.refused(MCP_PUBLIC_URL="http://docs-mcp.example.com/mcp")
        self.refused(MCP_PUBLIC_URL="https://docs-mcp.example.com/")

    def test_clients_scopes_and_service_key_required(self):
        self.refused(AUTH_ALLOWED_CLIENT_IDS="")
        self.refused(AUTH_SCOPES="")
        self.refused(SERVICE_API_KEY="")


class VerifierTests(unittest.TestCase):
    def setUp(self):
        self.settings = dev_settings()
        self.verifier = EntraTokenVerifier(self.settings, dev_key_resolver(self.settings))

    def verify(self, tok):
        return asyncio.run(self.verifier.verify_token(tok))

    def test_valid_token(self):
        result = self.verify(token(self.settings, oid="abc"))
        self.assertIsNotNone(result)
        self.assertEqual(result.subject, "abc")
        self.assertEqual(result.scopes, self.settings.scopes)

    def test_rejections(self):
        now = int(time.time())
        cases = {
            "issuer": {"iss": "https://login.microsoftonline.com/other/v2.0"},
            "audience": {"aud": "00000000-0000-0000-0000-000000000999"},
            "tenant": {"tid": "00000000-0000-0000-0000-000000000998"},
            "client": {"azp": "00000000-0000-0000-0000-000000000997"},
            "expired": {"exp": now - 120, "iat": now - 3600},
            "no iat": {"iat": None},
            "no exp": {"exp": None},
            "no scope": {"scp": None},
            "other scope": {"scp": "User.Read"},
            "no subject": {"oid": None},
        }
        for name, overrides in cases.items():
            with self.subTest(name):
                self.assertIsNone(self.verify(token(self.settings, **overrides)))

    def test_clock_tolerance(self):
        now = int(time.time())
        self.assertIsNotNone(self.verify(token(self.settings, exp=now - 10)))

    def test_other_algorithm_or_key_rejected(self):
        claims = jwt.decode(token(self.settings), options={"verify_signature": False})
        self.assertIsNone(self.verify(jwt.encode(claims, "secret-secret-secret-secret-1234", algorithm="HS256")))
        other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.assertIsNone(self.verify(jwt.encode(claims, other, algorithm="RS256")))
        self.assertIsNone(self.verify("not-a-token"))


if __name__ == "__main__":
    unittest.main()
