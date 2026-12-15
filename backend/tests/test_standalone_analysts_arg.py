"""The standalone runner's --analysts must only accept real analyst names.

Its old default included "news", which is not an analyst: graph setup crashed after
record_analysis_run had already saved a run row that never got any reports.
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import database
import run_analysis_standalone as standalone
from utils.dates import today_utc_iso
from config import ALL_ANALYSTS
from services import token_service


class _StopAfterGraph(Exception):
    pass


def _setup(monkeypatch, tmp_path, extra_args):
    calls = {"record": 0, "analysts": None}

    class FakeSession:
        def close(self):
            pass

    def record(uid, ticker, db):
        calls["record"] += 1
        return 77

    def fake_graph(*, selected_analysts, config, **kwargs):
        calls["analysts"] = selected_analysts
        raise _StopAfterGraph()

    monkeypatch.setattr(sys, "argv", [
        "run_analysis_standalone.py", "--ticker", "xyz", "--analysis-date", today_utc_iso(),
        "--info-service-url", "http://127.0.0.1:1", "--results-dir", str(tmp_path),
        *extra_args,
    ])
    monkeypatch.setattr(standalone, "init_db", lambda: None)
    monkeypatch.setattr(standalone, "_ensure_data_gateway", lambda: None)
    monkeypatch.setattr(database, "SessionLocal", FakeSession)
    monkeypatch.setattr(token_service, "get_system_user_id", lambda db: 1)
    monkeypatch.setattr(token_service, "record_analysis_run", record)
    monkeypatch.setattr(standalone, "get_config_from_env", lambda overrides: {})
    monkeypatch.setattr(standalone, "TradingAgentsGraph", fake_graph)
    return calls


def test_unknown_analyst_rejected_before_run_is_recorded(monkeypatch, tmp_path, capsys):
    calls = _setup(monkeypatch, tmp_path, ["--analysts", "market,news"])

    with pytest.raises(SystemExit) as exc:
        standalone.main()

    assert exc.value.code != 0
    assert calls["record"] == 0
    err = capsys.readouterr().err
    assert "news" in err
    for name in ALL_ANALYSTS:
        assert name in err


def test_default_runs_all_analysts(monkeypatch, tmp_path):
    calls = _setup(monkeypatch, tmp_path, [])

    with pytest.raises(_StopAfterGraph):
        standalone.main()

    assert calls["analysts"] == list(ALL_ANALYSTS)
