"""The portfolio health skill must show each stock's call from the report data.

It used to search get_platform_reports' text for "Final Trade Decision" /
"AI Recommendation", which that tool never writes (it writes
"Recommendation: **BUY** (80% confidence)"), so no call was ever shown.
"""

from ai_engine.agent.skills import portfolio_health
from ai_engine.agent.tool import ExecutionContext, ToolResult
from ai_engine.agent.tools import platform_reports
from ai_engine.agent.tools.platform_reports import PlatformReportsTool


REPORTS = {
    # run id -> reports_with_scores
    1: {"investment_plan": {"recommendation": "BUY", "confidence": 0.8, "content": "x"}},
    3: {
        "investment_plan": {"recommendation": None, "confidence": 0.6, "content": "x"},
        "market_report": {"score": 3, "summary": "flat"},
    },
}
LATEST = {"AAPL": (1, "2026-12-01"), "NULLREC": (3, "2026-12-01")}  # MSFT: no run


class FakeGateway:
    def get_latest_execution_for_ticker(self, ticker):
        return LATEST.get(ticker)

    def get_reports_with_scores(self, run_id, execution_type="ticker"):
        return REPORTS[run_id]


class FakeTool:
    def __init__(self, text):
        self.text = text

    def execute(self, ctx, **_):
        return ToolResult(ok=True, data=self.text)


class FakeExecutor:
    def __init__(self, registry):
        self.tool_registry = registry

    def run(self, tool, ctx, **kwargs):
        return tool.execute(ctx, **kwargs)


def _run(monkeypatch):
    gw = FakeGateway()
    monkeypatch.setattr(portfolio_health, "backend_gateway", lambda: gw)
    monkeypatch.setattr(platform_reports, "backend_gateway", lambda: gw)
    executor = FakeExecutor({
        "get_user_subscriptions": FakeTool(
            "- **AAPL** — subscribed\n- **MSFT** — subscribed\n- **NULLREC** — subscribed\n"
        ),
        "get_ticker_quote": FakeTool("$100 (+1%)"),
        "get_platform_reports": PlatformReportsTool(),
    })
    result = portfolio_health.PortfolioHealthSkill().run(ExecutionContext(), executor)
    assert result.ok
    sections = {}
    for block in result.data.split("## ")[1:]:
        name, _, body = block.partition("\n")
        sections[name.strip()] = body
    return result, sections


def test_buy_call_and_confidence_shown(monkeypatch):
    result, sections = _run(monkeypatch)
    # The real tool output carries the call the old line finder missed.
    aapl_report = next(s for s in result.steps if s.tool_name == "get_platform_reports")
    assert "Recommendation: **BUY** (80% confidence)" in aapl_report.result.to_str()
    assert "**AI Rec:** BUY (80% confidence)" in sections["AAPL"]


def test_no_report_says_so(monkeypatch):
    _, sections = _run(monkeypatch)
    assert "**AI Rec:** no AI report yet" in sections["MSFT"]
    for call in ("BUY", "SELL", "HOLD"):
        assert call not in sections["MSFT"]


def test_null_recommendation_shows_no_call(monkeypatch):
    _, sections = _run(monkeypatch)
    body = sections["NULLREC"]
    assert "AI Rec:" in body
    for call in ("BUY", "SELL", "HOLD"):
        assert call not in body
