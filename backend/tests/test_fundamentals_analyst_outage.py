"""Yahoo down must not drop the Fundamentals Analyst from a paid run (T-303).

With the gateway raising FundamentalsProviderUnavailable, _has_fundamental_data
returned False and the analysis ran as if the company had no fundamentals.
"""

from __future__ import annotations

import data_layer
from data_layer.vendors.y_finance import FundamentalsProviderUnavailable
from services import analysis_service


class _Gateway:
    def __init__(self, result=None, exc=None):
        self._result = result
        self._exc = exc

    def get_fundamentals(self, ticker):
        if self._exc is not None:
            raise self._exc
        return self._result


def _use(monkeypatch, gateway):
    monkeypatch.setattr(data_layer, "get_data_gateway", lambda: gateway)


def test_keeps_analyst_when_yahoo_unavailable(monkeypatch):
    _use(monkeypatch, _Gateway(exc=FundamentalsProviderUnavailable("Yahoo down")))
    assert analysis_service._has_fundamental_data("AAPL") is True


def test_keeps_analyst_on_generic_error(monkeypatch):
    _use(monkeypatch, _Gateway(exc=RuntimeError("boom")))
    assert analysis_service._has_fundamental_data("AAPL") is True


def test_keeps_analyst_when_gateway_itself_fails(monkeypatch):
    def boom():
        raise RuntimeError("gateway not initialised")
    monkeypatch.setattr(data_layer, "get_data_gateway", boom)
    assert analysis_service._has_fundamental_data("AAPL") is True


def test_true_for_real_fundamentals(monkeypatch):
    _use(monkeypatch, _Gateway({"fundamentals": {"MarketCapitalization": 3.5e12, "Sector": "Technology"}}))
    assert analysis_service._has_fundamental_data("AAPL") is True


def test_false_when_yahoo_has_nothing(monkeypatch):
    _use(monkeypatch, _Gateway({"fundamentals": {}}))
    assert analysis_service._has_fundamental_data("ZZZZ") is False


def test_false_for_etf_without_meaningful_keys(monkeypatch):
    _use(monkeypatch, _Gateway({"fundamentals": {"Name": "Invesco QQQ Trust", "Exchange": "NMS"}}))
    assert analysis_service._has_fundamental_data("QQQ") is False
