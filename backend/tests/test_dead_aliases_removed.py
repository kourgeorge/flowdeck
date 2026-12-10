"""The get_stock_quote / get_stock_data aliases stay removed (T-273).

Nothing called them, and the two in lc_tools called @tool StructuredTool objects
directly, so any caller would have hit "TypeError: 'StructuredTool' object is not
callable". The real tools are get_ticker_quote and get_ticker_data.
"""

from __future__ import annotations

import pytest

from ai_engine.agent import lc_tools
from ai_engine.tradingagents.datasources import info_service_client


@pytest.mark.parametrize("module", [lc_tools, info_service_client])
@pytest.mark.parametrize("name", ["get_stock_quote", "get_stock_data"])
def test_dead_alias_is_gone(module, name):
    assert not hasattr(module, name)


def test_real_tools_still_exist():
    assert hasattr(lc_tools, "get_ticker_quote")
    assert hasattr(lc_tools, "get_ticker_data")
    assert hasattr(info_service_client, "get_ticker_data")
