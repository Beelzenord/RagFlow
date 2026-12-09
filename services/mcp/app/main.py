"""The documents connector: a remote MCP server Claude reaches with an Entra
sign-in, offering one read-only tool over the query service's /search.

Stateless streamable HTTP on POST /mcp (as rsr-mcp-sql, ADR 0004): no session
outlives a request, so one caller's state can never reach another's.
"""
from __future__ import annotations

import json
import logging
import time
import uuid
from collections import defaultdict, deque
from typing import Any

import mcp_types as types
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.routes import create_protected_resource_routes
from mcp.server.auth.settings import AuthSettings
from mcp.server.context import ServerRequestContext
from mcp.server.lowlevel import Server
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import AnyHttpUrl
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from .auth import Caller, EntraTokenVerifier, caller_of, dev_key_resolver, entra_key_resolver
from .search import QueryClient, SearchError
from .settings import Settings, load_settings
from .tools import TOOL_NAME, InvalidArguments, parse_arguments, render, tool

logging.basicConfig(level=logging.INFO, format="%(message)s")
log = logging.getLogger("mcp")
# One line per call to the query service would be noise next to the audit line.
logging.getLogger("httpx").setLevel(logging.WARNING)

INSTRUCTIONS = (
    "Rahmqvist's internal documents: staff handbook, HR policies and routines. Use "
    f"{TOOL_NAME} for questions about Rahmqvist's rules and benefits, pass the person's "
    "country as the market, and answer only from the passages it returns."
)


def audit(sink: Any, **fields: Any) -> None:
    """One JSON line per tool call. Never the question or the passages."""
    sink(json.dumps({"event": "mcp.tool.audit", **fields}, ensure_ascii=False))


class RateLimiter:
    """Calls per person per minute, per replica - keyed on the Entra object ID."""

    def __init__(self, per_minute: int, clock: Any = time.monotonic):
        self.per_minute = per_minute
        self._clock = clock
        self._calls: dict[str, deque[float]] = defaultdict(deque)

    def allow(self, key: str) -> bool:
        now = self._clock()
        calls = self._calls[key]
        while calls and now - calls[0] >= 60:
            calls.popleft()
        if len(calls) >= self.per_minute:
            return False
        calls.append(now)
        return True


def _error(code: str, message: str, correlation_id: str) -> types.CallToolResult:
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=f"{message} (code: {code}, correlationId: {correlation_id})")],
        is_error=True,
    )


def build_server(settings: Settings, client: QueryClient, audit_sink: Any = log.info) -> Server:
    limiter = RateLimiter(settings.rate_limit_per_minute)

    async def list_tools(ctx: ServerRequestContext, params: Any) -> types.ListToolsResult:
        try:
            markets = await client.markets()
        except SearchError:
            markets = None
        return types.ListToolsResult(tools=[tool(markets)])

    async def call_tool(ctx: ServerRequestContext, params: types.CallToolRequestParams) -> types.CallToolResult:
        correlation_id = str(uuid.uuid4())
        started = time.monotonic()
        caller: Caller | None = caller_of(get_access_token())
        fields: dict[str, Any] = {
            "tool": params.name,
            "oid": caller.oid if caller else None,
            "tenantId": caller.tenant_id if caller else None,
            "clientId": caller.client_id if caller else None,
            "correlationId": correlation_id,
        }

        def done(outcome: str, error_code: str | None = None, **extra: Any) -> None:
            audit(audit_sink, **fields, outcome=outcome, errorCode=error_code,
                  durationMs=round((time.monotonic() - started) * 1000), **extra)

        if params.name != TOOL_NAME:
            done("error", "invalid_request")
            return _error("invalid_request", f"Unknown tool {params.name!r}.", correlation_id)
        if caller is None or not caller.oid:
            done("error", "unauthenticated")
            return _error("unauthenticated", "Sign in again to use the documents.", correlation_id)
        if not limiter.allow(caller.oid):
            done("error", "rate_limited")
            return _error("rate_limited", "Too many searches in a short time. Wait a minute and try again.", correlation_id)
        try:
            markets = await client.markets()
            query, market, max_results = parse_arguments(params.arguments, markets)
            fields["market"] = market
            result = await client.search(query, market, max_results, log=settings.log_searches)
        except InvalidArguments as exc:
            done("error", "invalid_request")
            return _error("invalid_request", str(exc), correlation_id)
        except SearchError as exc:
            done("error", exc.code)
            return _error(exc.code, exc.message, correlation_id)
        except Exception:  # noqa: BLE001 - details stay in the server log
            log.exception("search_documents failed (correlationId %s)", correlation_id)
            done("error", "internal")
            return _error("internal", "Something went wrong while searching the documents.", correlation_id)
        hits = len(result.get("passages") or [])
        done("ok", resultCount=hits)
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=render(result))],
            structured_content=result,
        )

    return Server(
        "rahmqvist-documents",
        version="1.0.0",
        title="Rahmqvist documents",
        instructions=INSTRUCTIONS,
        on_list_tools=list_tools,
        on_call_tool=call_tool,
    )


def create_app(settings: Settings | None = None, client: QueryClient | None = None, audit_sink: Any = log.info) -> Starlette:
    settings = settings or load_settings()
    client = client or QueryClient(settings.query_url, settings.service_api_key, settings.query_timeout_s)
    server = build_server(settings, client, audit_sink)
    key_for = dev_key_resolver(settings) if settings.auth_mode == "dev" else entra_key_resolver(settings)
    auth = AuthSettings(
        issuer_url=AnyHttpUrl(settings.issuer),
        resource_server_url=AnyHttpUrl(settings.public_url),
        required_scopes=settings.scopes,
        # The verifier checks the audience itself (Entra puts the client ID there).
        validate_token_resource=False,
    )

    async def healthz(request: Request) -> JSONResponse:
        return JSONResponse({"status": "ok"})

    # rsr-mcp-sql also serves the metadata at the root path; some clients look there.
    root_metadata = [
        Route("/.well-known/oauth-protected-resource", r.endpoint, methods=list(r.methods or ["GET"]))
        for r in create_protected_resource_routes(
            resource_url=AnyHttpUrl(settings.public_url),
            authorization_servers=[AnyHttpUrl(settings.issuer)],
            scopes_supported=settings.scopes,
        )
    ]

    security = (
        TransportSecuritySettings(enable_dns_rebinding_protection=True, allowed_hosts=settings.allowed_hosts)
        if settings.allowed_hosts
        else TransportSecuritySettings(enable_dns_rebinding_protection=False)
    )
    app = server.streamable_http_app(
        streamable_http_path="/mcp",
        json_response=True,
        stateless_http=True,
        max_request_body_size=settings.max_body_bytes,
        transport_security=security,
        host="0.0.0.0",
        auth=auth,
        token_verifier=EntraTokenVerifier(settings, key_for),
        custom_starlette_routes=[Route("/healthz", healthz, methods=["GET"]), *root_metadata],
    )
    app.state.query_client = client
    return app


def app_factory() -> Starlette:
    """For uvicorn --factory: settings are read at start-up, not at import."""
    return create_app()
