"""
Regression test for the 2026-11-02 daily brief, run on gpt-6 through the LiteLLM
chatgpt/ route. Every brief step called llm.with_structured_output(schema) with
the default json_schema method; that route ignores response_format, so the model
answered in markdown ('## narrative ...') and each step failed with json_invalid.
The brief must ask OpenAI-compatible models for a forced tool call instead, the
same fix the trading analysts got in ae1e4cc.
"""

from langchain_core.runnables import RunnableLambda
from langchain_openai import ChatOpenAI

from ai_engine.briefing_agent.agents import run_narrative_writer, run_ticker_interpreter
from ai_engine.briefing_agent.state import DigestContext, DigestWorkflowState


class _RecordingChatOpenAI(ChatOpenAI):
    """Records the structured-output method and returns a filled-in schema instance."""

    def with_structured_output(self, schema, **kwargs):
        self.__dict__.setdefault("_methods", []).append(kwargs.get("method"))
        fields = {
            name: ("company" if name == "driver" else "text")
            for name, field in schema.model_fields.items()
            if field.is_required()
        }
        return RunnableLambda(lambda _input, **_kw: schema(**fields))


def _llm():
    return _RecordingChatOpenAI(model="chatgpt/gpt-6", api_key="test", base_url="http://localhost:1")


def _state():
    return DigestWorkflowState(
        user_id=1,
        digest_date="2026-11-02",
        digest_context=DigestContext(tickers=["QCOM"], priority_tickers=["QCOM"]),
    )


def test_ticker_interpreter_uses_function_calling():
    llm = _llm()

    result = run_ticker_interpreter(_state(), llm)

    assert llm.__dict__["_methods"] == ["function_calling"]
    assert result["QCOM"].explanation == "text"


def test_narrative_writer_uses_function_calling():
    llm = _llm()

    narrative, what_to_watch = run_narrative_writer(_state(), llm)

    assert llm.__dict__["_methods"] == ["function_calling"]
    assert what_to_watch == "text"
    assert narrative


# A brief whose writer failed used to be saved as "completed" and charged, with
# a narrative of "Digest unavailable: <raw error incl. internal LiteLLM URL>" or
# an empty string when the model skipped the tool call. The writer must raise so
# digest_service marks the run failed and refunds it.


class _FakeLLM:
    """Non-OpenAI fake: structured_output() calls with_structured_output(schema)."""

    def __init__(self, invoke):
        self._invoke = invoke

    def with_structured_output(self, schema, **kwargs):
        return RunnableLambda(lambda _input, **_kw: self._invoke())


def _raise_timeout():
    raise TimeoutError("Request timed out: http://litellm.internal:4000/v1/chat/completions")


def test_narrative_writer_raises_on_llm_error():
    import pytest

    from ai_engine.briefing_agent.agents import NarrativeWriterError

    with pytest.raises(NarrativeWriterError) as excinfo:
        run_narrative_writer(_state(), _FakeLLM(_raise_timeout))

    message = str(excinfo.value)
    assert "Digest unavailable:" not in message
    assert "litellm.internal" not in message
    assert isinstance(excinfo.value.__cause__, TimeoutError)


def test_narrative_writer_raises_when_llm_returns_none():
    import pytest

    from ai_engine.briefing_agent.agents import NarrativeWriterError

    with pytest.raises(NarrativeWriterError):
        run_narrative_writer(_state(), _FakeLLM(lambda: None))


def test_narrative_writer_structured_style_raises_when_llm_returns_none(monkeypatch):
    import pytest

    from ai_engine.briefing_agent import prompts
    from ai_engine.briefing_agent.agents import NarrativeWriterError

    monkeypatch.setattr(prompts, "style_uses_structured_output", lambda _style: True)

    with pytest.raises(NarrativeWriterError):
        run_narrative_writer(_state(), _FakeLLM(lambda: None))


def test_digest_service_fails_and_refunds_when_narrative_writer_errors(monkeypatch):
    import asyncio

    import pytest
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    import ai_engine.briefing_agent as briefing_agent
    from ai_engine.briefing_agent.agents import NarrativeWriterError
    from database import Base
    from models.db_models import Execution, Report, Usage, User
    from services import digest_service, report_service

    # StaticPool: update_execution_status opens its own session, which must see
    # the same in-memory database as the session passed to the service.
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(bind=engine)
    TestSession = sessionmaker(bind=engine)
    monkeypatch.setattr(report_service, "SessionLocal", TestSession)

    db = TestSession()
    db.add(User(id=1, email="brief@example.com", hashed_password="x"))
    db.commit()

    def _fake_run_digest(**_kwargs):
        run_narrative_writer(_state(), _FakeLLM(_raise_timeout))

    monkeypatch.setattr(briefing_agent, "run_digest", _fake_run_digest)

    try:
        with pytest.raises(NarrativeWriterError):
            asyncio.run(
                digest_service.run_and_store_digest(
                    db, 1, digest_date="2026-11-02", span_type="daily"
                )
            )

        db.expire_all()
        execution = db.query(Execution).one()
        assert execution.status == "failed"
        assert "litellm.internal" not in (execution.error_message or "")
        assert db.query(Report).count() == 0
        refunds = (
            db.query(Usage)
            .filter(
                Usage.related_entity_type == "execution",
                Usage.related_entity_id == execution.id,
                Usage.transaction_type == "refund",
            )
            .all()
        )
        assert len(refunds) == 1
        assert refunds[0].amount > 0
    finally:
        db.close()
        engine.dispose()


# A failed or empty ticker interpretation used to be filled in with a HOLD, and
# the writer was told to "state the recommendation clearly", so a paid brief
# could tell the user to HOLD a stock nobody analysed. The exception text (which
# can hold the internal LiteLLM URL) also went straight into the writer prompt.


def _raise_litellm_error():
    raise RuntimeError("upstream failed: http://litellm.internal:4000/v1/chat/completions")


def _writer_prompt_after(state):
    """Run the narrative writer with a fake that records its prompt."""

    seen = []

    class _Out:
        narrative = "brief"
        what_to_watch = "watch"
        references = None

    class _RecordingLLM:
        def with_structured_output(self, schema, **kwargs):
            def _invoke(messages, **_kw):
                seen.append("\n".join(str(m.content) for m in messages))
                return _Out()

            return RunnableLambda(_invoke)

    run_narrative_writer(state, _RecordingLLM())
    return seen[0]


def _assert_unavailable(state, result):
    import re

    interp = result["QCOM"]
    assert interp.recommendation == ""
    assert "litellm.internal" not in interp.explanation
    step = [s for s in state.agent_steps if s["agent"] == "Ticker Interpreter"][-1]
    assert step["status"] == "failed"
    assert "litellm.internal" not in str(step)

    state.ticker_interpretations = result
    prompt = _writer_prompt_after(state)
    qcom_block = prompt.split("### QCOM", 1)[1].split("###", 1)[0]
    assert "UNAVAILABLE" in qcom_block
    assert not re.search(r"Recommendation:\s*(BUY|HOLD|SELL)", qcom_block)
    assert "HOLD:" not in prompt
    assert "litellm.internal" not in prompt


def test_ticker_interpreter_timeout_gives_no_recommendation(monkeypatch):
    from concurrent.futures import TimeoutError as FuturesTimeoutError

    from ai_engine.briefing_agent import agents

    def _timeout(*_a, **_kw):
        raise FuturesTimeoutError()

    monkeypatch.setattr(agents, "_invoke_with_timeout", _timeout)
    state = _state()
    result = run_ticker_interpreter(state, _FakeLLM(lambda: None))
    _assert_unavailable(state, result)


def test_ticker_interpreter_none_reply_is_failure():
    state = _state()
    result = run_ticker_interpreter(state, _FakeLLM(lambda: None))
    assert result["QCOM"].explanation != "None"
    _assert_unavailable(state, result)


def test_ticker_interpreter_exception_hides_raw_error():
    state = _state()
    result = run_ticker_interpreter(state, _FakeLLM(_raise_litellm_error))
    _assert_unavailable(state, result)


def test_ticker_interpreter_success_recommendation_reaches_writer():
    from ai_engine.briefing_agent.state import TickerInterpretation

    good = TickerInterpretation(
        explanation="Earnings beat.",
        driver="company",
        thesis_comparison="In line.",
        recommendation="BUY: strong quarter.",
    )
    state = _state()
    result = run_ticker_interpreter(state, _FakeLLM(lambda: good))
    assert result["QCOM"] == good
    assert result["QCOM"].available is True
    assert state.agent_steps[-1]["status"] == "completed"
    state.ticker_interpretations = result
    assert "- Recommendation: BUY: strong quarter." in _writer_prompt_after(state)


def test_market_interpreter_failure_hides_raw_error():
    from ai_engine.briefing_agent.agents import run_market_interpreter

    for invoke in (_raise_litellm_error, lambda: None):
        state = _state()
        interp = run_market_interpreter(state, _FakeLLM(invoke))
        assert "litellm.internal" not in interp.summary
        assert interp.summary != "None"
        assert state.agent_steps[-1]["status"] == "failed"
        state.market_interpretation = interp
        state.ticker_interpretations = {}
        assert "litellm.internal" not in _writer_prompt_after(state)


def test_failed_ticker_interpretation_is_flagged_unavailable():
    from ai_engine.briefing_agent.agents import run_ticker_interpreter

    state = _state()
    result = run_ticker_interpreter(state, _FakeLLM(lambda: None))
    assert result["QCOM"].available is False
