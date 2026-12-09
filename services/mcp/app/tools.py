"""The one tool: search_documents. Its description carries the answer rules the
web chat's prompt enforces, because here Claude writes the answer."""
from __future__ import annotations

from typing import Any

import mcp_types as types

TOOL_NAME = "search_documents"
MIN_QUERY, MAX_QUERY = 2, 500
DEFAULT_RESULTS, MAX_RESULTS = 6, 10

_DESCRIPTION = """Search Rahmqvist's internal documents - the staff handbook, HR and personnel policies, routines and instructions for employees - and get back the matching passages, each with its file name, page and the countries (markets) it applies to. Use it for any question about Rahmqvist's rules, benefits, policies or routines.

How to answer from the results:
- Always pass `market`: the country the person works in, from the question or the conversation. If you cannot tell and the answer may differ between countries, ask which country first, or search with "all" and give each country's rule separately, naming the country.
- Answer only from the returned passages. Do not fill gaps from general knowledge or other sources, and never stretch a rule to a neighbouring case (a rule for sellers is not a rule for office staff; flexible hours are not working from home).
- A passage limited to some markets applies only there. Where a market-specific passage and a passage for everyone disagree, the market-specific one applies in that market.
- If the passages do not answer the question, say so plainly in your first sentence and suggest asking their manager or HR. Do not explain the topic from general knowledge first.
- Name the document and page for the facts you use.
- Answer in the language of the question, whatever language the documents are in."""


def market_help(markets: list[dict[str, str]]) -> str:
    listed = ", ".join(f"{m['code']} = {m['name']}" for m in markets)
    if listed:
        return f'The country whose rules apply: {listed}, or "all" for every country.'
    return 'Use "all": no countries are set up yet.'


def tool(markets: list[dict[str, str]] | None) -> types.Tool:
    """The tool definition. With the market list, `market` is an enum; without
    it (the list could not be fetched), any two-letter code or "all"."""
    if markets is not None:
        market_schema: dict[str, Any] = {
            "type": "string",
            "enum": [m["code"] for m in markets] + ["all"],
            "description": market_help(markets),
        }
    else:
        market_schema = {
            "type": "string",
            "pattern": "^([A-Z]{2}|all)$",
            "description": 'A two-letter country code such as SE, NO, DK or FI, or "all" for every country.',
        }
    return types.Tool(
        name=TOOL_NAME,
        title="Search Rahmqvist documents",
        description=_DESCRIPTION,
        input_schema={
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "minLength": MIN_QUERY,
                    "maxLength": MAX_QUERY,
                    "description": "What to look for, in the person's own words (any language).",
                },
                "market": market_schema,
                "max_results": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": MAX_RESULTS,
                    "default": DEFAULT_RESULTS,
                    "description": "How many passages to return.",
                },
            },
            "required": ["query", "market"],
            "additionalProperties": False,
        },
        annotations=types.ToolAnnotations(
            title="Search Rahmqvist documents",
            read_only_hint=True,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=False,
        ),
    )


class InvalidArguments(ValueError):
    pass


def parse_arguments(args: dict[str, Any] | None, markets: list[dict[str, str]]) -> tuple[str, str, int]:
    """(query, market, max_results), or InvalidArguments with a message for Claude.
    Unknown arguments are refused, not dropped, as in rsr-mcp-sql."""
    args = dict(args or {})
    unknown = sorted(set(args) - {"query", "market", "max_results"})
    if unknown:
        raise InvalidArguments(f"Unknown argument(s): {', '.join(unknown)}.")
    query = args.get("query")
    if not isinstance(query, str) or not MIN_QUERY <= len(query.strip()) <= MAX_QUERY:
        raise InvalidArguments(f"`query` must be text of {MIN_QUERY}-{MAX_QUERY} characters.")
    market = args.get("market")
    valid = [m["code"] for m in markets] + ["all"]
    if not isinstance(market, str) or market.strip().upper() not in [v.upper() for v in valid]:
        raise InvalidArguments(f"`market` is required. {market_help(markets)}")
    market = "all" if market.strip().lower() == "all" else market.strip().upper()
    n = args.get("max_results", DEFAULT_RESULTS)
    if isinstance(n, bool) or not isinstance(n, int) or not 1 <= n <= MAX_RESULTS:
        raise InvalidArguments(f"`max_results` must be a whole number from 1 to {MAX_RESULTS}.")
    return query.strip(), market, n


def render(result: dict[str, Any]) -> str:
    """The search result as text for Claude: who the rules are for, how to read
    the marks, then the numbered passages."""
    market = result.get("market")
    name = result.get("market_name")
    passages = result.get("passages") or []
    if market == "all":
        head = "Searched the documents for all countries."
    else:
        head = f"Searched the documents for {name or market} ({market}) and those for everyone."
    if not passages:
        return (
            f"{head}\nNothing in Rahmqvist's documents matched. Tell the person the documents do not "
            "cover this, and suggest asking their manager or HR. Do not answer from general knowledge."
        )
    parts = [head]
    if result.get("guidance"):
        parts.append(result["guidance"])
    blocks = []
    for p in passages:
        loc = p.get("filename") or "document"
        if p.get("page_number"):
            loc += f", p. {p['page_number']}"
        if p.get("heading"):
            loc += f" - {p['heading']}"
        applies = p.get("applies_to") or "everyone"
        blocks.append(f"[{p.get('n')}] {loc} - applies to: {applies}\n{p.get('text', '').strip()}")
    parts.append("Passages:\n\n" + "\n\n".join(blocks))
    return "\n\n".join(parts)
