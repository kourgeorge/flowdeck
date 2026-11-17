import json

from ai_engine.tradingagents.agents.utils.resource_extraction import extract_resources_from_tool

INTERNAL = "http://info-internal:9000/api/v1/news/global?date=2026-11-01"

ERROR_OUTPUTS = [
    f"Error: 500 Server Error for url: {INTERNAL}",
    f"Error in global news lookup: {INTERNAL}",
    f"Error: Failed to retrieve news. Underlying error: 502 Bad Gateway {INTERNAL}. Please retry.",
    f"Request failed: 500 Server Error: Internal Server Error for url: {INTERNAL}",
    json.dumps({"error": f"upstream failed: {INTERNAL}"}),
    {"error": f"upstream failed: {INTERNAL}"},
]


def _urls(resources):
    return [r.get("url") or "" for r in resources]


def test_global_news_error_output_yields_no_internal_url():
    for out in ERROR_OUTPUTS:
        res = extract_resources_from_tool("get_global_news", {}, out)
        assert not any("info-internal" in u for u in _urls(res)), out
        assert not any(u for u in _urls(res)), out


def test_news_and_edgar_error_output_yield_no_url():
    for tool in ("get_news", "get_edgar_filing_content"):
        for out in ERROR_OUTPUTS:
            res = extract_resources_from_tool(tool, {"ticker": "AAPL"}, out)
            assert not any(u for u in _urls(res)), (tool, out)


def test_global_news_text_output_keeps_article_urls():
    text = (
        "### Fed holds rates\n"
        "Source: https://www.reuters.com/markets/fed-holds-rates\n"
        "**2. Oil jumps**\n"
        "Source: https://www.bloomberg.com/news/oil-jumps.\n"
    )
    res = extract_resources_from_tool("get_global_news", {}, text)
    assert _urls(res) == [
        "https://www.reuters.com/markets/fed-holds-rates",
        "https://www.bloomberg.com/news/oil-jumps",
    ]
    assert res[0]["title"] == "Fed holds rates"


def test_global_news_json_output_keeps_article_urls():
    payload = json.dumps({"articles": [
        {"title": "A", "link": "https://example.com/a"},
        {"title": "B", "url": "https://example.com/b"},
    ]})
    res = extract_resources_from_tool("get_global_news", {}, payload)
    assert _urls(res) == ["https://example.com/a", "https://example.com/b"]


def test_text_mentioning_error_midway_is_not_treated_as_error():
    text = "Markets shrugged off an error in CPI data.\nSource: https://example.com/cpi\n"
    res = extract_resources_from_tool("get_global_news", {}, text)
    assert _urls(res) == ["https://example.com/cpi"]
