"""When the debate ends, all four debate agents must be marked completed in both runners.

The web runner set Neutral Researcher in_progress at debate start but only marked Bull,
Bear and Research Manager completed on judge_decision, so through the whole Trader phase
the loading view showed Neutral as pending and get_analysis_status reported it as the
current agent. The standalone runner never set Neutral in_progress at debate start.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import run_analysis_standalone as standalone

from tests.test_analysis_capacity import COMPLETE_REPORTS, runtime  # noqa: F401 (fixture)
from tests.test_standalone_event_baseline import _MARKET_CHUNK, _run_standalone

_DEBATE_AGENTS = ("Bull Researcher", "Bear Researcher", "Neutral Researcher", "Research Manager")
_JUDGE_CHUNK = {"investment_debate_state": {"judge_decision": "Go long"}}
_ANALYST_CHUNK = {k: v for k, v in COMPLETE_REPORTS.items() if k != "trader_investment_plan"}


def _assert_trader_phase(agent_statuses):
    for name in _DEBATE_AGENTS:
        assert agent_statuses[name] == "completed", name
    assert agent_statuses["Trader"] == "in_progress"


def test_web_runner_marks_all_debate_agents_completed(runtime):  # noqa: F811
    seen = {}
    run = {}

    def stream():
        yield dict(_ANALYST_CHUNK)
        debate_start = runtime.service.get_analysis_status(run["id"])
        seen["debate_start"] = dict(debate_start["agent_statuses"])
        yield dict(_JUDGE_CHUNK)
        # Runs once the runner has handled the judge chunk, i.e. during the Trader phase.
        seen["trader_phase"] = runtime.service.get_analysis_status(run["id"])
        yield {"trader_investment_plan": "Trader plan"}

    runtime.streams["DEBT"] = stream
    original_start = runtime.service.start_analysis

    def start(ticker, date, run_id, **kw):
        run["id"] = run_id
        return original_start(ticker, date, run_id, **kw)

    runtime.service.start_analysis = start
    runtime.start("DEBT")
    runtime.executor.shutdown(wait=True)

    for name in _DEBATE_AGENTS:
        assert seen["debate_start"][name] == "in_progress", name
    status = seen["trader_phase"]
    # The runner stores no current_agent, so the status API picks the first in_progress
    # agent in pipeline order; a stuck Neutral Researcher won that over the Trader.
    assert status.get("current_agent") == "Trader"
    assert status["current_agents"] == ["Trader"]
    _assert_trader_phase(status["agent_statuses"])


def test_standalone_runner_marks_all_debate_agents_completed(monkeypatch, tmp_path):
    progress = []
    real_emit = standalone.emit

    def capture(line):
        if line.get("type") == "progress" and not line["data"].get("heartbeat"):
            progress.append(dict(line["data"]["agent_statuses"]))
        return real_emit(line)

    monkeypatch.setattr(standalone, "emit", capture)
    chunks = [_MARKET_CHUNK, dict(_JUDGE_CHUNK), {"trader_investment_plan": "Trader plan"}]
    _run_standalone(monkeypatch, tmp_path, event_summary=RuntimeError("n/a"), chunks=chunks)

    after_market, after_judge = progress[0], progress[1]
    for name in _DEBATE_AGENTS:
        assert after_market[name] == "in_progress", name
    _assert_trader_phase(after_judge)
