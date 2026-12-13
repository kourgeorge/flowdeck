"""LLM pricing: gpt-6.x prices, and unknown models priced as unknown (None), not gpt-4o-mini.

The deployment runs chatgpt/gpt-6.1-sol, which used to fall back to gpt-4o-mini and
made every recorded cost ~16x too low.
"""
import logging

import pytest

from ai_engine import llm_usage
from ai_engine.llm_usage import LLMUsageRecord, add_cost, compute_cost_usd, sum_usage
from ai_engine.tradingagents.agents.analysts.self_contained_analyst import _add_usage
from services.cost_facts import known_cost, model_usage

M = 1_000_000


@pytest.fixture(autouse=True)
def _fresh_warnings(monkeypatch):
    monkeypatch.setattr(llm_usage, "_warned_unknown_models", set())


@pytest.mark.parametrize("model", ["chatgpt/gpt-6.1-sol", "gpt-6.1-sol", "GPT-6.1-SOL"])
def test_gpt_6_1_sol_price(model):
    assert compute_cost_usd(model, M, M) == pytest.approx(12.00)


def test_other_gpt_6_x_prices():
    assert compute_cost_usd("gpt-6.2-sol", M, M) == pytest.approx(12.00)
    assert compute_cost_usd("chatgpt/gpt-6.1-terra", M, M) == pytest.approx(6.00)


def test_existing_prices_unchanged():
    assert compute_cost_usd("gpt-4o", M, M) == pytest.approx(12.50)
    assert compute_cost_usd("gpt-4o-mini", M, M) == pytest.approx(0.75)
    assert compute_cost_usd("azure/gpt-4o-mini-2024-07-18", M, M) == pytest.approx(0.75)
    assert compute_cost_usd("gpt-5.6", M, M) == pytest.approx(24.00)  # alias routes to Sol


def test_unknown_model_is_none_with_one_warning(caplog):
    with caplog.at_level(logging.WARNING, logger="ai_engine.llm_usage"):
        assert compute_cost_usd("acme/brand-new-model", M, M) is None
        assert compute_cost_usd("acme/brand-new-model", 10, 10) is None
    warnings = [r for r in caplog.records if "acme/brand-new-model" in r.getMessage()]
    assert len(warnings) == 1


def test_claude_and_bare_gpt_6_are_unknown():
    # No Claude entry has ever been in the table (it was silently gpt-4o-mini), and the
    # bare "gpt-6" alias is routed by the LiteLLM proxy, so neither can be priced here.
    assert compute_cost_usd("anthropic/claude-3-5-sonnet-20241022", M, M) is None
    assert compute_cost_usd("chatgpt/gpt-6", M, M) is None


def test_sum_with_unknown_call_marks_total_unknown():
    records = [
        LLMUsageRecord(input_tokens=M, output_tokens=M, cost_usd=12.0, model="gpt-6.1-sol"),
        LLMUsageRecord(input_tokens=5, output_tokens=5, cost_usd=None, model="mystery"),
    ]
    total = sum_usage(records)
    assert total["cost_usd"] is None
    assert total["known_cost_usd"] == pytest.approx(12.0)
    assert total["unknown_cost_calls"] == 1
    assert total["per_call"][1]["cost_usd"] is None
    assert total["total_tokens"] == 2 * M + 10


def test_sum_all_known_keeps_plain_float():
    total = sum_usage([LLMUsageRecord(1, 1, 0.5, "gpt-4o"), LLMUsageRecord(1, 1, 0.25, "gpt-4o")])
    assert total["cost_usd"] == pytest.approx(0.75)
    assert "known_cost_usd" not in total and "unknown_cost_calls" not in total


def test_analyst_running_total_with_unknown_call():
    total = {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0, "cost_usd": 0.0, "per_call": []}
    _add_usage(total, {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2, "cost_usd": 0.4, "per_call": []})
    _add_usage(total, {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2, "cost_usd": None, "per_call": []})
    _add_usage(total, {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2, "cost_usd": 0.1, "per_call": []})
    assert total["cost_usd"] is None
    assert total["known_cost_usd"] == pytest.approx(0.5)
    assert total["unknown_cost_calls"] == 1
    assert total["total_tokens"] == 6


def test_add_cost_carries_partial_totals():
    total = {"cost_usd": 1.0}
    add_cost(total, {"cost_usd": None, "known_cost_usd": 0.5, "unknown_cost_calls": 2})
    assert total == {"cost_usd": None, "known_cost_usd": 1.5, "unknown_cost_calls": 2}


def test_trading_graph_aggregate_keeps_unknown():
    from ai_engine.tradingagents.graph.trading_graph import TradingAgentsGraph

    state = {"report_usage": {
        "market_report": {"input_tokens": 10, "output_tokens": 10, "cost_usd": 0.2},
        "news_report": {"input_tokens": 10, "output_tokens": 10, "cost_usd": None,
                        "known_cost_usd": 0.3, "unknown_cost_calls": 1},
    }}
    total = TradingAgentsGraph._aggregate_usage_from_state(None, state)
    assert total["cost_usd"] is None
    assert total["known_cost_usd"] == pytest.approx(0.5)


def test_cost_facts_flags_unknown_cost():
    meta = {"cost_usd": None, "known_cost_usd": 0.3, "unknown_cost_calls": 1, "total_tokens": 30,
            "per_call": [{"model": "gpt-6.1-sol", "cost_usd": 0.3, "total_tokens": 20},
                         {"model": "mystery", "cost_usd": None, "total_tokens": 10}]}
    assert known_cost(meta) == pytest.approx(0.3)
    parts = model_usage(meta)
    assert [p["model"] for p in parts] == ["gpt-6.1-sol", "mystery"]
    assert "cost_unknown" not in parts[0]
    assert parts[1]["cost_unknown"] is True and parts[1]["cost_usd"] == 0.0


def test_cost_facts_legacy_row_unchanged():
    parts = model_usage({"cost_usd": 0.2, "total_tokens": 10, "model": "gpt-4o"})
    assert parts == [{"model": "gpt-4o", "provider": "unknown", "cost_usd": 0.2, "total_tokens": 10}]


def test_admin_report_views_show_unknown_cost_not_zero(tmp_path):
    # The admin Overview table and report detail print any non-null cost_usd as
    # "$0.0000"; an unpriced report must come back as None, with the priced part kept.
    import json
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    import database
    from models.db_models import Execution, Report, User
    from services import admin_service

    engine = create_engine(f"sqlite:///{tmp_path}/costs.db")
    database.Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    db.add(User(id=2, email="user@example.test"))
    db.commit()
    unknown_ex = Execution(execution_type="ticker", subject_type="ticker", subject_id="AAPL", creator_id=2, status="completed")
    known_ex = Execution(execution_type="ticker", subject_type="ticker", subject_id="MSFT", creator_id=2, status="completed")
    db.add_all([unknown_ex, known_ex])
    db.commit()
    db.add_all([
        Report(execution_id=unknown_ex.id, report_type="market_report",
               metadata_json=json.dumps({"cost_usd": None, "known_cost_usd": 0.3, "unknown_cost_calls": 1})),
        Report(execution_id=unknown_ex.id, report_type="news_report", metadata_json=json.dumps({"cost_usd": 0.2})),
        Report(execution_id=known_ex.id, report_type="market_report", metadata_json=json.dumps({"cost_usd": 0.5})),
    ])
    db.commit()

    reports, _ = admin_service.list_reports(db, 10)
    by_type = {(r["ticker"], r["report_type"]): r for r in reports}
    unpriced = by_type[("AAPL", "market_report")]
    assert unpriced["cost_usd"] is None
    assert unpriced["cost_unknown"] is True
    assert unpriced["known_cost_usd"] == pytest.approx(0.3)
    assert by_type[("MSFT", "market_report")]["cost_usd"] == pytest.approx(0.5)

    unpriced_id = unpriced["id"]
    detail = admin_service.get_report_detail(db, unpriced_id)
    assert detail["cost_usd"] is None and detail["known_cost_usd"] == pytest.approx(0.3)

    analyses = {a["ticker"]: a for a in admin_service.list_analyses(db, 10, 0)[0]}
    assert analyses["AAPL"]["cost_usd"] is None
    assert analyses["AAPL"]["cost_unknown"] is True
    assert analyses["AAPL"]["known_cost_usd"] == pytest.approx(0.5)
    assert analyses["MSFT"]["cost_usd"] == pytest.approx(0.5)
    db.close()
    engine.dispose()


def test_stored_mixed_report_keeps_priced_part():
    # apply_llm_usage copies cost_usd and per_call but not known_cost_usd, so the
    # stored metadata of a mixed report must still yield its $12 priced part, not 0.
    from services.analysis_report_helpers import apply_llm_usage
    from services.cost_facts import cost_unknown, display_cost

    total = {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0, "cost_usd": 0.0, "per_call": []}
    _add_usage(total, {"input_tokens": M, "output_tokens": M, "total_tokens": 2 * M, "cost_usd": 12.0,
                       "per_call": [{"input_tokens": M, "output_tokens": M, "total_tokens": 2 * M,
                                     "cost_usd": 12.0, "model": "gpt-6.1-sol"}]})
    _add_usage(total, {"input_tokens": 10, "output_tokens": 10, "total_tokens": 20, "cost_usd": None,
                       "per_call": [{"input_tokens": 10, "output_tokens": 10, "total_tokens": 20,
                                     "cost_usd": None, "model": "mystery"}]})
    meta = {}
    apply_llm_usage(meta, total)
    assert known_cost(meta) == pytest.approx(12.0)
    assert cost_unknown(meta) is True and display_cost(meta) is None
    assert sum(p["cost_usd"] for p in model_usage(meta)) == pytest.approx(12.0)
