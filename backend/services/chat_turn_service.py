"""
Server-owned chat turn lifecycle.

Turns persist the user prompt immediately, run the agent in a worker-owned DB
session, and persist the final assistant reply independently of the SSE client.
"""

from __future__ import annotations

import json
import logging
import queue
import threading
import time
import weakref
import os
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional

from sqlalchemy import func
from sqlalchemy.orm import Session

from database import SessionLocal
from models.db_models import ChatMessage, ChatSession, ChatTurn, ChatReservation
from services import token_service
from services.row_locks import lock_user_row
from services.chat_persistence import (
    create_session_for_user,
    get_session_for_user,
    save_assistant_message,
    save_user_message,
    update_session_after_messages,
)
from services.chat_service import (
    CHAT_ERROR_MESSAGE,
    _extract_chart_specs,
    _extract_follow_ups,
    get_chat_service,
)

logger = logging.getLogger(__name__)

CAPACITY_FULL_MESSAGE = "Chat capacity is full; reserved tokens were released."
UNABLE_TO_START_MESSAGE = "Unable to start chat; reserved tokens were released."
# Set on a turn still marked "running" with no worker left in this (single)
# backend process, e.g. because its failure write hit "database is locked".
STALE_TURN_MESSAGE = "This turn stopped unexpectedly. Reserved tokens were released."

# Pauses between retries of the "failed" write in _execute_turn, as in
# analysis_service._FAIL_WRITE_RETRY_DELAYS.
_FAIL_WRITE_RETRY_DELAYS = (0.2, 0.5, 1.0)

# Failure texts the server writes itself, so users may see them as is. Anything
# else stored in ChatTurn.error_message is raw exception text (a provider error,
# or urllib3's "HTTPConnectionPool(host=..., port=...)") that stays for admins
# and the log. Only an exact match passes, so "...released. host=x.internal"
# is still replaced.
_USER_VISIBLE_ERRORS = frozenset({
    CHAT_ERROR_MESSAGE,
    CAPACITY_FULL_MESSAGE,
    UNABLE_TO_START_MESSAGE,
    STALE_TURN_MESSAGE,
    # Written by execution_recovery.recover_interrupted_work on startup.
    "Server restarted. Reserved tokens were released.",
    # Raised by ai_engine.agent.llm_budget.BudgetedLLM and passed through by the graph.
    "This turn reached its token budget. Please shorten the request or start a new turn.",
})


def user_facing_error(error_message: Optional[str]) -> Optional[str]:
    """Text a user may see for a failed turn; None stays None."""
    if error_message is None:
        return None
    if error_message in _USER_VISIBLE_ERRORS:
        return error_message
    return CHAT_ERROR_MESSAGE


class InsufficientChatBalance(ValueError):
    pass


class ChatTurnConflict(ValueError):
    pass


class ChatInvalidMessages(ValueError):
    pass


def _parse_sse_event(raw_event: str) -> Optional[Dict[str, Any]]:
    try:
        return json.loads(raw_event.removeprefix("data: ").strip())
    except Exception:
        return None


def _is_marker_line(line: str) -> bool:
    # Ask the same helpers chat_stream uses, one line at a time, so a line is
    # dropped exactly when it became a chart or follow-up event. Running them on
    # the whole reply instead would also apply their empty-code-fence and
    # blank-line cleanup, which merges two code blocks separated by a blank line
    # and deletes empty code blocks in replies that never had a marker.
    if not line.strip():
        return False
    return (
        _extract_follow_ups(line)[1].strip() == ""
        or _extract_chart_specs(line)[1].strip() == ""
    )


def _clean_reply(content: str) -> str:
    """The reply as the user should read it: marker lines removed, everything
    else (code blocks, spacing) left exactly as streamed."""
    lines: List[Optional[str]] = content.split("\n")
    removed = False
    for i, line in enumerate(lines):
        if _is_marker_line(line):
            lines[i] = None
            removed = True
    if not removed:
        return content

    # A model sometimes wraps CHART_JSON in a code fence; once the marker is
    # gone that fence is empty and would render as a blank code box. Drop only
    # fences that held a removed marker, never an empty block the model wrote.
    i = 0
    while i < len(lines):
        line = lines[i]
        if line is not None and line.lstrip().startswith("```"):
            j = i + 1
            held_marker = False
            while j < len(lines) and (lines[j] is None or not lines[j].strip()):
                held_marker = held_marker or lines[j] is None
                j += 1
            if held_marker and j < len(lines) and lines[j].strip() == "```":
                for k in range(i, j + 1):
                    lines[k] = None
                i = j + 1
                continue
        i += 1

    # Collapse only the blank runs a removal created: a run of blank lines that
    # contains a removed line becomes one blank line (or nothing at either end).
    out: List[str] = []
    i = 0
    while i < len(lines):
        if lines[i] is None or not lines[i].strip():
            j = i
            had_removed = False
            while j < len(lines) and (lines[j] is None or not lines[j].strip()):
                had_removed = had_removed or lines[j] is None
                j += 1
            if had_removed:
                if out and j < len(lines):
                    out.append("")
            else:
                out.extend(lines[i:j])
            i = j
        else:
            out.append(lines[i])
            i += 1
    return "\n".join(out)


def _iso(dt: Optional[datetime]) -> Optional[str]:
    return dt.isoformat() if dt else None


def turn_to_payload(turn: ChatTurn) -> Dict[str, Any]:
    return {
        "id": turn.id,
        "session_id": turn.session_id,
        "status": turn.status,
        "last_thinking_status": turn.last_thinking_status,
        "error_message": user_facing_error(turn.error_message),
        "created_at": _iso(turn.created_at),
        "updated_at": _iso(turn.updated_at),
    }


def get_turn_for_user(db: Session, turn_id: int, user_id: int) -> Optional[ChatTurn]:
    turn = db.get(ChatTurn, turn_id)
    if turn is None or turn.user_id != user_id:
        return None
    return turn


def get_active_turn_for_session(db: Session, session_id: int, user_id: int) -> Optional[ChatTurn]:
    return (
        db.query(ChatTurn)
        .filter(
            ChatTurn.session_id == session_id,
            ChatTurn.user_id == user_id,
            ChatTurn.status == "running",
        )
        .order_by(ChatTurn.created_at.desc())
        .first()
    )


class ChatTurnService:
    # Every service in this process, so a turn owned by one instance counts as
    # live when another (or delete_session_for_user) looks at its row.
    _instances: "weakref.WeakSet[ChatTurnService]" = weakref.WeakSet()

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._workers = ThreadPoolExecutor(max_workers=4, thread_name_prefix="chat-turn")
        self._slots = threading.BoundedSemaphore(8)
        self._subscribers: dict[int, list[queue.Queue[Optional[Dict[str, Any]]]]] = {}
        # Turns this process still owns: added in prepare_turn before the
        # "running" row is committed, removed once the worker (or the path
        # that refused to start one) is done with it.
        self._live_turns: set[int] = set()
        # What prepare_turn saved for each turn not yet handed to run_turn_*:
        # (ids of the request's ChatMessage rows, id of the session it created
        # or None). A turn refused for capacity, or that never starts, undoes
        # them, so a retry (as the 503 asks) neither leaves an empty session
        # behind nor repeats the question in the agent's history.
        self._turn_writes: dict[int, tuple[List[int], Optional[int]]] = {}
        ChatTurnService._instances.add(self)

    @classmethod
    def has_live_worker_in_process(cls, turn_id: int) -> bool:
        return any(turn_id in service._live_turns for service in list(cls._instances))

    def _release_live(self, turn_id: int) -> None:
        with self._lock:
            self._live_turns.discard(turn_id)

    def fail_dead_turns(
        self, db: Session, user_id: int, session_id: int | None = None,
    ) -> None:
        """Fail "running" turns of the user that no worker here owns, releasing their hold.

        Limited to one session when ``session_id`` is given (new turn, session
        delete); over every session otherwise (account deletion).

        The backend is one process, so such a turn can never finish: its failure
        write was lost. Without this it blocks new turns and deletion with 409
        and keeps its reserved tokens until recover_interrupted_work at restart.
        Account deletion (own and admin) refuses while any turn is "running",
        and the admin never opens that user's chat, so nothing else would clear
        a dead turn there before a restart.

        Commits (or rolls back) ``db``, so account deletion must call it before
        taking the deletion row lock. A write that fails here is logged and the
        turn is left for the caller's usual 409.
        """
        query = db.query(ChatTurn.id).filter(
            ChatTurn.user_id == user_id,
            ChatTurn.status == "running",
        )
        if session_id is not None:
            query = query.filter(ChatTurn.session_id == session_id)
        running_ids = [row.id for row in query.all()]
        for turn_id in running_ids:
            self.fail_dead_turn(db, turn_id)

    def fail_dead_turn(self, db: Session, turn_id: int) -> bool:
        """Fail one "running" turn if no worker here owns it; True if it was failed.

        Used by the GET poll routes too, which would otherwise report such a
        turn as "running" forever and keep the frontend polling with send
        disabled. A failed write is logged and rolled back, never raised, so a
        read never errors because of this cleanup.
        """
        if self.has_live_worker_in_process(turn_id):
            return False
        try:
            self._fail_turn(db, turn_id, STALE_TURN_MESSAGE)
            return True
        except Exception:
            logger.exception("Failed to clear stale chat turn turn_id=%s", turn_id)
            db.rollback()
            return False

    def subscribe(self, turn_id: int) -> queue.Queue[Optional[Dict[str, Any]]]:
        q: queue.Queue[Optional[Dict[str, Any]]] = queue.Queue()
        with self._lock:
            self._subscribers.setdefault(turn_id, []).append(q)
        return q

    def unsubscribe(self, turn_id: int, q: queue.Queue[Optional[Dict[str, Any]]]) -> None:
        with self._lock:
            subscribers = self._subscribers.get(turn_id)
            if not subscribers:
                return
            self._subscribers[turn_id] = [item for item in subscribers if item is not q]
            if not self._subscribers[turn_id]:
                self._subscribers.pop(turn_id, None)

    def _publish(self, turn_id: int, payload: Optional[Dict[str, Any]]) -> None:
        with self._lock:
            subscribers = list(self._subscribers.get(turn_id, []))
            if payload is None:
                self._subscribers.pop(turn_id, None)
        for q in subscribers:
            try:
                q.put_nowait(payload)
            except Exception:
                logger.debug("Dropping chat turn event for turn_id=%s", turn_id, exc_info=True)

    def prepare_turn(
        self,
        *,
        user_id: int,
        body_messages: List[Dict[str, str]],
        session_id: Optional[int],
    ) -> tuple[int, int, List[Dict[str, str]]]:
        # The router already validates this; repeated here so any other caller
        # cannot reserve tokens for a turn with no question to answer.
        if not body_messages or body_messages[-1].get("role", "user") != "user":
            raise ChatInvalidMessages("The last message must have role 'user'")
        db = SessionLocal()
        turn_id: Optional[int] = None
        try:
            if session_id is not None:
                self.fail_dead_turns(db, user_id=user_id, session_id=session_id)
            token_service.ensure_user_balance(user_id, db)
            lock_user_row(db, user_id)
            balance = token_service.get_balance_from_ledger(user_id, db)
            session = get_session_for_user(db, session_id, user_id) if session_id is not None else None
            if session_id is not None and session is None:
                raise ValueError("Session not found")
            if session is not None and get_active_turn_for_session(db, session.id, user_id):
                raise ChatTurnConflict("A turn is already running in this session")
            created_session = session is None
            if session is None:
                session = create_session_for_user(db, user_id)
                db.flush()

            history = [{"role": m.role, "content": m.content} for m in session.messages]
            next_sort_order = (
                db.query(func.max(ChatMessage.sort_order))
                .filter(ChatMessage.session_id == session.id)
                .scalar()
            )
            base_sort_order = (next_sort_order if next_sort_order is not None else -1) + 1
            user_message_id: Optional[int] = None
            saved_message_ids: List[int] = []
            for i, message in enumerate(body_messages):
                role = message.get("role", "user")
                content = message.get("content", "")
                saved = save_user_message(db, session.id, content, base_sort_order + i, role=role)
                saved_message_ids.append(saved.id)
                if role == "user":
                    user_message_id = saved.id
                history.append({"role": role, "content": content})

            first_user = next((m for m in body_messages if m.get("role", "user") == "user"), None)
            update_session_after_messages(
                db,
                session.id,
                first_user_content=first_user.get("content") if first_user else None,
            )

            turn = ChatTurn(
                session_id=session.id,
                user_id=user_id,
                status="running",
                user_message_id=user_message_id,
            )
            db.add(turn)
            db.flush()
            # Live before the row is committed, so no other request ever sees
            # this turn "running" without an owner and fails it as dead.
            turn_id = turn.id
            with self._lock:
                self._live_turns.add(turn_id)
            reserve = min(balance, max(1, int(os.environ.get("CHAT_MAX_PLATFORM_TOKENS", "20"))))
            if reserve < 1 or token_service.record_transaction(
                user_id, -reserve, "chat_reserve", db, commit=False,
                related_entity_type="chat_turn", related_entity_id=turn.id,
            ) is None:
                raise InsufficientChatBalance("Insufficient token balance for this turn")
            db.add(ChatReservation(turn_id=turn.id, user_id=user_id, amount=reserve))
            db.commit()
            with self._lock:
                self._turn_writes[turn.id] = (
                    saved_message_ids, session.id if created_session else None,
                )
            return turn.id, session.id, history
        except Exception:
            db.rollback()
            if turn_id is not None:
                self._release_live(turn_id)
            raise
        finally:
            db.close()

    def run_turn_async(
        self,
        *,
        turn_id: int,
        session_id: int,
        user_id: int,
        messages: List[Dict[str, str]],
        context: Optional[Dict[str, Any]],
    ) -> Optional[Dict[str, Any]]:
        """Start the turn on a worker; returns the refusal payload if it can't start.

        Both refusals (every slot busy, or the worker pool refusing the job
        during shutdown or a redeploy) have already deleted the turn (and the
        session it created), so the stream route must answer 503 or 500
        instead of sending a ``started`` event with ids that no longer exist.
        Returns None once the turn is running on a worker.
        """
        writes = self._pop_turn_writes(turn_id)
        if not self._slots.acquire(blocking=False):
            return self._refuse_turn(turn_id, CAPACITY_FULL_MESSAGE, publish=True, undo=writes)
        try:
            future = self._workers.submit(self._execute_turn, **{
                "turn_id": turn_id,
                "session_id": session_id,
                "user_id": user_id,
                "messages": messages,
                "context": context,
                "publish_events": True,
            })
            future.add_done_callback(lambda _future: self._slots.release())
        except Exception:
            self._slots.release()
            return self._refuse_turn(turn_id, UNABLE_TO_START_MESSAGE, publish=True, undo=writes)
        return None

    def run_turn_sync(
        self,
        *,
        turn_id: int,
        session_id: int,
        user_id: int,
        messages: List[Dict[str, str]],
        context: Optional[Dict[str, Any]],
    ) -> Dict[str, Any]:
        writes = self._pop_turn_writes(turn_id)
        if not self._slots.acquire(blocking=False):
            return self._refuse_turn(turn_id, CAPACITY_FULL_MESSAGE, publish=False, undo=writes)
        try:
            try:
                future = self._workers.submit(
                    self._execute_turn, turn_id=turn_id, session_id=session_id,
                    user_id=user_id, messages=messages, context=context, publish_events=False,
                )
            except Exception:
                return self._refuse_turn(turn_id, UNABLE_TO_START_MESSAGE, publish=False, undo=writes)
            try:
                return future.result()
            except Exception:
                # The worker ran, so the question is already part of the
                # conversation: fail the turn but keep its messages.
                return self._refuse_turn(turn_id, UNABLE_TO_START_MESSAGE, publish=False)
        finally:
            self._slots.release()
            self._release_live(turn_id)

    def _pop_turn_writes(self, turn_id: int) -> Optional[tuple[List[int], Optional[int]]]:
        with self._lock:
            return self._turn_writes.pop(turn_id, None)

    def _refuse_turn(
        self,
        turn_id: int,
        message: str,
        *,
        publish: bool,
        undo: Optional[tuple[List[int], Optional[int]]] = None,
    ) -> Dict[str, Any]:
        """Fail a turn that never got a worker; ``publish`` ends any stream subscribers.

        Frees the live entry even if the failure write raises, so the row is
        left to fail_dead_turns instead of being held "live" forever. ``undo``
        (recorded by prepare_turn) removes the request's messages and the
        session it created, after the refund is committed.
        """
        try:
            with SessionLocal() as db:
                payload = self._fail_turn(db, turn_id, message)
                if undo is not None:
                    self._undo_turn_writes(db, turn_id, *undo)
                if publish:
                    self._publish(turn_id, payload)
                    self._publish(turn_id, None)
                return payload
        finally:
            self._release_live(turn_id)

    def _undo_turn_writes(
        self, db: Session, turn_id: int, message_ids: List[int], created_session_id: Optional[int],
    ) -> None:
        """Delete what prepare_turn saved for a turn that never ran; never raises.

        Runs after _fail_turn committed the refund, so a failure here only
        leaves the stray rows behind, never a held reservation.
        """
        try:
            turn = db.get(ChatTurn, turn_id)
            if turn is None or turn.status != "failed":
                return
            # Set by hand: SQLite runs without FK enforcement, so ON DELETE
            # SET NULL would leave the turn pointing at a deleted row.
            turn.user_message_id = None
            db.flush()
            if message_ids:
                db.query(ChatMessage).filter(
                    ChatMessage.id.in_(message_ids),
                    ChatMessage.session_id == turn.session_id,
                ).delete(synchronize_session=False)
            if created_session_id is not None and created_session_id == turn.session_id:
                has_other_messages = db.query(ChatMessage.id).filter(
                    ChatMessage.session_id == created_session_id,
                ).first() is not None
                session = db.get(ChatSession, created_session_id)
                if session is not None and not has_other_messages:
                    # Its turns (just this failed one) go with it.
                    db.delete(session)
            db.commit()
        except Exception:
            logger.exception("Failed to remove messages of refused chat turn turn_id=%s", turn_id)
            db.rollback()

    def _set_turn_state(
        self,
        db: Session,
        turn_id: int,
        *,
        status: Optional[str] = None,
        last_thinking_status: Optional[str] = None,
        error_message: Optional[str] = None,
        assistant_message_id: Optional[int] = None,
    ) -> None:
        turn = db.get(ChatTurn, turn_id)
        if turn is None or turn.status != "running":
            return
        if status is not None:
            turn.status = status
        turn.last_thinking_status = last_thinking_status
        turn.error_message = error_message
        if assistant_message_id is not None:
            turn.assistant_message_id = assistant_message_id
        turn.updated_at = datetime.utcnow()
        db.flush()

    def _complete_turn(
        self,
        *,
        db: Session,
        turn_id: int,
        session_id: int,
        user_id: int,
        content: str,
        tokens_used: Optional[int],
        model_metadata: Optional[Dict[str, Any]],
        tools_called: Optional[int],
        tool_calls: List[Dict[str, Any]],
        skill_events: List[Dict[str, Any]],
        charts: List[Dict[str, Any]],
        follow_up_questions: Optional[List[str]],
        usage_estimated: bool = False,
    ) -> Dict[str, Any]:
        # A turn whose provider reported no usage has no real LLM token count. Owner
        # decision (2026-11-17): bill the hold reserved for the turn rather than a
        # guess, and say so on the ledger row instead of inventing llm_tokens/cost.
        usage_estimated = usage_estimated or tokens_used is None
        lock_user_row(db, user_id)
        turn = db.get(ChatTurn, turn_id, populate_existing=True)
        if not turn or turn.status != "running" or turn.user_id != user_id or turn.session_id != session_id:
            raise RuntimeError("Chat turn is no longer active for this session")
        reservation = db.get(ChatReservation, turn_id, populate_existing=True)
        if usage_estimated:
            charge = reservation.amount if reservation is not None else 0
            model_metadata = {**(model_metadata or {}), "usage_estimated": True}
        else:
            charge = token_service.llm_tokens_to_platform_tokens(tokens_used)
        # Saved on the message so chat history (after a reload, or via the session
        # detail API) shows what the ledger actually charged. A hold-billed turn has
        # no total_tokens to recompute the charge from.
        model_metadata = {**(model_metadata or {}), "platform_tokens_charged": charge}
        if reservation is None or reservation.settled or charge > reservation.amount:
            raise RuntimeError("Chat settlement failed: no sufficient unsettled reservation")
        next_sort_order = (
            db.query(func.max(ChatMessage.sort_order))
            .filter(ChatMessage.session_id == session_id)
            .scalar()
        )
        sort_order = (next_sort_order if next_sort_order is not None else -1) + 1

        # The streamed tokens still hold the CHART_JSON / FOLLOW_UP_JSON marker lines;
        # the charts and follow-ups were already pulled out as their own events. API
        # callers of POST /api/chat (and the session history) used to get those raw
        # lines in the reply, while the system prompt and SKILL.md promise a clean one.
        content = _clean_reply(content)

        assistant_message = save_assistant_message(
            db,
            session_id,
            content,
            sort_order,
            model_metadata=model_metadata,
            tools_called=tools_called,
            tool_calls=tool_calls or None,
            skill_events=skill_events or None,
            charts=charts or None,
            follow_up_questions=follow_up_questions,
        )

        token_service.record_transaction(user_id, reservation.amount, "chat_release", db, commit=False,
            related_entity_type="chat_turn", related_entity_id=turn_id)
        model_name = str(model_metadata.get("model")) if model_metadata and model_metadata.get("model") else None
        if usage_estimated:
            logger.warning(
                "Chat turn reported no LLM usage; billing the reserved hold turn_id=%s user_id=%s hold=%s",
                turn_id, user_id, charge,
            )
            deducted = token_service.record_transaction(
                user_id,
                -charge,
                "chat_cost",
                db,
                llm_tokens=None,
                related_entity_type="chat_message",
                related_entity_id=assistant_message.id,
                metadata={
                    "conversion_rate": token_service.LLM_TOKENS_PER_PLATFORM_TOKEN,
                    "model": model_name,
                    "estimated": True,
                    "basis": "reserved_hold",
                },
                description=f"Chat message (usage not reported; billed reserved hold of {charge} platform tokens)",
                commit=False,
            ) is not None
        else:
            deducted = token_service.deduct_for_chat(
                user_id,
                tokens_used,
                db,
                chat_message_id=assistant_message.id,
                model=model_name,
                input_tokens=int(model_metadata.get("input_tokens")) if model_metadata and model_metadata.get("input_tokens") is not None else None,
                output_tokens=int(model_metadata.get("output_tokens")) if model_metadata and model_metadata.get("output_tokens") is not None else None,
                commit=False,
            )
        if not deducted:
            db.rollback()
            raise RuntimeError("Chat settlement could not be committed")
        reservation.settled = True

        update_session_after_messages(db, session_id)
        self._set_turn_state(
            db,
            turn_id,
            status="completed",
            last_thinking_status=None,
            error_message=None,
            assistant_message_id=assistant_message.id,
        )
        db.commit()

        balance = token_service.get_balance(user_id, db)
        return {
            "type": "done",
            "turn_id": turn_id,
            "session_id": session_id,
            # null, not 0 or a made-up count, when usage was never reported; a 0 reads
            # as "free turn" while the user was actually billed the hold.
            "tokens_used": None if usage_estimated else tokens_used,
            "platform_tokens_used": charge,
            "usage_estimated": usage_estimated,
            "balance": balance,
            "tools_called": tools_called or 0,
            "follow_up_questions": follow_up_questions or [],
            "llm_usage": model_metadata or None,
            "charts": charts or None,
            "content": content,
        }

    def _fail_turn(self, db: Session, turn_id: int, error_message: str) -> Dict[str, Any]:
        db.rollback()
        turn = db.get(ChatTurn, turn_id)
        if turn is not None:
            lock_user_row(db, turn.user_id)
            db.refresh(turn)
        reservation = db.get(ChatReservation, turn_id, populate_existing=True)
        if reservation and not reservation.settled:
            token_service.record_transaction(reservation.user_id, reservation.amount, "chat_release", db,
                commit=False, related_entity_type="chat_turn", related_entity_id=turn_id)
            reservation.settled = True
        self._set_turn_state(
            db,
            turn_id,
            status="failed",
            last_thinking_status=None,
            error_message=error_message,
        )
        db.commit()
        return {
            "type": "error",
            "turn_id": turn_id,
            # The raw text is stored above for admins; the user gets the safe text.
            "content": user_facing_error(error_message),
        }

    def _execute_turn(
        self,
        *,
        turn_id: int,
        session_id: int,
        user_id: int,
        messages: List[Dict[str, str]],
        context: Optional[Dict[str, Any]],
        publish_events: bool,
    ) -> Dict[str, Any]:
        db = SessionLocal()
        acc_content: List[str] = []
        acc_tool_calls: List[Dict[str, Any]] = []
        acc_charts: List[Dict[str, Any]] = []
        acc_skill_events: List[Dict[str, Any]] = []
        pending_skill_steps: List[Dict[str, Any]] = []
        last_thinking_status: Optional[str] = None
        final_payload: Optional[Dict[str, Any]] = None

        try:
            reservation = db.get(ChatReservation, turn_id)
            if reservation is None or reservation.settled:
                raise RuntimeError("Chat turn has no active reservation")
            context = dict(context or {})
            context["max_llm_tokens"] = reservation.amount * token_service.LLM_TOKENS_PER_PLATFORM_TOKEN
            db.commit()
            stream = get_chat_service().chat_stream(messages, user_id=user_id, db=db, context=context)
            for raw_event in stream:
                payload = _parse_sse_event(raw_event)
                if payload is None:
                    continue

                payload["turn_id"] = turn_id
                payload["session_id"] = session_id
                event_type = payload.get("type")

                if event_type == "thinking":
                    last_thinking_status = payload.get("content")
                    self._set_turn_state(
                        db,
                        turn_id,
                        status="running",
                        last_thinking_status=last_thinking_status,
                        error_message=None,
                    )
                    db.commit()
                elif event_type == "token" and payload.get("content"):
                    acc_content.append(payload["content"])
                elif event_type == "tool_call" and payload.get("name"):
                    acc_tool_calls.append(
                        {
                            "name": payload.get("name", ""),
                            "input": payload.get("input", ""),
                            "output": payload.get("output", ""),
                        }
                    )
                elif event_type == "chart" and payload.get("spec"):
                    acc_charts.append(payload["spec"])
                elif event_type == "skill_step":
                    pending_skill_steps.append(
                        {
                            "tool": payload.get("tool", ""),
                            "input": payload.get("input", ""),
                            "output": payload.get("output", ""),
                            "ok": payload.get("ok", True),
                        }
                    )
                elif event_type == "skill_done" and payload.get("name"):
                    acc_skill_events.append(
                        {"name": payload.get("name"), "steps": list(pending_skill_steps)}
                    )
                    pending_skill_steps = []
                elif event_type == "error":
                    raise RuntimeError(payload.get("content") or "Chat turn failed")
                elif event_type == "done":
                    final_payload = self._complete_turn(
                        db=db,
                        turn_id=turn_id,
                        session_id=session_id,
                        user_id=user_id,
                        content="".join(acc_content),
                        tokens_used=payload.get("tokens_used"),
                        usage_estimated=bool(payload.get("usage_estimated")),
                        model_metadata=payload.get("llm_usage"),
                        tools_called=payload.get("tools_called"),
                        tool_calls=acc_tool_calls,
                        skill_events=acc_skill_events,
                        charts=acc_charts,
                        follow_up_questions=payload.get("follow_up_questions"),
                    )
                    break

                if publish_events:
                    self._publish(turn_id, payload)

            if final_payload is None:
                raise RuntimeError("Chat turn ended without a completion event")

            if publish_events:
                self._publish(turn_id, final_payload)
            return final_payload
        except Exception as exc:
            logger.exception("Chat turn failed turn_id=%s", turn_id)
            error_payload = self._fail_turn_with_retries(db, turn_id, str(exc))
            if publish_events:
                self._publish(turn_id, error_payload)
            return error_payload
        finally:
            if publish_events:
                self._publish(turn_id, None)
            db.close()
            # After this, a turn still "running" (all failure writes lost) is
            # failed as dead by the next prepare_turn or session delete.
            self._release_live(turn_id)

    def _fail_turn_with_retries(self, db: Session, turn_id: int, error_message: str) -> Dict[str, Any]:
        # On the stream path nobody reads the worker's Future, so one lost write
        # (SQLite "database is locked") used to leave the turn "running" with its
        # tokens held, and the session refusing turns and deletion until a restart.
        for attempt, delay in enumerate((0.0,) + _FAIL_WRITE_RETRY_DELAYS):
            if delay:
                time.sleep(delay)
            try:
                if attempt == 0:
                    return self._fail_turn(db, turn_id, error_message)
                # The first session may be left unusable by the failed write.
                with SessionLocal() as retry_db:
                    return self._fail_turn(retry_db, turn_id, error_message)
            except Exception:
                logger.exception(
                    "Failed to persist chat turn failure turn_id=%s attempt=%s", turn_id, attempt + 1,
                )
        logger.error(
            "Gave up persisting chat turn failure turn_id=%s; the next turn or delete in its session clears it",
            turn_id,
        )
        return {"type": "error", "turn_id": turn_id, "content": user_facing_error(error_message)}


_chat_turn_service: Optional[ChatTurnService] = None


def get_chat_turn_service() -> ChatTurnService:
    global _chat_turn_service
    if _chat_turn_service is None:
        _chat_turn_service = ChatTurnService()
    return _chat_turn_service
