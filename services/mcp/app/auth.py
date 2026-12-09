"""Who is calling: Entra access tokens, checked the way rsr-mcp-sql checks them
(src/auth/verifier.ts).

- RS256 only, signed by a key from the tenant's JWKS (cached a day).
- Issuer https://login.microsoftonline.com/{tenant}/v2.0, audience = the API
  app's client ID, `tid` = the tenant.
- `exp` and `iat` required, with a small clock tolerance.
- The calling app (`azp`, or `appid` on older tokens) must be allowed.
- The delegated scope must be in `scp`.

Every failure looks the same to the caller (the SDK answers 401 "invalid_token");
the reason is logged here, never the token.

AUTH_MODE=dev swaps the JWKS for one local key pair, kept in a file so
`python -m app.dev_token` can mint tokens for local testing. Same checks.
"""
from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass
from typing import Any, Callable

import anyio
import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from mcp.server.auth.provider import AccessToken

from .settings import DEV_CLIENT, DEV_TENANT, Settings

log = logging.getLogger("mcp.auth")

JWKS_CACHE_SECONDS = 24 * 3600


@dataclass(frozen=True)
class Caller:
    oid: str
    tenant_id: str
    client_id: str


def caller_of(token: AccessToken | None) -> Caller | None:
    if token is None or not token.claims:
        return None
    return Caller(oid=token.subject or "", tenant_id=token.claims.get("tid", ""), client_id=token.client_id)


class EntraTokenVerifier:
    """mcp.server.auth.provider.TokenVerifier for Entra v2 access tokens."""

    def __init__(self, settings: Settings, key_for: Callable[[str], Any]):
        self.settings = settings
        # key_for(token) -> the public key that should have signed it. Blocking
        # (PyJWKClient fetches over HTTP), so it is run in a worker thread.
        self._key_for = key_for

    async def verify_token(self, token: str) -> AccessToken | None:
        try:
            return await self._verify(token)
        except Exception as exc:  # noqa: BLE001 - every failure is the same 401
            reason = str(exc) if isinstance(exc, _Rejected) else type(exc).__name__
            log.info("bearer token rejected: %s", reason)
            return None

    async def _verify(self, token: str) -> AccessToken:
        s = self.settings
        header = jwt.get_unverified_header(token)
        if header.get("alg") != "RS256":
            raise _Rejected("algorithm")
        key = await anyio.to_thread.run_sync(self._key_for, token)
        claims = jwt.decode(
            token,
            key,
            algorithms=["RS256"],
            audience=s.audience,
            issuer=s.issuer,
            leeway=s.clock_tolerance_s,
            options={"require": ["exp", "iat", "iss", "aud"]},
        )
        if claims.get("tid") != s.tenant_id:
            raise _Rejected("tenant")
        client_id = claims.get("azp") or claims.get("appid") or ""
        if client_id not in s.allowed_client_ids:
            raise _Rejected("client")
        granted = set(str(claims.get("scp") or "").split())
        # AUTH_SCOPES holds full scope URIs (<Application ID URI>/access_as_user);
        # the token's scp holds the bare names.
        scopes = [full for full in s.scopes if full.rsplit("/", 1)[-1] in granted]
        if not scopes:
            raise _Rejected("scope")
        oid = claims.get("oid") or claims.get("sub")
        if not oid:
            raise _Rejected("subject")
        return AccessToken(
            token=token,
            client_id=client_id,
            scopes=scopes,
            expires_at=int(claims["exp"]),
            subject=str(oid),
            claims={"tid": claims.get("tid"), "iss": claims.get("iss")},
        )


class _Rejected(Exception):
    pass


def entra_key_resolver(settings: Settings) -> Callable[[str], Any]:
    client = jwt.PyJWKClient(settings.jwks_url, cache_keys=True, lifespan=JWKS_CACHE_SECONDS)
    return lambda token: client.get_signing_key_from_jwt(token).key


# --- Local development --------------------------------------------------------------

def dev_private_key(path: str) -> rsa.RSAPrivateKey:
    """The local signing key, created on first use (mode 600)."""
    if os.path.exists(path):
        with open(path, "rb") as f:
            return serialization.load_pem_private_key(f.read(), password=None)  # type: ignore[return-value]
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(pem)
    return key


def dev_key_resolver(settings: Settings) -> Callable[[str], Any]:
    public = dev_private_key(settings.dev_key_path).public_key()
    return lambda token: public


def mint_dev_token(
    settings: Settings,
    oid: str = "11111111-1111-1111-1111-111111111111",
    lifetime_s: int = 3600,
    **overrides: Any,
) -> str:
    """A token the dev verifier accepts. Overrides replace or (None) drop claims."""
    now = int(time.time())
    claims: dict[str, Any] = {
        "iss": settings.issuer,
        "aud": settings.audience,
        "tid": DEV_TENANT,
        "azp": DEV_CLIENT,
        "oid": oid,
        "scp": " ".join(s.rsplit("/", 1)[-1] for s in settings.scopes),
        "iat": now,
        "nbf": now,
        "exp": now + lifetime_s,
    }
    for name, value in overrides.items():
        if value is None:
            claims.pop(name, None)
        else:
            claims[name] = value
    key = dev_private_key(settings.dev_key_path)
    return jwt.encode(claims, key, algorithm="RS256")
