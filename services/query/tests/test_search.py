"""/search and /markets: retrieval without an answer, for the Claude connector.

Needs the query service's dependencies, so it is skipped where they are not
installed and run inside the container:

    docker compose run --rm --no-deps -v ./services/query/tests:/app/tests query \\
        python -m unittest discover -s tests -t .
"""
from __future__ import annotations

import asyncio
import json
import unittest
from contextlib import asynccontextmanager
from unittest import mock

try:
    from fastapi.testclient import TestClient
    from sqlalchemy.exc import ProgrammingError

    from app import answer_log, main

    DEPS = True
except Exception:  # pragma: no cover - depends on the environment
    DEPS = False

DOC_SE = "9b5a178a-0000-0000-0000-000000000001"
DOC_GLOBAL = "9b5a178a-0000-0000-0000-000000000003"
SE_ONLY = {DOC_SE: {"countries": [{"code": "SE", "name": "Sweden"}], "groups": []}}
MARKETS = [{"code": "NO", "name": "Norway"}, {"code": "SE", "name": "Sweden"}]


def row(doc: str, n: int, name: str, content: str) -> dict:
    return {
        "document_id": doc,
        "original_filename": name,
        "page_number": n,
        "heading": "Bilersättning",
        "content": content,
        "score": 0.71234,
        "in_dense": True,
        "in_lexical": False,
    }


ROWS = [row(DOC_SE, 4, "handbok-se.pdf", "25 kr per mil."), row(DOC_GLOBAL, 2, "group.pdf", "EUR 0.30 per km.")]


@unittest.skipUnless(DEPS, "needs the query service's dependencies")
class SearchEndpointTests(unittest.TestCase):
    def setUp(self) -> None:
        main.app.state.embedder = object()
        main.app.state.llm = object()
        self.client = TestClient(main.app, headers={"x-api-key": main.settings.service_api_key or ""})
        self.retrieved: list = []
        self.queued: list = []

        async def fake_retrieve(req, embedder, search_query=None, llm=None):
            self.retrieved.append(req)
            return self.rows, self.audiences, self.chosen

        async def fake_markets():
            return MARKETS

        def fake_background(coro):
            self.queued.append(coro)
            coro.close()

        self.rows, self.audiences, self.chosen = ROWS, SE_ONLY, "Sweden"
        for target, value in (("_retrieve", fake_retrieve), ("_markets", fake_markets), ("_in_background", fake_background)):
            patcher = mock.patch.object(main, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def post(self, **body):
        return self.client.post("/search", json={"query": "milersättning", **body})

    def test_passages_carry_text_page_and_who_they_apply_to(self) -> None:
        r = self.post(market="SE")
        self.assertEqual(r.status_code, 200)
        data = r.json()
        self.assertEqual((data["market"], data["market_name"]), ("SE", "Sweden"))
        first, second = data["passages"]
        self.assertEqual(
            (first["n"], first["filename"], first["page_number"], first["applies_to"], first["text"]),
            (1, "handbok-se.pdf", 4, "Sweden", "25 kr per mil."),
        )
        self.assertIsNone(second["applies_to"])
        self.assertIn("The person asking works in Sweden", data["guidance"])
        req = self.retrieved[-1]
        self.assertEqual((req.market, req.top_k, req.question), ("SE", 6, "milersättning"))

    def test_all_markets_searches_without_a_market(self) -> None:
        self.chosen = None
        data = self.post(market="all", max_results=3).json()
        self.assertIsNone(self.retrieved[-1].market)
        self.assertEqual(self.retrieved[-1].top_k, 3)
        self.assertIn("has not chosen a market", data["guidance"])

    def test_no_guidance_when_nothing_is_market_limited(self) -> None:
        self.audiences = {}
        self.assertIsNone(self.post(market="SE").json()["guidance"])

    def test_unknown_market_lists_the_valid_ones(self) -> None:
        r = self.post(market="DE")
        self.assertEqual(r.status_code, 400)
        self.assertIn("NO (Norway), SE (Sweden), all", r.json()["detail"])
        self.assertEqual(self.retrieved, [])

    def test_bad_input_is_422(self) -> None:
        for body in ({"market": "se"}, {"market": "SE", "max_results": 11}, {"market": "SE", "query": "x"}):
            with self.subTest(body):
                self.assertEqual(self.client.post("/search", json={"query": "milersättning", **body}).status_code, 422)

    def test_logged_only_when_asked_and_enabled(self) -> None:
        with mock.patch.object(main.settings, "answer_log_enabled", True):
            self.post(market="SE")
            self.assertEqual(len(self.queued), 1)
            self.post(market="SE", log=False)
            self.assertEqual(len(self.queued), 1)
        with mock.patch.object(main.settings, "answer_log_enabled", False):
            self.post(market="SE")
            self.assertEqual(len(self.queued), 1)

    def test_markets_endpoint(self) -> None:
        self.assertEqual(self.client.get("/markets").json(), {"markets": MARKETS})


class FakeSession:
    def __init__(self, fail_first_with: str | None = None):
        self.calls: list = []
        self.fail = fail_first_with
        self.rolled_back = False

    async def execute(self, statement, params=None):
        self.calls.append((str(statement), params))
        if self.fail:
            code, self.fail = self.fail, None
            orig = mock.Mock(sqlstate=code)
            raise ProgrammingError("stmt", {}, orig)
        result = mock.Mock()
        result.mappings.return_value.all.return_value = []
        return result

    async def rollback(self):
        self.rolled_back = True


@unittest.skipUnless(DEPS, "needs the query service's dependencies")
class SearchLogTests(unittest.TestCase):
    def run_record(self, passages, session):
        @asynccontextmanager
        async def scope():
            yield session

        req = main.QueryRequest(question="Hur mycket är milersättningen?", market="SE")
        with mock.patch.object(main, "session_scope", scope), mock.patch.object(main, "_log_retry_at", 0.0):
            asyncio.run(main._record_search(req, passages))

    def test_a_search_row_is_anonymous_and_marked_claude(self) -> None:
        session = FakeSession()
        self.run_record(main._passages(ROWS, SE_ONLY), session)
        sql, params = session.calls[0]
        self.assertIn("'claude'", sql)
        self.assertEqual(params["coverage"], "searched")
        self.assertEqual(params["market"], "SE")
        self.assertEqual([s["filename"] for s in json.loads(params["sources"])], ["handbok-se.pdf", "group.pdf"])
        self.assertEqual(set(params), {"id", "question", "lang", "market", "sources", "coverage"})

    def test_no_passages_is_no_hits(self) -> None:
        session = FakeSession()
        self.run_record([], session)
        self.assertEqual(session.calls[0][1]["coverage"], "no_hits")

    def test_before_migration_07_it_is_skipped_quietly(self) -> None:
        self.run_record([], FakeSession(fail_first_with="42703"))  # must not raise

    def test_insights_falls_back_before_migration_07(self) -> None:
        session = FakeSession(fail_first_with="42703")
        asyncio.run(main._insights_rows(session, "", {"days": 30, "cap": 10}))
        self.assertTrue(session.rolled_back)
        self.assertIn("channel AS channel", session.calls[0][0])
        self.assertIn("'web' AS channel", session.calls[1][0])


@unittest.skipUnless(DEPS, "needs the query service's dependencies")
class InsightsChannelTests(unittest.TestCase):
    def test_channels_and_counts(self) -> None:
        rows = [
            {"question": "Milersättning?", "market": "SE", "coverage": "searched", "channel": "claude", "created_at": "2"},
            {"question": "milersättning", "market": "SE", "coverage": "answered", "channel": "web", "created_at": "1",
             "answer": "25 kr per mil."},
            {"question": "Friskvård?", "market": None, "coverage": "no_hits", "channel": "claude", "created_at": "3"},
        ]
        summary = answer_log.summarize(rows)
        self.assertEqual((summary["searched"], summary["claude"], summary["no_hits"]), (1, 2, 1))
        groups = {g["question"].lower().rstrip("?"): g for g in answer_log.group_questions(rows, attention_only=False)}
        self.assertEqual(groups["milersättning"]["channels"], ["claude", "web"])
        self.assertEqual(groups["milersättning"]["answer"], "25 kr per mil.")
        self.assertFalse(groups["milersättning"]["needs_attention"])
        self.assertTrue(groups["friskvård"]["needs_attention"])


if __name__ == "__main__":
    unittest.main()
