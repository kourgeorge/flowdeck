"""web_search (DuckDuckGo) in Stock Deep Research: works with duckduckgo-search 8
(which only ships the sync DDGS class) and tells the researcher plainly when
search fails, so reports are not silently written from model memory."""

import asyncio
import builtins
import sys
import types

from ai_engine.stock_deep_research import tools as sdr_tools


def _install_fake_ddgs(monkeypatch, text_impl):
    calls = []

    class FakeDDGS:
        def text(self, query, max_results=5):
            calls.append((query, max_results))
            return text_impl(query, max_results)

    module = types.ModuleType("duckduckgo_search")
    module.DDGS = FakeDDGS
    monkeypatch.setitem(sys.modules, "duckduckgo_search", module)
    return calls


def _run(query, **kwargs):
    return asyncio.run(sdr_tools.web_search.ainvoke({"query": query, **kwargs}))


def test_results_are_formatted(monkeypatch):
    calls = _install_fake_ddgs(
        monkeypatch,
        lambda q, n: [
            {"title": "Amazon Q3", "body": "AWS grew 20%", "href": "https://a.example"},
            {"title": "Second", "body": "More text", "href": "https://b.example"},
        ],
    )
    out = _run("amazon aws", max_results=3)
    assert calls == [("amazon aws", 3)]
    assert "--- Result 1: Amazon Q3 ---" in out
    assert "URL: https://a.example" in out
    assert "AWS grew 20%" in out
    assert "--- Result 2: Second ---" in out


def test_search_error_gives_failed_note(monkeypatch):
    def boom(q, n):
        raise RuntimeError("202 Ratelimit")

    _install_fake_ddgs(monkeypatch, boom)
    out = _run("amazon")
    assert out.startswith("Web search failed: ")
    assert "202 Ratelimit" in out
    assert "do not invent web findings" in out


def test_empty_results_give_no_web_results(monkeypatch):
    _install_fake_ddgs(monkeypatch, lambda q, n: [])
    out = _run("amazon")
    assert out.startswith("No web results")
    assert "Web search is not available" not in out


def test_missing_package_gives_install_message(monkeypatch):
    monkeypatch.delitem(sys.modules, "duckduckgo_search", raising=False)
    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "duckduckgo_search" or name.startswith("duckduckgo_search."):
            raise ModuleNotFoundError("No module named 'duckduckgo_search'", name="duckduckgo_search")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    out = _run("amazon")
    assert "Web search is not available: install duckduckgo-search" in out


def test_package_without_ddgs_is_a_failure_not_install_message(monkeypatch):
    # The original bug: the package is installed but the expected class is
    # missing. That must not claim the package needs installing.
    monkeypatch.setitem(sys.modules, "duckduckgo_search", types.ModuleType("duckduckgo_search"))
    out = _run("amazon")
    assert "Web search is not available" not in out
    assert out.startswith("Web search failed: ")
