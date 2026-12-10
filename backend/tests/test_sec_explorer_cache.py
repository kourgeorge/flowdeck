"""
Loaded SEC filings are cached per (ticker, form), shared safely across threads.

The cache used to be one module-wide slot with no lock. Analyses run in up to
5 threads, so they kept evicting each other's filing and re-downloading full
10-Ks from SEC.gov (4 threads, 200000 calls -> 8103 fetches instead of 4), and
a 10-K / 10-Q pair of one company evicted each other too.

get_edgar_full_text is replaced by a counting fake; no network.
"""
import threading
import time
from collections import Counter

import pytest

from ai_engine.tradingagents.agents.utils import sec_explorer_tools as tools


def _text(ticker, form):
    return f"Item 1. Business\n{ticker} {form} filing body.\n"


@pytest.fixture
def fake_fetch(monkeypatch):
    state = {"calls": Counter(), "fail": set(), "delay": 0.0}
    lock = threading.Lock()

    def fake_get_edgar_full_text(ticker, form="10-K"):
        with lock:
            state["calls"][(ticker, form)] += 1
        if state["delay"]:
            time.sleep(state["delay"])
        if (ticker, form) in state["fail"]:
            return {"text": "", "filing": None, "error": "SEC.gov timed out"}
        return {"text": _text(ticker, form), "filing": {"form": form}, "error": None}

    monkeypatch.setattr(tools, "get_edgar_full_text", fake_get_edgar_full_text)
    monkeypatch.setattr(tools, "require_info_service", lambda: None)
    tools._clear_explorer_cache()
    yield state
    # Do not leak cached filings into other test files.
    tools._clear_explorer_cache()


def test_parallel_threads_each_fetch_their_own_ticker_once(fake_fetch):
    tickers = ["AAA", "BBB", "CCC", "DDD"]
    wrong = []
    start = threading.Barrier(len(tickers))

    def worker(ticker):
        start.wait()
        for _ in range(2000):
            explorer = tools._get_explorer(ticker, "10-K")
            if f"{ticker} 10-K" not in explorer.text:
                wrong.append((ticker, explorer.text))

    threads = [threading.Thread(target=worker, args=(t,)) for t in tickers]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert wrong == []
    assert fake_fetch["calls"] == Counter({(t, "10-K"): 1 for t in tickers})


def test_same_filing_requested_at_once_is_downloaded_once(fake_fetch):
    fake_fetch["delay"] = 0.05
    start = threading.Barrier(5)

    def worker():
        start.wait()
        tools._get_explorer("AAA", "10-K")

    threads = [threading.Thread(target=worker) for _ in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert fake_fetch["calls"][("AAA", "10-K")] == 1


def test_10k_and_10q_of_same_ticker_do_not_evict_each_other(fake_fetch):
    for _ in range(50):
        k = tools._get_explorer("AAA", "10-K")
        q = tools._get_explorer("AAA", "10Q")
        assert "AAA 10-K" in k.text
        assert "AAA 10-Q" in q.text
    assert sum(fake_fetch["calls"].values()) == 2


def test_failed_load_is_not_cached(fake_fetch):
    fake_fetch["fail"].add(("AAA", "10-K"))
    for _ in range(3):
        with pytest.raises(tools.FilingUnavailable):
            tools._get_explorer("AAA", "10-K")
    assert fake_fetch["calls"][("AAA", "10-K")] == 3

    fake_fetch["fail"].clear()
    assert "AAA 10-K" in tools._get_explorer("AAA", "10-K").text
    tools._get_explorer("AAA", "10-K")
    assert fake_fetch["calls"][("AAA", "10-K")] == 4


def test_cache_is_bounded_and_drops_least_recently_used(fake_fetch):
    tickers = [f"T{i}" for i in range(tools._CACHE_MAX)]
    for t in tickers:
        tools._get_explorer(t, "10-K")
    tools._get_explorer("T0", "10-K")  # T0 is now most recent; T1 is oldest
    tools._get_explorer("NEW", "10-K")  # evicts T1

    assert len(tools._explorers) == tools._CACHE_MAX
    tools._get_explorer("T0", "10-K")
    assert fake_fetch["calls"][("T0", "10-K")] == 1
    tools._get_explorer("T1", "10-K")
    assert fake_fetch["calls"][("T1", "10-K")] == 2
