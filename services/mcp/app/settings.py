"""Settings for the documents connector, read from the environment once.

Refuses to start on combinations that would be unsafe in production, the same
rules as rsr-mcp-sql's src/config/env.ts: no dev sign-in in production, an
https public URL ending in /mcp, and an audience that is the API app's client
ID (Entra v2 tokens never carry an api:// audience).
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from urllib.parse import urlparse

_GUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")


class SettingsError(ValueError):
    pass


def _list(value: str | None) -> list[str]:
    return [v.strip() for v in (value or "").split(",") if v.strip()]


def _bool(value: str | None, default: bool) -> bool:
    if value is None or value.strip() == "":
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


def _int(env: dict[str, str], name: str, default: int, low: int, high: int) -> int:
    raw = env.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise SettingsError(f"{name} must be a whole number") from exc
    if not low <= value <= high:
        raise SettingsError(f"{name} must be between {low} and {high}")
    return value


@dataclass(frozen=True)
class Settings:
    auth_mode: str  # "entra" or "dev"
    production: bool
    public_url: str
    tenant_id: str
    audience: str
    allowed_client_ids: list[str]
    scopes: list[str]
    clock_tolerance_s: int
    query_url: str
    service_api_key: str
    query_timeout_s: float
    rate_limit_per_minute: int
    max_body_bytes: int
    log_searches: bool
    dev_key_path: str
    allowed_hosts: list[str] = field(default_factory=list)

    @property
    def issuer(self) -> str:
        if self.auth_mode == "dev":
            return DEV_ISSUER
        return f"https://login.microsoftonline.com/{self.tenant_id}/v2.0"

    @property
    def jwks_url(self) -> str:
        return f"https://login.microsoftonline.com/{self.tenant_id}/discovery/v2.0/keys"


DEV_ISSUER = "http://localhost/ragflow-mcp-dev-issuer"
DEV_TENANT = "00000000-0000-0000-0000-00000000d0c5"
DEV_AUDIENCE = "00000000-0000-0000-0000-0000000a0d1e"
DEV_CLIENT = "00000000-0000-0000-0000-00000000c11e"


def load_settings(env: dict[str, str] | None = None) -> Settings:
    env = dict(os.environ if env is None else env)
    mode = (env.get("AUTH_MODE") or "entra").strip().lower()
    if mode not in ("entra", "dev"):
        raise SettingsError("AUTH_MODE must be entra or dev")
    production = (env.get("APP_ENV") or "production").strip().lower() == "production"
    if mode == "dev" and production:
        raise SettingsError("AUTH_MODE=dev is refused when APP_ENV=production")

    public_url = (env.get("MCP_PUBLIC_URL") or "").strip().rstrip("/")
    parsed = urlparse(public_url)
    if not public_url or not parsed.path.endswith("/mcp"):
        raise SettingsError("MCP_PUBLIC_URL must be the full URL of the /mcp endpoint")
    if parsed.scheme != "https" and not (mode == "dev" and parsed.hostname in ("localhost", "127.0.0.1")):
        raise SettingsError("MCP_PUBLIC_URL must use https")

    if mode == "dev":
        tenant, audience, clients = DEV_TENANT, DEV_AUDIENCE, [DEV_CLIENT]
        scopes = _list(env.get("AUTH_SCOPES")) or [f"{public_url}/access_as_user"]
    else:
        tenant = (env.get("AUTH_TENANT_ID") or "").strip()
        audience = (env.get("AUTH_AUDIENCE") or "").strip()
        clients = _list(env.get("AUTH_ALLOWED_CLIENT_IDS"))
        scopes = _list(env.get("AUTH_SCOPES"))
        if not _GUID.match(tenant):
            raise SettingsError("AUTH_TENANT_ID must be the tenant's GUID")
        if not _GUID.match(audience):
            raise SettingsError(
                "AUTH_AUDIENCE must be the API app's client ID (a GUID), not an api:// URI: "
                "Entra v2 access tokens carry the client ID as their audience"
            )
        if not clients or not all(_GUID.match(c) for c in clients):
            raise SettingsError("AUTH_ALLOWED_CLIENT_IDS must list one or more client IDs (GUIDs)")
        if not scopes:
            raise SettingsError("AUTH_SCOPES must name the API's delegated scope, e.g. <Application ID URI>/access_as_user")

    query_url = (env.get("QUERY_URL") or "").strip().rstrip("/")
    if not query_url:
        raise SettingsError("QUERY_URL must point at the query service")
    service_key = env.get("SERVICE_API_KEY") or ""
    if production and not service_key:
        raise SettingsError("SERVICE_API_KEY must be set in production")

    return Settings(
        auth_mode=mode,
        production=production,
        public_url=public_url,
        tenant_id=tenant,
        audience=audience,
        allowed_client_ids=clients,
        scopes=scopes,
        clock_tolerance_s=_int(env, "AUTH_CLOCK_TOLERANCE_S", 30, 0, 300),
        query_url=query_url,
        service_api_key=service_key,
        query_timeout_s=float(_int(env, "QUERY_TIMEOUT_S", 10, 1, 60)),
        rate_limit_per_minute=_int(env, "MCP_RATE_LIMIT_PER_MINUTE", 60, 1, 10_000),
        max_body_bytes=_int(env, "MCP_MAX_BODY_BYTES", 65_536, 1024, 4_194_304),
        log_searches=_bool(env.get("MCP_LOG_SEARCHES"), True),
        dev_key_path=(env.get("DEV_KEY_PATH") or "/tmp/ragflow-mcp-dev-key.pem").strip(),
        allowed_hosts=_list(env.get("MCP_ALLOWED_HOSTS")),
    )
