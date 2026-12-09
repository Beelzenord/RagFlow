"""Shared test setup: dev-mode settings, a fake query service, token minting."""
from __future__ import annotations

import json
import os
import tempfile
from typing import Any, Callable

import httpx

from app.auth import mint_dev_token
from app.search import QueryClient
from app.settings import Settings, load_settings

_KEY_DIR = tempfile.mkdtemp(prefix="ragflow-mcp-test-")

MARKETS = [{"code": "NO", "name": "Norway"}, {"code": "SE", "name": "Sweden"}]

SEARCH_RESULT = {
    "market": "SE",
    "market_name": "Sweden",
    "guidance": "Each source below is marked \"applies to: everyone\" or with the markets ...",
    "passages": [
        {
            "n": 1,
            "document_id": "d1",
            "filename": "Personalhandbok ER Sweden_2026.pdf",
            "page_number": 12,
            "heading": "Bilersättning",
            "applies_to": "Sweden",
            "text": "Milersättning betalas med 25 kr per mil.",
            "score": 0.81,
        },
        {
            "n": 2,
            "document_id": "d2",
            "filename": "Policy arbetsverktyg.pdf",
            "page_number": None,
            "heading": None,
            "applies_to": None,
            "text": "Gäller alla anställda.",
            "score": 0.62,
        },
    ],
}


def dev_settings(**env: str) -> Settings:
    base = {
        "AUTH_MODE": "dev",
        "APP_ENV": "development",
        "MCP_PUBLIC_URL": "http://localhost:8003/mcp",
        "QUERY_URL": "http://query.test",
        "SERVICE_API_KEY": "test-key",
        "DEV_KEY_PATH": os.path.join(_KEY_DIR, "dev-key.pem"),
    }
    base.update(env)
    return load_settings(base)


class FakeQuery:
    """Answers /markets and /search like the query service; records requests."""

    def __init__(self, search: Callable[[dict[str, Any]], httpx.Response] | None = None):
        self.requests: list[tuple[str, dict[str, Any] | None, dict[str, str]]] = []
        self._search = search or (lambda body: httpx.Response(200, json={**SEARCH_RESULT, "market": body["market"]}))

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        self.requests.append((request.url.path, body, dict(request.headers)))
        if request.url.path == "/markets":
            return httpx.Response(200, json={"markets": MARKETS})
        if request.url.path == "/search":
            return self._search(body or {})
        return httpx.Response(404)

    def client(self, settings: Settings) -> QueryClient:
        return QueryClient(
            settings.query_url, settings.service_api_key, settings.query_timeout_s,
            transport=httpx.MockTransport(self.handler),
        )


def token(settings: Settings, **overrides: Any) -> str:
    return mint_dev_token(settings, **overrides)
