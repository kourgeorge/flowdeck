"""Checks that the copy-paste examples for starting an analysis stay usable.

Since T-420 the server only accepts an analysis_date of today +/- one day, so
a fixed date in an example goes stale within days (SKILL.md's was bumped by
hand three times). The examples leave the date out, meaning today (UTC).
"""

import importlib.util
import json
import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SKILL_MD = REPO_ROOT / "backend" / "SKILL.md"
API_EXAMPLE = REPO_ROOT / "scripts" / "api_example.py"


def _start_request_body() -> dict:
    text = SKILL_MD.read_text(encoding="utf-8")
    blocks = re.findall(r"```[a-z]*\n(.*?)```", text, flags=re.S)
    start_blocks = [b for b in blocks if b.lstrip().startswith("POST /api/analyses/start")]
    assert len(start_blocks) == 1, "expected exactly one POST /api/analyses/start example"
    block = start_blocks[0]
    return json.loads(block[block.index("{"):])


def test_skill_md_start_example_has_no_fixed_date():
    body = _start_request_body()
    assert body["ticker"] == "AAPL"
    assert "analysis_date" not in body


def _load_api_example():
    spec = importlib.util.spec_from_file_location("api_example_under_test", API_EXAMPLE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _FakeResponse:
    status_code = 200
    ok = True
    headers = {"content-type": "application/json"}
    text = "{}"

    def json(self):
        return {"access_token": "t", "user_id": 1, "email": "demo@example.com"}


class _FakeSession:
    def __init__(self):
        self.headers = {}
        self.posts = []

    def get(self, url, **kwargs):
        return _FakeResponse()

    def post(self, url, **kwargs):
        self.posts.append((url, kwargs.get("json")))
        return _FakeResponse()


def _run_main(monkeypatch, argv):
    module = _load_api_example()
    sessions = []

    def make_session():
        s = _FakeSession()
        sessions.append(s)
        return s

    monkeypatch.setattr(module.requests, "Session", make_session)
    module.main(argv)
    return [p for p in sessions[0].posts if p[0].endswith("/api/analyses/start")]


def test_api_example_does_not_start_analysis_without_flag(monkeypatch, capsys):
    starts = _run_main(monkeypatch, [])
    assert starts == []
    assert "Dry run" in capsys.readouterr().out


def test_api_example_starts_analysis_with_flag_and_no_date(monkeypatch):
    starts = _run_main(monkeypatch, ["--start"])
    assert len(starts) == 1
    assert starts[0][1] == {"ticker": "AAPL"}
