"""Both runners must save the same valuation_report metadata.

analysis_service and the standalone runner each listed the valuation fields by hand,
so a new field could be saved by one path and not the other. Both now read
VALUATION_REPORT_FIELDS through valuation_extra.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from services import analysis_service
from services.analysis_report_helpers import VALUATION_REPORT_FIELDS, valuation_extra

from tests.test_analysis_capacity import COMPLETE_REPORTS, runtime  # noqa: F401 (fixture)
from tests.test_standalone_event_baseline import _MARKET_CHUNK, _run_standalone

# Differ per run by design (run date, clock, configured models), not by runner logic.
_PER_RUN_KEYS = {"analysis_date", "generated_at", "models_used"}

# One distinct, non-None value per field so a dropped or swapped field shows up.
_VALUES = {field: f"value-{field}" for field in VALUATION_REPORT_FIELDS}

_VALUATION_CHUNK = {"valuation_report": "Fair value 120 vs price 100.", **_VALUES}


def test_valuation_extra_returns_every_field_for_valuation_report():
    assert len(VALUATION_REPORT_FIELDS) == 12
    assert len(set(VALUATION_REPORT_FIELDS)) == 12
    assert valuation_extra(_VALUATION_CHUNK, "valuation_report") == _VALUES


def test_valuation_extra_passes_missing_fields_as_none():
    assert valuation_extra({}, "valuation_report") == {f: None for f in VALUATION_REPORT_FIELDS}


def test_valuation_extra_is_empty_for_other_reports():
    for key in ("market_report", "fundamentals_report", "trader_investment_plan"):
        assert valuation_extra(_VALUATION_CHUNK, key) == {}


def _web_save(rt, monkeypatch, chunk):
    saved = {}
    real_save = analysis_service.save_report

    def capture(run_id, key, content=None, metadata=None, **kw):
        saved[key] = metadata
        return real_save(run_id, key, content=content, metadata=metadata, **kw)

    monkeypatch.setattr(analysis_service, "save_report", capture)
    others = {k: v for k, v in COMPLETE_REPORTS.items() if k != "valuation_report"}
    rt.streams["VALU"] = lambda: iter([dict(chunk), others])
    rt.start("VALU")
    rt.executor.shutdown(wait=True)
    return saved


def _comparable(meta):
    return {k: v for k, v in meta.items() if k not in _PER_RUN_KEYS}


def test_valuation_metadata_saved_the_same_by_both_runners(runtime, monkeypatch, tmp_path):  # noqa: F811
    # Market chunk also carries stray valuation-named keys: they must not leak into a
    # non-valuation report from either runner.
    market_chunk = {**_MARKET_CHUNK, **_VALUES}
    web = _web_save(runtime, monkeypatch, {**_VALUATION_CHUNK, "market_report": "Market view"})
    sa_saved, _, _ = _run_standalone(
        monkeypatch, tmp_path, event_summary=RuntimeError("n/a"), chunks=[
            market_chunk,
            dict(_VALUATION_CHUNK),
            # The standalone runner fails a run without a trader report.
            {"trader_investment_plan": "Trader plan", "trader_recommendation": "HOLD"},
        ],
    )
    standalone = sa_saved["valuation_report"][2]
    web_val = web["valuation_report"]

    for field, value in _VALUES.items():
        assert web_val[field] == value
        assert standalone[field] == value
    assert _comparable(web_val) == _comparable(standalone)

    for meta in (web["market_report"], sa_saved["market_report"][2]):
        assert not set(VALUATION_REPORT_FIELDS) & set(meta)
