"""The connector end to end over HTTP: sign-in metadata, the tool, the audit
line, limits and failures - with a fake query service behind it."""
from __future__ import annotations

import json
import unittest

import httpx
from starlette.testclient import TestClient

from app.main import create_app
from app.tools import InvalidArguments, parse_arguments, render, tool

from .helpers import MARKETS, SEARCH_RESULT, FakeQuery, dev_settings, token

HEADERS = {"accept": "application/json, text/event-stream", "content-type": "application/json"}


class Harness:
    def __init__(self, fake: FakeQuery | None = None, **env: str):
        self.settings = dev_settings(**env)
        self.fake = fake or FakeQuery()
        self.audit: list[dict] = []
        app = create_app(self.settings, self.fake.client(self.settings), audit_sink=lambda line: self.audit.append(json.loads(line)))
        self.client = TestClient(app, base_url="http://localhost:8003")

    def __enter__(self):
        self.client.__enter__()
        return self

    def __exit__(self, *exc):
        self.client.__exit__(*exc)

    def rpc(self, method: str, params: dict | None = None, tok: str | None = None, rid: int = 1):
        headers = dict(HEADERS)
        if tok is not False:
            headers["authorization"] = f"Bearer {tok or token(self.settings)}"
        return self.client.post("/mcp", headers=headers, json={"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}})

    def initialize(self):
        return self.rpc("initialize", {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "test", "version": "1"},
        })

    def call(self, arguments: dict, tok: str | None = None):
        r = self.rpc("tools/call", {"name": "search_documents", "arguments": arguments}, tok=tok)
        return r.json()["result"]


class SignInTests(unittest.TestCase):
    def test_no_token_is_401_with_metadata_pointer(self):
        with Harness() as h:
            r = h.rpc("tools/list", tok=False)
        self.assertEqual(r.status_code, 401)
        self.assertIn("resource_metadata=", r.headers.get("www-authenticate", ""))
        self.assertIn("/.well-known/oauth-protected-resource/mcp", r.headers["www-authenticate"])

    def test_bad_token_is_401(self):
        with Harness() as h:
            r = h.rpc("tools/list", tok=token(h.settings, aud="00000000-0000-0000-0000-000000000999"))
        self.assertEqual(r.status_code, 401)

    def test_protected_resource_metadata(self):
        with Harness() as h:
            for path in ("/.well-known/oauth-protected-resource/mcp", "/.well-known/oauth-protected-resource"):
                with self.subTest(path):
                    meta = h.client.get(path).json()
                    self.assertEqual(meta["resource"], "http://localhost:8003/mcp")
                    self.assertEqual(meta["authorization_servers"], [h.settings.issuer])
                    self.assertEqual(meta["scopes_supported"], h.settings.scopes)

    def test_healthz_is_public(self):
        with Harness() as h:
            self.assertEqual(h.client.get("/healthz").json(), {"status": "ok"})


class ToolTests(unittest.TestCase):
    def test_initialize_and_list_tools(self):
        with Harness() as h:
            self.assertEqual(h.initialize().status_code, 200)
            tools = h.rpc("tools/list").json()["result"]["tools"]
        self.assertEqual([t["name"] for t in tools], ["search_documents"])
        schema = tools[0]["inputSchema"]
        self.assertEqual(schema["properties"]["market"]["enum"], ["NO", "SE", "all"])
        self.assertEqual(schema["required"], ["query", "market"])
        self.assertTrue(tools[0]["annotations"]["readOnlyHint"])

    def test_search_returns_passages_and_audits_without_the_question(self):
        with Harness() as h:
            result = h.call({"query": "Hur mycket är milersättningen?", "market": "se"})
            self.assertFalse(result.get("isError"))
            text = result["content"][0]["text"]
            self.assertIn("Sweden (SE)", text)
            self.assertIn("[1] Personalhandbok ER Sweden_2026.pdf, p. 12 - Bilersättning - applies to: Sweden", text)
            self.assertIn("applies to: everyone", text)
            self.assertLess(text.index("Each source below"), text.index("Passages:"))
            self.assertEqual(result["structuredContent"]["passages"][0]["page_number"], 12)
            path, body, headers = h.fake.requests[-1]
            self.assertEqual(path, "/search")
            self.assertEqual(body, {"query": "Hur mycket är milersättningen?", "market": "SE", "max_results": 6, "log": True})
            self.assertEqual(headers["x-api-key"], "test-key")
            line = h.audit[-1]
            self.assertEqual((line["outcome"], line["market"], line["resultCount"]), ("ok", "SE", 2))
            self.assertEqual(line["oid"], "11111111-1111-1111-1111-111111111111")
            self.assertNotIn("milersättningen", json.dumps(line))

    def test_log_switch_is_passed_on(self):
        with Harness(MCP_LOG_SEARCHES="false") as h:
            h.call({"query": "semester", "market": "all"})
            self.assertFalse(h.fake.requests[-1][1]["log"])

    def test_bad_arguments_are_tool_errors(self):
        with Harness() as h:
            for args in ({"query": "x", "market": "SE"}, {"query": "semester"}, {"query": "semester", "market": "DE"},
                         {"query": "semester", "market": "SE", "extra": 1}, {"query": "semester", "market": "SE", "max_results": 50}):
                with self.subTest(args):
                    result = h.call(args)
                    self.assertTrue(result["isError"])
                    self.assertIn("code: invalid_request", result["content"][0]["text"])
            self.assertFalse(any(p == "/search" for p, _, _ in h.fake.requests))

    def test_query_service_down_or_slow(self):
        def slow(body):
            raise httpx.ReadTimeout("slow")
        for fake, code in ((FakeQuery(lambda body: httpx.Response(500)), "dependency_unavailable"), (FakeQuery(slow), "timeout")):
            with self.subTest(code), Harness(fake) as h:
                result = h.call({"query": "semester", "market": "SE"})
                self.assertTrue(result["isError"])
                self.assertIn(f"code: {code}", result["content"][0]["text"])
                self.assertEqual(h.audit[-1]["errorCode"], code)

    def test_rate_limit_per_person(self):
        with Harness(MCP_RATE_LIMIT_PER_MINUTE="2") as h:
            first, second = token(h.settings, oid="a"), token(h.settings, oid="b")
            results = [h.call({"query": "semester", "market": "SE"}, tok=first) for _ in range(3)]
            self.assertEqual([bool(r.get("isError")) for r in results], [False, False, True])
            self.assertIn("code: rate_limited", results[2]["content"][0]["text"])
            self.assertFalse(h.call({"query": "semester", "market": "SE"}, tok=second).get("isError"))


class PureTests(unittest.TestCase):
    def test_parse_arguments(self):
        self.assertEqual(parse_arguments({"query": " semester ", "market": "All"}, MARKETS), ("semester", "all", 6))
        with self.assertRaises(InvalidArguments):
            parse_arguments({"query": "semester", "market": "SE", "max_results": True}, MARKETS)

    def test_render_without_hits_says_not_covered(self):
        text = render({"market": "NO", "market_name": "Norway", "guidance": None, "passages": []})
        self.assertIn("do not cover", text)

    def test_tool_without_market_list(self):
        schema = tool(None).input_schema["properties"]["market"]
        self.assertNotIn("enum", schema)
        self.assertIn("pattern", schema)

    def test_render_all_markets(self):
        text = render({**SEARCH_RESULT, "market": "all", "market_name": None})
        self.assertTrue(text.startswith("Searched the documents for all countries."))


if __name__ == "__main__":
    unittest.main()
