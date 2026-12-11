"""Market movers tool — daily top gainers and losers (US market) from the data API."""

from __future__ import annotations

import json
from ai_engine.agent.tool import BaseTool, ExecutionContext, ToolResult, ToolSpec

OUTAGE_MESSAGE = (
    "Market movers could not be loaded right now (data provider unavailable); "
    "this does not mean there are no movers today."
)


def _is_outage(exc: Exception) -> bool:
    from ai_engine.tradingagents.datasources.info_service_client import _is_outage as is_outage
    return is_outage(exc)

_SPEC = ToolSpec(
    name="get_daily_market_movers",
    version="1.0",
    description=(
        "Get today's top gainers and top losers in the US market. "
        "Returns two lists: biggest percentage gainers and biggest percentage losers. "
        "Use when the user asks about top gainers, top losers, best/worst performers today, "
        "or daily market movers. Optional 'count' (default 8) limits how many per list (1–100)."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "count": {
                "type": "integer",
                "description": "Number of gainers and losers to return (each). Default 8, max 100.",
                "default": 8,
            },
        },
        "required": [],
    },
    tags=["market", "gainers", "losers", "screener"],
)


class MarketMoversTool(BaseTool):
    spec = _SPEC

    def execute(self, ctx: ExecutionContext, *, count: int = 8, **_) -> ToolResult:
        try:
            from ai_engine.tradingagents.datasources.info_service_client import (
                get_market_movers,
                is_configured,
            )
            if not is_configured():
                return ToolResult(
                    ok=False,
                    error={
                        "code": "CONFIG",
                        "message": "INFO_SERVICE_URL must be set. Agents work only with the backend.",
                    },
                )
            count = max(1, min(100, count))
            try:
                data = get_market_movers(count=count)
            except Exception as exc:
                # The backend answers 503 when Yahoo is down (T-282). Say so plainly, or
                # the model tells the user "no movers today" when we just couldn't look.
                if _is_outage(exc):
                    return ToolResult(ok=False, error={"code": "PROVIDER_UNAVAILABLE", "message": OUTAGE_MESSAGE})
                raise
            return ToolResult(ok=True, data=json.dumps(data, default=str))
        except ValueError as e:
            return ToolResult(ok=False, error={"code": "CONFIG", "message": str(e)})
        except Exception as exc:
            return ToolResult(ok=False, error={"code": "TOOL_ERROR", "message": str(exc)})
