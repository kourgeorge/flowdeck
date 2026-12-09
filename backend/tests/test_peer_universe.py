"""Peer universe loading and per-peer fetch failures in get_peer_comparables.

The loader test runs against the real file on purpose: the other valuation
tests patch _load_stocks_universe, which is how a broken path went unseen.
"""

import json

import requests

from ai_engine.tradingagents.agents.utils.valuation import peers


def _fundamentals(pe, name):
    return {
        "fundamentals": {
            "ForwardPE": pe,
            "EVToEBITDA": 25.0,
            "PriceToSalesRatioTTM": 15.0,
            "QuarterlyRevenueGrowthYOY": 0.15,
            "OperatingMarginTTM": 0.60,
        },
        "company_info": {"name": name, "sector": "Technology", "industry": "Semiconductors"},
    }


def _http_error(status):
    response = requests.Response()
    response.status_code = status
    return requests.HTTPError(f"{status} Server Error", response=response)


def test_real_stocks_universe_loads_without_patching():
    assert peers._STOCKS_JSON_PATH.exists()
    universe = peers._load_stocks_universe()
    assert universe
    assert "AAPL" in {str(item.get("ticker", "")).upper() for item in universe if isinstance(item, dict)}


def test_missing_stocks_file_reports_universe_unavailable(monkeypatch, tmp_path):
    monkeypatch.setattr(peers, "_STOCKS_JSON_PATH", tmp_path / "missing" / "stocks.json")
    assert peers._load_stocks_universe() == []

    monkeypatch.setattr(peers, "require_info_service", lambda: None)
    monkeypatch.setattr(
        peers,
        "get_fundamentals_via_service",
        lambda ticker: json.dumps(_fundamentals(38.5, "NVIDIA CORP")),
    )
    result = json.loads(peers.get_peer_comparables.invoke({"ticker": "NVDA"}))
    note = result["selection_context"]["note"].lower()
    assert "peer universe unavailable" in note
    assert "limited" not in note
    assert result["peers"] == []


def _run_with_failing_candidate(monkeypatch, failing_ticker, status):
    universe = [
        {"ticker": ticker, "name": ticker, "sector": "Technology", "industry": "Semiconductors"}
        for ticker in ("NVDA", "AMD", failing_ticker, "QCOM")
    ]
    ok = {
        "NVDA": _fundamentals(38.5, "NVIDIA CORP"),
        "AMD": _fundamentals(30.0, "ADVANCED MICRO DEVICES"),
        "QCOM": _fundamentals(32.0, "QUALCOMM INC"),
    }

    def fake_fundamentals(ticker):
        if ticker == failing_ticker:
            raise _http_error(status)
        return json.dumps(ok[ticker])

    monkeypatch.setattr(peers, "_load_stocks_universe", lambda: universe)
    monkeypatch.setattr(peers, "require_info_service", lambda: None)
    monkeypatch.setattr(peers, "get_fundamentals_via_service", fake_fundamentals)
    return json.loads(peers.get_peer_comparables.invoke({"ticker": "NVDA"}))


def test_peer_outage_503_skips_only_that_peer(monkeypatch):
    result = _run_with_failing_candidate(monkeypatch, "AVGO", 503)
    assert sorted(peer["ticker"] for peer in result["peers"]) == ["AMD", "QCOM"]
    assert result["selection_context"]["skipped_peer_count"] == 1
    assert "data outage" in result["selection_context"]["note"]


def test_delisted_peer_404_skips_only_that_peer(monkeypatch):
    result = _run_with_failing_candidate(monkeypatch, "XLNX", 404)
    assert sorted(peer["ticker"] for peer in result["peers"]) == ["AMD", "QCOM"]
    assert result["selection_context"]["skipped_peer_count"] == 1


def test_target_fundamentals_failure_still_raises(monkeypatch):
    def fail(ticker):
        raise _http_error(503)

    monkeypatch.setattr(peers, "_load_stocks_universe", lambda: [])
    monkeypatch.setattr(peers, "require_info_service", lambda: None)
    monkeypatch.setattr(peers, "get_fundamentals_via_service", fail)
    try:
        peers.get_peer_comparables.invoke({"ticker": "NVDA"})
    except requests.HTTPError:
        return
    raise AssertionError("target fundamentals failure must not be swallowed")
