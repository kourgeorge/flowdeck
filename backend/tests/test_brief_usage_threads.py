"""The Ticker Interpreter runs its LLM call in a worker thread with a timeout.

These check that the worker thread still reports usage to the brief's tracker
(ContextVars are not copied by ThreadPoolExecutor.submit on their own) and that the
timeout returns at once instead of waiting for the hung call to end.
"""

import time
from concurrent.futures import TimeoutError as FuturesTimeoutError
from typing import Any, List, Optional

import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from ai_engine.briefing_agent import runner
from ai_engine.briefing_agent.agents import _invoke_with_timeout


class _FakeChat(BaseChatModel):
    sleep_seconds: float = 0.0

    @property
    def _llm_type(self) -> str:
        return "fake-usage-chat"

    def _generate(self, messages: List[BaseMessage], stop: Optional[List[str]] = None,
                  run_manager: Any = None, **kwargs: Any) -> ChatResult:
        if self.sleep_seconds:
            time.sleep(self.sleep_seconds)
        message = AIMessage(
            content="ok",
            usage_metadata={"input_tokens": 11, "output_tokens": 7, "total_tokens": 18},
        )
        return ChatResult(generations=[ChatGeneration(message=message)])


def test_worker_thread_call_is_recorded_by_brief_tracker():
    with runner._track_brief_usage() as handler:
        _invoke_with_timeout(_FakeChat(), [HumanMessage(content="hi")], timeout_seconds=5)
    assert len(handler.records) == 1
    assert handler.records[0].input_tokens == 11
    assert handler.records[0].output_tokens == 7


def test_timeout_gives_up_without_waiting_for_hung_call():
    start = time.monotonic()
    with pytest.raises(FuturesTimeoutError):
        _invoke_with_timeout(_FakeChat(sleep_seconds=2), [HumanMessage(content="hi")], timeout_seconds=0.5)
    assert time.monotonic() - start < 1.0
