"""
Core data structures for the agent tool system.

A Tool is an atomic, single-step callable exposed to the LLM via
OpenAI function-calling schemas.  The LLM decides when to call a tool;
the ToolExecutor wraps execution with validation, timeout, and error
formatting.
"""

from __future__ import annotations

import logging
import threading
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)


@dataclass
class ToolBudget:
    limit: int
    used: int = 0
    lock: Any = field(default_factory=threading.Lock, repr=False)

    def consume(self) -> bool:
        with self.lock:
            if self.used >= self.limit:
                return False
            self.used += 1
            return True


# ---------------------------------------------------------------------------
# Execution context (per-request state)
# ---------------------------------------------------------------------------

@dataclass
class ExecutionContext:
    """
    Carries per-request state through the agent runtime.

    Attributes:
        user_id:        Optional authenticated user ID.
        db:             Optional SQLAlchemy session (for user-context tools).
        time_budget_ms: Soft wall-clock budget for the whole agent turn (ms).
        max_tool_calls: Hard cap on total tool invocations per turn.
        memory:         Arbitrary key-value store for intra-turn state.
    """
    user_id: Optional[int] = None
    db: Optional[Any] = None
    time_budget_ms: int = 60_000
    max_tool_calls: int = 10
    memory: Dict[str, Any] = field(default_factory=dict)
    budget: Optional[ToolBudget] = None

    def __post_init__(self) -> None:
        if self.budget is None:
            self.budget = ToolBudget(self.max_tool_calls)


# ---------------------------------------------------------------------------
# ToolSpec — metadata descriptor for a tool
# ---------------------------------------------------------------------------

@dataclass
class ToolSpec:
    """
    Metadata that describes a tool to the registry and the LLM.

    input_schema is a JSON Schema ``object`` describing the tool's arguments.
    """
    name: str
    description: str
    input_schema: Dict[str, Any]    # JSON Schema "object"
    version: str = "1.0"
    tags: List[str] = field(default_factory=list)
    side_effects: bool = False      # True if the tool mutates external state


# ---------------------------------------------------------------------------
# Tool result
# ---------------------------------------------------------------------------

@dataclass
class ToolResult:
    """
    Structured result returned by every tool execution.

    Attributes:
        ok:      True if the tool succeeded.
        data:    The tool output (string for LLM consumption).
        error:   Error dict with ``code`` and ``message`` keys (if not ok).
        metrics: Optional timing / cost info dict.
    """
    ok: bool
    data: Any = None
    error: Optional[Dict[str, str]] = None
    metrics: Optional[Dict[str, Any]] = None

    def to_str(self) -> str:
        """Return the string the LLM should see as the tool result."""
        if self.ok:
            return str(self.data) if self.data is not None else ""
        code = (self.error or {}).get("code", "TOOL_ERROR")
        msg = (self.error or {}).get("message", "Unknown error")
        return f"[{code}] {msg}"

    @classmethod
    def from_exception(
        cls,
        exc: BaseException,
        tool_name: str,
        code: str = "TOOL_ERROR",
        metrics: Optional[Dict[str, Any]] = None,
    ) -> "ToolResult":
        """Failed result for an unexpected error, safe to show the user.

        to_str() is streamed to the browser as tool_call output and saved in
        chat history, and exception text carries internal details: urllib3's
        "HTTPConnectionPool(host='info-service.internal', port=8000) ... url:
        /api/data/news?..." or SQLAlchemy's statement with its SQL. So the real
        error only goes to the log and the result gets a fixed sentence.
        """
        logger.error(
            "tool=%s failed | error_type=%s | error=%s",
            tool_name, type(exc).__name__, exc, exc_info=exc,
        )
        return cls(
            ok=False,
            error={"code": code, "message": tool_error_message(tool_name)},
            metrics=metrics,
        )


# Codes whose message used to be raw exception text. Everything else (outage
# notes, bad-parameter messages, timeouts) is a sentence we wrote on purpose.
REDACTED_ERROR_CODES = frozenset({"TOOL_ERROR", "EXECUTION_ERROR"})


def tool_error_message(tool_name: str) -> str:
    """The fixed sentence shown for a tool that failed unexpectedly."""
    return f"{tool_name or 'The tool'} couldn't get data right now."


def redact_tool_output(output: Any, tool_name: str) -> Any:
    """Replace a saved "[TOOL_ERROR] <raw text>" output with the fixed sentence.

    Chat rows saved before from_exception existed still hold raw exception
    text, so history passes every tool output through here. Outputs with any
    other code, and successful outputs, come back unchanged.
    """
    if not isinstance(output, str) or not output.startswith("["):
        return output
    end = output.find("]")
    if end == -1:
        return output
    code = output[1:end]
    if code not in REDACTED_ERROR_CODES:
        return output
    return f"[{code}] {tool_error_message(tool_name)}"


# ---------------------------------------------------------------------------
# Base tool
# ---------------------------------------------------------------------------

class BaseTool(ABC):
    """
    Abstract base class for all agent tools.

    Subclasses must define a class-level ``spec: ToolSpec`` attribute
    and implement ``execute(ctx, **kwargs) -> ToolResult``.
    """

    spec: ToolSpec          # must be set on the subclass
    enabled: bool = True    # can be toggled by the registry

    @abstractmethod
    def execute(self, ctx: ExecutionContext, **kwargs: Any) -> ToolResult:
        """
        Execute the tool and return a ToolResult.

        Args:
            ctx:      Execution context (user_id, db, budget).
            **kwargs: Tool arguments validated against spec.input_schema.

        Returns:
            ToolResult with ok=True/False.
        """
        ...

    # ------------------------------------------------------------------
    # Convenience properties
    # ------------------------------------------------------------------

    @property
    def name(self) -> str:
        return self.spec.name

    @property
    def description(self) -> str:
        return self.spec.description

    def to_openai_schema(self) -> Dict[str, Any]:
        """Return the OpenAI function-calling schema for this tool."""
        return {
            "type": "function",
            "function": {
                "name": self.spec.name,
                "description": self.spec.description,
                "parameters": self.spec.input_schema,
            },
        }

    def __repr__(self) -> str:
        status = "enabled" if self.enabled else "disabled"
        return f"<Tool {self.spec.name}@{self.spec.version} [{status}]>"

