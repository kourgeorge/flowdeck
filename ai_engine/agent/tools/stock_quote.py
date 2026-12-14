"""TickerQuoteTool — get real-time ticker quote for a ticker symbol."""

from __future__ import annotations

from ai_engine.agent.tool import BaseTool, ExecutionContext, ToolResult, ToolSpec

_SPEC = ToolSpec(
    name="get_ticker_quote",
    version="1.0",
    description=(
        "Get the real-time ticker quote for a ticker: current price, daily change ($), "
        "daily change (%), bid/ask, day high/low, 52-week range, volume, and market status. "
        "Use when the user asks for the current price, today's performance, or live market data."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "symbol": {
                "type": "string",
                "description": "Stock ticker symbol, e.g. AAPL, MSFT, TSLA",
            }
        },
        "required": ["symbol"],
    },
    tags=["market", "price", "realtime"],
)


class StockQuoteTool(BaseTool):
    spec = _SPEC

    def execute(self, ctx: ExecutionContext, *, symbol: str, **_) -> ToolResult:
        from ai_engine.tradingagents.agents.utils.core_stock_tools import (
            QUOTE_OUTAGE_TEXT,
            fetch_ticker_quote,
        )
        from ai_engine.tradingagents.datasources.info_service_client import (
            QuoteUnavailable,
            require_info_service,
        )

        try:
            require_info_service()
            data = fetch_ticker_quote(symbol.upper())
            return ToolResult(ok=True, data=data)
        except QuoteUnavailable:
            # A quote outage reported as ok=True made chat say the ticker has no quote,
            # and the skills' "unavailable" branches never ran.
            return ToolResult(ok=False, error={"code": "DATA_UNAVAILABLE", "message": QUOTE_OUTAGE_TEXT})
        except Exception as exc:
            return ToolResult(ok=False, error={"code": "TOOL_ERROR", "message": str(exc)})


