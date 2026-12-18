"""
Chat router: POST /api/chat  and  POST /api/chat/stream

Authenticated endpoints that run a stock market analyst ReAct agent.
Charges platform tokens from the LLM tokens a turn used (see "Chat conversion" in the API docs).

Session persistence: optional session_id on request; GET/POST/DELETE /api/chat/sessions.
"""

import asyncio
import json
import logging
from typing import Any, AsyncIterator, Dict, List, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.orm import Session

from ai_engine.agent.tool import redact_tool_output
from api_docs import is_valid_ticker
from auth import get_current_user
from database import get_db
from models.db_models import ChatMessage, ChatTurn
from services import token_service
from services.chat_persistence import (
    create_session_for_user,
    delete_session_for_user,
    get_session_for_user,
    list_sessions_for_user,
)
from services.chat_turn_service import (
    CAPACITY_FULL_MESSAGE,
    UNABLE_TO_START_MESSAGE,
    InsufficientChatBalance,
    ChatInvalidMessages,
    ChatTurnConflict,
    get_active_turn_for_session,
    get_chat_turn_service,
    get_turn_for_user,
    turn_to_payload,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api", tags=["Chat"])

# All chat slots busy is a "come back soon", not a broken server, so it gets a
# 503 with Retry-After like a full analysis queue. Chat turns finish in seconds,
# so the wait is shorter than the analysis queue's 60 s.
CHAT_CAPACITY_RETRY_AFTER_SECONDS = 15
_CAPACITY_FULL_503 = {
    "description": (
        "Every chat slot is busy; try again after the Retry-After header "
        f"({CHAT_CAPACITY_RETRY_AFTER_SECONDS} s). The reserved tokens were released, "
        "so nothing is charged."
    ),
    "headers": {
        "Retry-After": {"description": "Seconds to wait before trying again.", "schema": {"type": "integer"}}
    },
    "content": {"application/json": {"example": {"detail": CAPACITY_FULL_MESSAGE}}},
}


# Without a session id the frontend resends the whole conversation, so the
# message cap must leave room for long chats; the content cap stops one request
# from stuffing the agent's context window. Both are checked by FastAPI before
# the handler runs, so a rejected request is never charged chat_reserve.
CHAT_MAX_MESSAGES = 200
CHAT_MAX_CONTENT_CHARS = 20_000
# The Copilot page sends the user's whole watchlist as context.tickers, and
# subscriptions have no count limit, so refusing at the prompt's 50-symbol cap
# would stop chat for big watchlists. This outer cap only bounds the request
# size; chat_service.CHAT_PROMPT_MAX_TICKERS decides how many reach the prompt.
CHAT_MAX_CONTEXT_TICKERS = 500


class ChatMessageIn(BaseModel):
    # "system" is refused: a client-supplied system turn would override the
    # agent's own instructions.
    role: Literal["user", "assistant"]
    content: str = Field(max_length=CHAT_MAX_CONTENT_CHARS)

    # Runs before the max_length check so the 422 the chat UI shows is a plain
    # sentence instead of pydantic's "String should have at most 20000
    # characters". Field(max_length=...) stays so the limit is in the API docs.
    @field_validator("content", mode="before")
    @classmethod
    def _content_not_too_long(cls, content: Any) -> Any:
        if isinstance(content, str) and len(content) > CHAT_MAX_CONTENT_CHARS:
            raise ValueError(f"Message is too long (max {CHAT_MAX_CONTENT_CHARS:,} characters)")
        return content


def _clean_context_tickers(raw: Any) -> List[str]:
    """Check context.tickers and return them upper-cased, stripped and de-duplicated.

    These are pasted into the agent's system prompt, so a free-form string here
    would let a client add its own instructions there (the same thing the
    "system" role refusal above is meant to stop), and an unbounded list would
    bloat every turn's prompt.
    """
    if not isinstance(raw, list):
        raise ValueError("context.tickers must be a list of ticker symbols, for example [\"AAPL\", \"MSFT\"]")
    if len(raw) > CHAT_MAX_CONTEXT_TICKERS:
        raise ValueError(f"context.tickers has too many tickers (max {CHAT_MAX_CONTEXT_TICKERS})")
    cleaned: List[str] = []
    seen = set()
    for item in raw:
        if not isinstance(item, str):
            raise ValueError("Each ticker in context.tickers must be a text symbol, for example \"AAPL\"")
        ticker = item.strip().upper()
        if not is_valid_ticker(ticker):
            raise ValueError(
                "context.tickers contains an invalid ticker symbol "
                "(use letters, digits and . ^ = - only, up to 32 characters)"
            )
        if ticker not in seen:
            seen.add(ticker)
            cleaned.append(ticker)
    return cleaned


def _clean_selected_ticker(raw: Any) -> str:
    """Check context.selected_ticker; it goes into the system prompt like context.tickers."""
    if not isinstance(raw, str):
        raise ValueError("context.selected_ticker must be a text symbol, for example \"AAPL\"")
    ticker = raw.strip().upper()
    if not is_valid_ticker(ticker):
        raise ValueError(
            "context.selected_ticker is not a valid ticker symbol "
            "(use letters, digits and . ^ = - only, up to 32 characters)"
        )
    return ticker


class ChatRequest(BaseModel):
    messages: List[ChatMessageIn] = Field(min_length=1, max_length=CHAT_MAX_MESSAGES)
    # Optional context, e.g. {"tickers": ["AAPL", "MSFT"], "selected_ticker": "AAPL"}.
    # Only "tickers" and "selected_ticker" are read by the analyst; other keys are
    # accepted (older clients may send them) but ignored.
    context: Optional[Dict[str, Any]] = None
    session_id: Optional[int] = None  # when set, load history and persist new messages

    # A field validator runs while FastAPI parses the body, so a bad value is a
    # 422 before prepare_turn and no chat_reserve hold is taken.
    @field_validator("context")
    @classmethod
    def _check_context_tickers(cls, context: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        if context is None:
            return context
        context = dict(context)
        if "tickers" in context:
            if context["tickers"] is None:
                context.pop("tickers")
            else:
                context["tickers"] = _clean_context_tickers(context["tickers"])
        if "selected_ticker" in context:
            if context["selected_ticker"] is None:
                context.pop("selected_ticker")
            else:
                context["selected_ticker"] = _clean_selected_ticker(context["selected_ticker"])
        return context

    @field_validator("messages", mode="before")
    @classmethod
    def _not_too_many_messages(cls, messages: Any) -> Any:
        if isinstance(messages, list) and len(messages) > CHAT_MAX_MESSAGES:
            raise ValueError(
                f"Conversation is too long (max {CHAT_MAX_MESSAGES} messages). Please start a new chat."
            )
        return messages

    @field_validator("messages")
    @classmethod
    def _last_message_is_from_user(cls, messages: List[ChatMessageIn]) -> List[ChatMessageIn]:
        # The agent answers the last message; ending on an assistant turn would
        # charge the user for a turn with no question in it.
        if messages[-1].role != "user":
            raise ValueError("The last message must have role 'user'")
        return messages


class ChatResponse(BaseModel):
    reply: str
    # LLM token count (for debugging/analytics); null when the provider reported no
    # usage, in which case usage_estimated is true and the reserved hold was billed.
    tokens_used: Optional[int] = None
    platform_tokens_used: int  # tokens deducted from balance (what the UI should show)
    usage_estimated: bool = False
    balance: int
    follow_up_questions: Optional[List[str]] = None
    # Chart specs the assistant drew this turn (null when none); the reply text no
    # longer carries their CHART_JSON lines.
    charts: Optional[List[Dict[str, Any]]] = None
    session_id: Optional[int] = None  # set when backend created a new session for this turn
    turn_id: Optional[int] = None
    llm_usage: Optional[Dict[str, Any]] = None  # input_tokens, output_tokens, cost_usd, per_call


# --- Session list/detail schemas ---


class ChatMessageOut(BaseModel):
    role: str
    content: str
    sort_order: int
    tokens_used: Optional[int] = None  # derived from model_metadata.total_tokens
    platform_tokens_used: Optional[int] = None  # tokens deducted from balance (for UI display)
    usage_estimated: bool = False  # true when the provider reported no usage and the reserved hold was billed
    model_metadata: Optional[Dict[str, Any]] = None  # provider, input_tokens, output_tokens, total_tokens, cost_usd, per_call
    cost_usd: Optional[float] = None  # derived from model_metadata.cost_usd (for UI)
    tools_called: Optional[int] = None
    tool_call_events: Optional[List[Dict[str, Any]]] = None
    skill_activation_events: Optional[List[Dict[str, Any]]] = None
    charts: Optional[List[Dict[str, Any]]] = None
    follow_up_questions: Optional[List[str]] = None
    created_at: Optional[str] = None


class ChatSessionOut(BaseModel):
    id: int
    title: Optional[str] = None
    created_at: str
    updated_at: str


class ChatTurnStatusOut(BaseModel):
    id: int
    session_id: int
    status: str
    last_thinking_status: Optional[str] = None
    error_message: Optional[str] = None
    created_at: Optional[str] = None
    updated_at: Optional[str] = None


class SessionListItem(BaseModel):
    id: int
    title: Optional[str] = None
    updated_at: str
    active_turn: Optional[ChatTurnStatusOut] = None


class SessionListResponse(BaseModel):
    sessions: List[SessionListItem]


class SessionDetailResponse(BaseModel):
    id: int
    title: Optional[str] = None
    created_at: str
    updated_at: str
    messages: List[ChatMessageOut]
    active_turn: Optional[ChatTurnStatusOut] = None


def _redact_saved_tool_events(events: Any) -> Any:
    # Rows saved before T-472 hold raw exception text in failed tool outputs
    # (internal hosts, URLs, SQL), so history rewrites them on the way out.
    if not isinstance(events, list):
        return events
    out = []
    for ev in events:
        if isinstance(ev, dict) and "output" in ev:
            ev = {**ev, "output": redact_tool_output(ev["output"], str(ev.get("name") or ""))}
        out.append(ev)
    return out


def _redact_saved_skill_events(events: Any) -> Any:
    if not isinstance(events, list):
        return events
    out = []
    for ev in events:
        if isinstance(ev, dict) and isinstance(ev.get("steps"), list):
            steps = []
            for step in ev["steps"]:
                if isinstance(step, dict) and "output" in step:
                    step = {**step, "output": redact_tool_output(step["output"], str(step.get("tool") or ""))}
                steps.append(step)
            ev = {**ev, "steps": steps}
        out.append(ev)
    return out


def _message_to_out(m: ChatMessage) -> ChatMessageOut:
    """Convert DB ChatMessage to API schema with parsed JSON fields."""
    tool_call_events = None
    if m.tool_calls_json:
        try:
            tool_call_events = json.loads(m.tool_calls_json)
        except Exception as e:
            logger.warning("Failed to parse tool_calls_json for message id=%s: %s", getattr(m, "id", None), e)
    skill_activation_events = None
    if m.skill_events_json:
        try:
            skill_activation_events = json.loads(m.skill_events_json)
        except Exception as e:
            logger.warning("Failed to parse skill_events_json for message id=%s: %s", getattr(m, "id", None), e)
    charts = None
    if m.charts_json:
        try:
            charts = json.loads(m.charts_json)
        except Exception as e:
            logger.warning("Failed to parse charts_json for message id=%s: %s", getattr(m, "id", None), e)
    follow_up_questions = None
    if m.follow_up_questions_json:
        try:
            follow_up_questions = json.loads(m.follow_up_questions_json)
        except Exception as e:
            logger.warning("Failed to parse follow_up_questions_json for message id=%s: %s", getattr(m, "id", None), e)
    model_metadata = None
    tokens_used = None
    platform_tokens_used = None
    cost_usd = None
    usage_estimated = False
    if getattr(m, "model_metadata_json", None):
        try:
            model_metadata = json.loads(m.model_metadata_json)
            usage_estimated = bool(model_metadata.get("usage_estimated"))
            total = model_metadata.get("total_tokens")
            if total is not None and not usage_estimated:
                tokens_used = int(total)
                platform_tokens_used = token_service.llm_tokens_to_platform_tokens(tokens_used)
            # Messages saved before platform_tokens_charged existed fall back to the
            # total_tokens conversion above; hold-billed ones among them show no charge.
            charged = model_metadata.get("platform_tokens_charged")
            if charged is not None:
                platform_tokens_used = int(charged)
            cost_usd = model_metadata.get("cost_usd")
        except Exception as e:
            logger.warning("Failed to parse model_metadata_json for message id=%s: %s", getattr(m, "id", None), e)
    tool_call_events = _redact_saved_tool_events(tool_call_events)
    skill_activation_events = _redact_saved_skill_events(skill_activation_events)
    return ChatMessageOut(
        role=m.role,
        content=m.content or "",
        sort_order=m.sort_order,
        tokens_used=tokens_used,
        platform_tokens_used=platform_tokens_used,
        usage_estimated=usage_estimated,
        model_metadata=model_metadata,
        cost_usd=cost_usd,
        tools_called=m.tools_called,
        tool_call_events=tool_call_events,
        skill_activation_events=skill_activation_events,
        charts=charts,
        follow_up_questions=follow_up_questions,
        created_at=m.created_at.isoformat() if m.created_at else None,
    )


def _without_dead_run(db: Session, turn: ChatTurn) -> ChatTurn:
    """Fail ``turn`` first if it is "running" with no worker left in this process.

    Otherwise the frontend polls a dead turn every 2 s forever with send
    disabled, and API clients told to "poll until it ends" never see it end.
    fail_dead_turn never raises; if its write fails the row is returned as is.
    """
    if turn.status != "running":
        return turn
    turn_id = turn.id
    get_chat_turn_service().fail_dead_turn(db, turn_id)
    # fail_dead_turn commits or rolls back, which expires ``turn``; reload it.
    return db.get(ChatTurn, turn_id, populate_existing=True) or turn


def _active_turn_out(db: Session, session_id: int, user_id: int) -> Optional[ChatTurnStatusOut]:
    turn = get_active_turn_for_session(db, session_id, user_id)
    if turn is None:
        return None
    return ChatTurnStatusOut(**turn_to_payload(_without_dead_run(db, turn)))


@router.get("/chat/sessions", response_model=SessionListResponse)
async def list_sessions(
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
    limit: int = 50,
):
    """List current user's chat sessions, most recently updated first."""
    sessions = list_sessions_for_user(db, current_user.id, limit)
    return SessionListResponse(
        sessions=[
            SessionListItem(
                id=s.id,
                title=s.title,
                updated_at=s.updated_at.isoformat() if s.updated_at else "",
                active_turn=_active_turn_out(db, s.id, current_user.id),
            )
            for s in sessions
        ]
    )


@router.post("/chat/sessions", response_model=ChatSessionOut)
async def create_session(
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Create a new chat session."""
    session = create_session_for_user(db, current_user.id)
    db.commit()
    db.refresh(session)
    return ChatSessionOut(
        id=session.id,
        title=session.title,
        created_at=session.created_at.isoformat() if session.created_at else "",
        updated_at=session.updated_at.isoformat() if session.updated_at else "",
    )


@router.get("/chat/sessions/{session_id}", response_model=SessionDetailResponse)
async def get_session(
    session_id: int,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Get one session and its messages. 404 if not found or not owned by user."""
    session = get_session_for_user(db, session_id, current_user.id)
    if session is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found")
    messages = list(session.messages)
    return SessionDetailResponse(
        id=session.id,
        title=session.title,
        created_at=session.created_at.isoformat() if session.created_at else "",
        updated_at=session.updated_at.isoformat() if session.updated_at else "",
        messages=[_message_to_out(m) for m in messages],
        active_turn=_active_turn_out(db, session.id, current_user.id),
    )


@router.get("/chat/turns/{turn_id}", response_model=ChatTurnStatusOut)
async def get_turn_status(
    turn_id: int,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Poll a chat turn's status. 404 if it doesn't exist or belongs to another user."""
    turn = get_turn_for_user(db, turn_id, current_user.id)
    if turn is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Turn not found")
    return ChatTurnStatusOut(**turn_to_payload(_without_dead_run(db, turn)))


_TURN_CONFLICT_409 = {
    "description": "A turn is already running in this session. Poll `GET /api/chat/turns/{turn_id}` "
    "until it ends, then retry. Nothing is charged.",
    "content": {"application/json": {"example": {"detail": "A turn is already running in this session"}}},
}


@router.delete(
    "/chat/sessions/{session_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={
        404: {"content": {"application/json": {"example": {"detail": "Session not found"}}}},
        409: {
            "description": "The session has a running turn; nothing was deleted. Poll "
            "`GET /api/chat/turns/{turn_id}` until it ends, then retry.",
            "content": {
                "application/json": {
                    "example": {"detail": "Wait for the running turn to finish before deleting this session"}
                }
            },
        },
    },
)
async def delete_session(
    session_id: int,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Delete a session and all its messages. 404 if not found or not owned by user.

    Returns 409 "Wait for the running turn to finish before deleting this session" while a turn in
    the session is still running; the session is kept. Poll ``GET /api/chat/turns/{turn_id}`` until
    the turn ends, then retry.
    """
    try:
        if not delete_session_for_user(db, session_id, current_user.id):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found")
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post(
    "/chat",
    response_model=ChatResponse,
    responses={409: _TURN_CONFLICT_409, 503: _CAPACITY_FULL_503},
)
async def chat(
    body: ChatRequest,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Run a chat turn with the stock market analyst agent.

    - Requires authentication (Bearer token).
    - Charges LLM tokens used / LLM_TOKENS_PER_PLATFORM_TOKEN, rounded up, at least 1 platform
      token; with no reported usage it charges the reserved hold (see "Chat conversion" in the API docs).
    - Returns 402 if the user has insufficient token balance.
    - Returns 409 "A turn is already running in this session" if session_id names a session whose
      turn has not finished; a session runs one turn at a time. Nothing is charged. Poll
      ``GET /api/chat/turns/{turn_id}`` until it ends, then retry.
    - Returns 503 with a Retry-After header when every chat slot is busy; nothing is charged.
    """
    balance = token_service.get_balance(current_user.id, db)
    if balance < 1:
        raise HTTPException(
            status_code=status.HTTP_402_PAYMENT_REQUIRED,
            detail="Insufficient token balance. Please purchase more tokens to continue chatting.",
        )

    user_id = current_user.id
    context = body.context or {}
    turn_service = get_chat_turn_service()

    try:
        turn_id, session_id, messages = turn_service.prepare_turn(
            user_id=user_id,
            body_messages=[{"role": m.role, "content": m.content} for m in body.messages],
            session_id=body.session_id,
        )
    except ChatTurnConflict as e:
        raise HTTPException(status_code=409, detail=str(e))
    except ChatInvalidMessages as e:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(e))
    except InsufficientChatBalance as e:
        raise HTTPException(status_code=402, detail=str(e))
    except ValueError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found")
    except Exception as e:
        logger.exception("Failed to prepare chat turn for user_id=%s: %s", current_user.id, e)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to prepare chat turn",
        )

    result = await asyncio.to_thread(turn_service.run_turn_sync,
        turn_id=turn_id,
        session_id=session_id,
        user_id=user_id,
        messages=messages,
        context=context,
    )
    if result.get("type") == "error" and result.get("content") == CAPACITY_FULL_MESSAGE:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=CAPACITY_FULL_MESSAGE,
            headers={"Retry-After": str(CHAT_CAPACITY_RETRY_AFTER_SECONDS)},
        )
    if result.get("type") == "error":
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=result.get("content") or "Chat agent error",
        )

    return ChatResponse(
        reply=result.get("content", ""),
        tokens_used=result.get("tokens_used"),
        platform_tokens_used=result["platform_tokens_used"],
        usage_estimated=bool(result.get("usage_estimated")),
        balance=result.get("balance", 0),
        follow_up_questions=result.get("follow_up_questions"),
        charts=result.get("charts"),
        session_id=result.get("session_id"),
        turn_id=result.get("turn_id"),
        llm_usage=result.get("llm_usage"),
    )


@router.post(
    "/chat/stream",
    summary="Stream a chat turn (SSE)",
    response_description="`text/event-stream`, not JSON -- see the description for the event vocabulary.",
    responses={
        200: {
            "description": "SSE stream. Each event is `data: {json}\\n\\n`; see the event vocabulary above.",
            "content": {
                "text/event-stream": {
                    "schema": {"type": "string"},
                    "example": 'data: {"type": "started", "turn_id": 1, "session_id": 1, "status": "running"}\n\n',
                }
            },
        },
        402: {
            "content": {
                "application/json": {
                    "example": {
                        "detail": "Insufficient token balance. Please purchase more tokens to continue chatting."
                    }
                }
            }
        },
        404: {"content": {"application/json": {"example": {"detail": "Session not found"}}}},
        409: _TURN_CONFLICT_409,
        500: {
            "description": (
                "The turn could not start (for example during a restart). The reserved tokens "
                "were released and no turn or new session is kept; no event is sent."
            ),
            "content": {"application/json": {"example": {"detail": UNABLE_TO_START_MESSAGE}}},
        },
        503: _CAPACITY_FULL_503,
    },
)
async def chat_stream(
    body: ChatRequest,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Stream a chat turn as Server-Sent Events (SSE).

    Each SSE event is a JSON object, in the order they can appear:
      - ``{"type":"started","turn_id":N,"session_id":N,"status":"running"}``  — emitted first
      - ``{"type":"thinking","content":"..."}``                              — reasoning trace
      - ``{"type":"tool_call","name":"...","input":"...","output":"..."}``  — a tool the analyst ran (input and output are text; output is cut to 2000 characters)
      - ``{"type":"chart","spec":{...}}``                                    — a chart to draw; ``spec`` is the chart definition
      - ``{"type":"skill_start","name":"..."}``                              — a saved multi-step workflow (skill) began
      - ``{"type":"skill_step","skill":"...","tool":"...","input":"...","output":"...","ok":true}`` — one step of that skill finished
      - ``{"type":"skill_done","name":"...","steps":N}``                     — the skill finished after N steps
      - ``{"type":"token","content":"..."}``                                 — incremental text chunk
      - ``{"type":"done","turn_id":N,"session_id":N,"tokens_used":N|null,"platform_tokens_used":N,"usage_estimated":bool,"balance":N,"tools_called":N,"follow_up_questions":[...],"llm_usage":{...}|null,"charts":[...]|null,"content":"..."}`` — stream finished; tokens deducted
      - ``{"type":"error","turn_id":N,"content":"..."}``                     — error occurred

    Missing usage: if the provider reports no usage, ``tokens_used`` is null, ``usage_estimated`` is true,
    and the turn is charged the reserved hold instead (up to CHAT_MAX_PLATFORM_TOKENS, default 20).

    Charts: the assistant writes each chart as a ``CHART_JSON:{...}`` line in its reply, and the server
    sends a ``chart`` event once that line is complete. The same line is also streamed inside ``token``
    text; if you see one there, treat it as a chart too. The ``done`` event's ``content`` is the clean
    reply, with the CHART_JSON and FOLLOW_UP_JSON lines removed.

    - Requires authentication (Bearer token).
    - Returns 402 if the user has insufficient token balance.
    - Returns 409 "A turn is already running in this session" if session_id names a session whose
      turn has not finished; a session runs one turn at a time. Nothing is charged. Poll
      ``GET /api/chat/turns/{turn_id}`` until it ends, then retry.
    - Returns 503 with a Retry-After header, before any event is sent, when every chat slot is busy;
      nothing is charged and no turn or new session is kept.
    - Returns 500 "Unable to start chat; reserved tokens were released." before any event is sent
      when the turn cannot start (for example during a restart); nothing is charged and no turn or
      new session is kept.
    - If session_id is set: load session history, append body.messages, then persist new user + assistant messages on done.
    """
    balance = token_service.get_balance(current_user.id, db)
    if balance < 1:
        raise HTTPException(
            status_code=status.HTTP_402_PAYMENT_REQUIRED,
            detail="Insufficient token balance. Please purchase more tokens to continue chatting.",
        )

    user_id = current_user.id
    context = body.context or {}
    turn_service = get_chat_turn_service()

    try:
        turn_id, session_id, messages = turn_service.prepare_turn(
            user_id=user_id,
            body_messages=[{"role": m.role, "content": m.content} for m in body.messages],
            session_id=body.session_id,
        )
    except ChatTurnConflict as e:
        raise HTTPException(status_code=409, detail=str(e))
    except ChatInvalidMessages as e:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(e))
    except InsufficientChatBalance as e:
        raise HTTPException(status_code=402, detail=str(e))
    except ValueError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found")
    except Exception as e:
        logger.exception("Failed to prepare streamed chat turn for user_id=%s: %s", current_user.id, e)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to prepare chat turn",
        )

    # Worker ownership starts before response streaming, even if the client
    # disconnects before consuming the first event.
    subscriber = turn_service.subscribe(turn_id)
    refusal = turn_service.run_turn_async(
        turn_id=turn_id,
        session_id=session_id,
        user_id=user_id,
        messages=messages,
        context=context,
    )
    if isinstance(refusal, dict):
        # Any refusal already deleted the turn (and a session this request
        # created, T-581), so a 200 "started" event would hand out ids that
        # 404 on poll. Answer like POST /api/chat does instead: busy slots are
        # a 503 to retry, a worker pool refusing the job (shutdown, redeploy)
        # is a 500.
        turn_service.unsubscribe(turn_id, subscriber)
        if refusal.get("content") == CAPACITY_FULL_MESSAGE:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=CAPACITY_FULL_MESSAGE,
                headers={"Retry-After": str(CHAT_CAPACITY_RETRY_AFTER_SECONDS)},
            )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=refusal.get("content") or "Chat agent error",
        )

    async def event_generator() -> AsyncIterator[str]:
        try:
            yield f"data: {json.dumps({'type': 'started', 'turn_id': turn_id, 'session_id': session_id, 'status': 'running'})}\n\n"
            while True:
                payload = await asyncio.to_thread(subscriber.get)
                if payload is None:
                    break
                yield f"data: {json.dumps(payload)}\n\n"
        except Exception as e:
            logger.exception("Chat stream failed for user_id=%s: %s", user_id, e)
            yield f"data: {json.dumps({'type': 'error', 'content': str(e)})}\n\n"
        finally:
            turn_service.unsubscribe(turn_id, subscriber)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-store, must-revalidate",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",  # disable nginx buffering
        },
    )
