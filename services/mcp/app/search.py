"""The query service's /search and /markets, over HTTP with the service key."""
from __future__ import annotations

import time
from typing import Any

import anyio
import httpx

MARKETS_CACHE_SECONDS = 300


class SearchError(Exception):
    """A failure the caller may see: `code` is one of the public error codes."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class QueryClient:
    def __init__(self, base_url: str, api_key: str, timeout_s: float, transport: httpx.AsyncBaseTransport | None = None):
        self._http = httpx.AsyncClient(
            base_url=base_url,
            headers={"x-api-key": api_key} if api_key else {},
            timeout=timeout_s,
            transport=transport,
        )
        self._markets: list[dict[str, str]] | None = None
        self._markets_at = 0.0
        self._lock = anyio.Lock()

    async def aclose(self) -> None:
        await self._http.aclose()

    async def markets(self) -> list[dict[str, str]]:
        """Every market (code, name), cached for five minutes. A failure reuses
        the last list if there is one."""
        async with self._lock:
            if self._markets is not None and time.monotonic() - self._markets_at < MARKETS_CACHE_SECONDS:
                return self._markets
            try:
                r = await self._http.get("/markets")
                r.raise_for_status()
                self._markets = [
                    {"code": str(m["code"]), "name": str(m["name"])} for m in r.json().get("markets", [])
                ]
                self._markets_at = time.monotonic()
            except (httpx.HTTPError, ValueError, KeyError):
                if self._markets is None:
                    raise SearchError("dependency_unavailable", "The document search is unavailable right now.")
            return self._markets

    async def search(self, query: str, market: str, max_results: int, log: bool) -> dict[str, Any]:
        try:
            r = await self._http.post(
                "/search",
                json={"query": query, "market": market, "max_results": max_results, "log": log},
            )
        except httpx.TimeoutException as exc:
            raise SearchError("timeout", "The document search took too long. Try again in a moment.") from exc
        except httpx.HTTPError as exc:
            raise SearchError("dependency_unavailable", "The document search is unavailable right now.") from exc
        if r.status_code in (400, 422):
            detail = _detail(r)
            raise SearchError("invalid_request", detail or "The search request was not valid.")
        if r.status_code >= 400:
            raise SearchError("dependency_unavailable", "The document search is unavailable right now.")
        return r.json()


def _detail(r: httpx.Response) -> str:
    try:
        detail = r.json().get("detail")
    except ValueError:
        return ""
    if isinstance(detail, str):
        return detail
    if isinstance(detail, list) and detail:
        # FastAPI validation errors: name the field, not the whole payload.
        first = detail[0]
        where = ".".join(str(p) for p in first.get("loc", [])[1:])
        return f"{where}: {first.get('msg', 'invalid')}".strip(": ")
    return ""
