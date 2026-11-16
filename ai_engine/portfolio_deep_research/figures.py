"""
Build figure data and payload for portfolio report HTML (Vega-Lite).
Uses watchlist fetch_figure_data when backend is on path, or INFO_SERVICE_URL HTTP.
"""

from __future__ import annotations

import os
from typing import Any, Dict, List, Optional

import urllib.request
import urllib.parse
import json

from ai_engine.report_meta import RECOMMENDATION_SOURCE_ORDER, pick_recommendation_meta


def _fetch_via_http(base_url: str, path: str, params: Optional[Dict[str, str]] = None) -> Any:
    url = f"{base_url.rstrip('/')}/{path.lstrip('/')}"
    if params:
        url += "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url)
    with urllib.request.urlopen(req, timeout=30) as resp:
        ct = resp.headers.get("Content-Type", "")
        body = resp.read().decode()
        if "application/json" in ct:
            return json.loads(body)
        return body


def fetch_figure_data_via_http(tickers: List[str], base_url: str) -> Dict[str, Dict[str, Any]]:
    """Fetch historical and financial_charts per ticker via INFO_SERVICE_URL."""
    result: Dict[str, Dict[str, Any]] = {}
    for ticker in tickers:
        t = ticker.upper()
        result[t] = {}
        try:
            hist = _fetch_via_http(base_url, f"/api/data/historical/{t}", {"period": "6mo", "interval": "1d"})
            if isinstance(hist, dict):
                result[t]["historical"] = hist
            else:
                result[t]["historical"] = {"ticker": t, "data": [], "error": "unexpected response"}
        except Exception as e:
            result[t]["historical"] = {"ticker": t, "data": [], "count": 0, "error": str(e)}
        try:
            fc = _fetch_via_http(base_url, f"/api/data/financial-charts/{t}", {"freq": "annual"})
            if isinstance(fc, dict):
                result[t]["financial_charts"] = fc
            else:
                result[t]["financial_charts"] = {"ticker": t, "error": "unexpected response"}
        except Exception as e:
            result[t]["financial_charts"] = {"ticker": t, "error": str(e)}
    return result


_RETURN_FIELDS = ("expected_return_pct", "bear_case_return_pct", "bull_case_return_pct")


def _has_returns(meta: Any) -> bool:
    return isinstance(meta, dict) and any(meta.get(f) is not None for f in _RETURN_FIELDS)


def _pick_returns_meta(reports: Dict[str, Any], rec_key: Optional[str]) -> Dict[str, Any]:
    """Metadata to read the expected/bear/bull returns from, taken as one block.

    The returns must come from the report that made the recommendation, otherwise one
    figure row can show investment_plan's HOLD next to an old final_trade_decision's
    BUY-sized upside. Only when that report has no return figures at all (or no report
    made a call) do we fall back to the first report, in the same source order, that
    has any; all three fields still come from that one report, never mixed.
    """
    if rec_key and _has_returns(reports.get(rec_key)):
        return reports[rec_key]
    for key in RECOMMENDATION_SOURCE_ORDER:
        if _has_returns(reports.get(key)):
            return reports[key]
    return {}


def build_figure_data_and_payload(
    tickers: List[str],
    existing_reports: Dict[str, Dict[str, Any]],
    config: Optional[Dict[str, Any]] = None,
) -> tuple[Dict[str, Dict[str, Any]], Dict[str, Any]]:
    """
    Build figure_data (by_ticker: historical, financial_charts) and payload (entries for vega_specs).
    Uses watchlist fetch_figure_data when backend is on path, else INFO_SERVICE_URL HTTP.
    """
    config = config or {}
    conf = config.get("configurable") or {}
    info_url = conf.get("info_service_url") or os.environ.get("INFO_SERVICE_URL", "").strip().rstrip("/")
    figure_data: Dict[str, Dict[str, Any]] = {}

    if info_url:
        figure_data = fetch_figure_data_via_http(tickers, info_url)
    else:
        # Platform (INFO_SERVICE_URL) required; no yfinance fallback
        for t in tickers:
            figure_data[t.upper()] = {}

    entries: List[Dict[str, Any]] = []
    for ticker in tickers:
        t = ticker.upper()
        entry: Dict[str, Any] = {
            "ticker": t,
            "name": t,
            "report_date": None,
            "recommendation": "—",
            "confidence": None,
            "key_takeaways": [],
            "score": None,
            "score_label": None,
            "expected_return_pct": None,
            "bear_case_return_pct": None,
            "bull_case_return_pct": None,
            "quote": {"current_price": None, "daily_change_percent": None},
        }
        rep = existing_reports.get(t) or {}
        reports = rep.get("reports") or {}
        if isinstance(reports, dict):
            rec_key, rec_meta = pick_recommendation_meta(reports)
            if rec_meta:
                entry["recommendation"] = rec_meta["recommendation"]
            returns_meta = _pick_returns_meta(reports, rec_key)
            for field in _RETURN_FIELDS:
                entry[field] = returns_meta.get(field)
        entries.append(entry)

    payload = {"user": {}, "tickers": tickers, "entries": entries}
    return figure_data, payload
