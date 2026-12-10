"""
Insider trading tools:
  - InsiderTransactionsTool — recent insider buy/sell transactions

No insider-sentiment tool: there is no data source for it, so offering it to
the LLM only wasted a tool call on an error.
"""

from __future__ import annotations

import datetime

from ai_engine.agent.tool import BaseTool, ExecutionContext, ToolResult, ToolSpec

INSIDER_OUTAGE_TEXT = (
    "Insider transactions could not be loaded right now (data provider unavailable). "
    "This does not mean there was no insider activity; do not draw conclusions about "
    "insider buying or selling from this."
)

# ---------------------------------------------------------------------------
# InsiderTransactionsTool
# ---------------------------------------------------------------------------

_INSIDER_TX_SPEC = ToolSpec(
    name="get_insider_transactions",
    version="1.0",
    description=(
        "Get recent insider trading transactions for a ticker: who bought or sold, "
        "how many shares, at what price, and their role (CEO, CFO, Director, etc.). "
        "Use when the user asks about insider activity, insider buying/selling, or management confidence."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "ticker": {"type": "string", "description": "Stock ticker symbol, e.g. AAPL, MSFT, TSLA"}
        },
        "required": ["ticker"],
    },
    tags=["insider", "transactions"],
)


class InsiderTransactionsTool(BaseTool):
    spec = _INSIDER_TX_SPEC

    def execute(self, ctx: ExecutionContext, *, ticker: str, **_) -> ToolResult:
        try:
            from ai_engine.tradingagents.agents.utils.news_data_tools import get_insider_transactions
            today = datetime.date.today().isoformat()
            data = get_insider_transactions.invoke({"ticker": ticker.upper(), "curr_date": today})
            return ToolResult(ok=True, data=data)
        except Exception as exc:
            from ai_engine.tradingagents.datasources.info_service_client import _is_outage

            # The backend answers 503 when Yahoo is down (T-264); a raw "503 Server Error"
            # message gave the model nothing to say, so name it as a temporary outage.
            if _is_outage(exc):
                return ToolResult(ok=False, error={"code": "DATA_UNAVAILABLE", "message": INSIDER_OUTAGE_TEXT})
            return ToolResult(ok=False, error={"code": "TOOL_ERROR", "message": str(exc)})
