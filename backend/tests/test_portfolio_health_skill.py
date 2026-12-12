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
    def __init__(self):
        self.latest_calls: list[str] = []
        self.report_calls: list[int] = []

    def get_latest_execution_for_ticker(self, ticker):
        self.latest_calls.append(ticker)
        return LATEST.get(ticker)

    def get_reports_with_scores(self, run_id, execution_type="ticker"):
        self.report_calls.append(run_id)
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


def _run(monkeypatch, gw=None):
    gw = gw or FakeGateway()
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
    _, sections = _run(monkeypatch)
    assert "**AI Rec:** BUY (80% confidence)" in sections["AAPL"]
    # get_platform_reports reads the same run through the same helper and writes the
    # call the old line finder missed.
    text = PlatformReportsTool().execute(ExecutionContext(), ticker="aapl").to_str()
    assert "Recommendation: **BUY** (80% confidence)" in text


def test_one_reports_lookup_per_ticker(monkeypatch):
    # The skill used to call get_platform_reports per ticker and then look the same
    # run up again for the AI Rec line: two lookups per stock, one result unread.
    gw = FakeGateway()
    result, _ = _run(monkeypatch, gw)
    assert gw.latest_calls == ["AAPL", "MSFT", "NULLREC"]
    assert gw.report_calls == [1, 3]  # MSFT has no run, so no reports fetch
    assert [s.tool_name for s in result.steps] == [
        "get_user_subscriptions", "get_ticker_quote", "get_ticker_quote", "get_ticker_quote",
    ]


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
