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


def _healthcare_universe(count):
    target = {"ticker": "TGT", "name": "TARGET HEALTH", "sector": "Healthcare", "industry": "Drug Manufacturers"}
    others = [
        {"ticker": f"HC{i:03d}", "name": f"HEALTH CO {i}", "sector": "Healthcare", "industry": "Medical Devices"}
        for i in range(count)
    ]
    return [target] + others


def _healthcare_fundamentals(name):
    payload = _fundamentals(25.0, name)
    payload["company_info"] = {"name": name, "sector": "Healthcare", "industry": "Medical Devices"}
    return payload


def test_peer_fetches_are_capped_and_stop_after_repeated_failures(monkeypatch):
    calls = []

    def fake_fundamentals(ticker, **kwargs):
        calls.append(ticker)
        if ticker == "TGT":
            return json.dumps(_healthcare_fundamentals("TARGET HEALTH"))
        raise requests.Timeout("read timed out")

    monkeypatch.setattr(peers, "_load_stocks_universe", lambda: _healthcare_universe(125))
    monkeypatch.setattr(peers, "require_info_service", lambda: None)
    monkeypatch.setattr(peers, "get_fundamentals_via_service", fake_fundamentals)
    result = json.loads(peers.get_peer_comparables.invoke({"ticker": "TGT"}))

    assert len(calls) <= 1 + peers._MAX_CONSECUTIVE_PEER_FAILURES
    assert result["peers"] == []
    context = result["selection_context"]
    assert context["skipped_peer_count"] == 3
    assert context["peer_search_aborted_on_errors"] is True
    assert "cut short by data errors" in context["note"]
    assert "does not mean no peers exist" in context["note"]


def test_healthy_peer_search_stops_once_enough_peers_are_found(monkeypatch):
    calls = []

    def fake_fundamentals(ticker, **kwargs):
        calls.append(ticker)
        return json.dumps(_healthcare_fundamentals(ticker))

    monkeypatch.setattr(peers, "_load_stocks_universe", lambda: _healthcare_universe(125))
    monkeypatch.setattr(peers, "require_info_service", lambda: None)
    monkeypatch.setattr(peers, "get_fundamentals_via_service", fake_fundamentals)
    result = json.loads(peers.get_peer_comparables.invoke({"ticker": "TGT"}))

    assert len(calls) <= 1 + peers._MAX_PEER_FETCHES
    assert len(result["peers"]) >= 3
    assert result["selection_context"]["peer_search_aborted_on_errors"] is False


def test_peer_fetch_count_is_capped_when_peers_are_unusable(monkeypatch):
    calls = []

    def fake_fundamentals(ticker, **kwargs):
        calls.append(ticker)
        if ticker == "TGT":
            return json.dumps(_healthcare_fundamentals("TARGET HEALTH"))
        # Fetch succeeds but has no usable multiples, so it never counts as a peer.
        return json.dumps({"fundamentals": {}, "company_info": {"name": ticker}})

    monkeypatch.setattr(peers, "_load_stocks_universe", lambda: _healthcare_universe(125))
    monkeypatch.setattr(peers, "require_info_service", lambda: None)
    monkeypatch.setattr(peers, "get_fundamentals_via_service", fake_fundamentals)
    result = json.loads(peers.get_peer_comparables.invoke({"ticker": "TGT"}))

    assert len(calls) == 1 + peers._MAX_PEER_FETCHES
    assert "stopped after checking 20 candidates" in result["selection_context"]["note"]


def test_same_industry_candidates_are_fetched_before_same_sector(monkeypatch):
    universe = [
        {"ticker": "TGT", "name": "TARGET", "sector": "Healthcare", "industry": "Drug Manufacturers"},
        *[
            {"ticker": f"S{i}", "name": f"S{i}", "sector": "Healthcare", "industry": "Medical Devices"}
            for i in range(30)
        ],
        {"ticker": "IND1", "name": "IND1", "sector": "Healthcare", "industry": "Drug Manufacturers"},
    ]
    calls = []

    def fake_fundamentals(ticker, **kwargs):
        calls.append(ticker)
        payload = _healthcare_fundamentals(ticker)
        if ticker in ("TGT", "IND1"):
            payload["company_info"]["industry"] = "Drug Manufacturers"
        return json.dumps(payload)

    monkeypatch.setattr(peers, "_load_stocks_universe", lambda: universe)
    monkeypatch.setattr(peers, "require_info_service", lambda: None)
    monkeypatch.setattr(peers, "get_fundamentals_via_service", fake_fundamentals)
    peers.get_peer_comparables.invoke({"ticker": "TGT"})

    assert calls[:2] == ["TGT", "IND1"]


def test_peer_fetches_use_short_timeout_and_target_keeps_default(monkeypatch):
    from ai_engine.tradingagents.datasources import info_service_client

    timeouts = {}

    def fake_get(session, base_url, path, params=None, timeout=60):
        ticker = path.rsplit("/", 1)[-1]
        timeouts[ticker] = timeout
        return _healthcare_fundamentals(ticker)

    monkeypatch.setattr(info_service_client, "_get", fake_get)
    monkeypatch.setattr(info_service_client, "_get_info_service_base_url", lambda: "http://info.test")
    # Use the real client function, so the timeout reaching the HTTP call is checked.
    monkeypatch.setattr(peers, "get_fundamentals_via_service", info_service_client.get_fundamentals)
    monkeypatch.setattr(peers, "_load_stocks_universe", lambda: _healthcare_universe(5))
    monkeypatch.setattr(peers, "require_info_service", lambda: None)
    peers.get_peer_comparables.invoke({"ticker": "TGT"})

    assert timeouts.pop("TGT") == 90
    assert timeouts
    assert set(timeouts.values()) == {15}
    # Outside the peer search the default stays 90 s.
    info_service_client.get_fundamentals("ABC")
    assert timeouts["ABC"] == 90
    info_service_client.get_fundamentals("XYZ", timeout=5)
    assert timeouts["XYZ"] == 5
