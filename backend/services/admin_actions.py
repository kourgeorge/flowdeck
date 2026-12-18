"""Transactional administrative mutations; callers translate domain errors to HTTP."""
import json

from sqlalchemy import text

from models.db_models import AnalysisJob, ChatTurn, Execution, Usage, User
from services import token_service


class AdminConflict(ValueError):
    pass


def grant_tokens(db, user_id: int, actor_id: int, amount: int, request_id: str, reason: str) -> int:
    db.execute(text("UPDATE users SET id=id WHERE id=:id"), {"id": user_id})
    if db.get(User, user_id) is None:
        raise LookupError("User not found")
    key = f"admin_grant:{actor_id}:{request_id}"
    previous = db.query(Usage).filter_by(operation_key=key).first()
    metadata = {"actor_id": actor_id, "reason": reason}
    if previous and (previous.user_id != user_id or previous.amount != amount
                     or json.loads(previous.metadata_json or '{}') != metadata):
        raise AdminConflict("Request ID was already used for a different grant")
    token_service.ensure_user_balance(user_id, db, commit=False)
    result = token_service.record_transaction(user_id, amount, "admin_adjustment", db,
        operation_key=key, metadata=metadata, description=reason, commit=False)
    if result is None:
        raise RuntimeError("Token grant could not be recorded")
    balance = token_service.get_balance_from_ledger(user_id, db)
    db.commit()
    return balance


def _settle_failed_execution(db, execution):
    if execution.status != "failed":
        return
    charges = db.query(Usage).filter(Usage.related_entity_type == "execution",
        Usage.related_entity_id == execution.id, Usage.transaction_type.in_(["analysis_cost", "digest_cost"]),
        Usage.amount < 0).all()
    for charge in charges:
        refund = token_service.record_transaction(charge.user_id, -charge.amount, "refund", db,
            related_entity_type="execution", related_entity_id=execution.id,
            metadata={"reason": "failed_execution_admin_deletion"}, commit=False)
        if refund is None:
            raise AdminConflict("Failed execution must be refunded before deletion")


def _require_terminal(db, execution):
    if execution.status not in ("completed", "failed") or db.query(AnalysisJob).filter(
        AnalysisJob.execution_id == execution.id, AnalysisJob.active_key.isnot(None)).first():
        raise AdminConflict("Stop this analysis and wait for it to finish before deleting it")


def delete_analysis(db, execution_id: int):
    db.execute(text("UPDATE executions SET id=id WHERE id=:id"), {"id": execution_id})
    execution = db.query(Execution).filter_by(id=execution_id).populate_existing().first()
    if execution is None:
        raise LookupError("Analysis not found")
    _require_terminal(db, execution)
    _settle_failed_execution(db, execution)
    db.delete(execution)
    db.commit()


_ADMIN_MESSAGES = {
    "running_analysis": "Stop this analysis and wait for it to finish before deleting it",
    "running_chat": "Wait for this user's active chat to finish before deleting the account",
    "last_admin": "The last administrator cannot be deleted",
}
OWN_ACCOUNT_RUNNING_ANALYSIS_MESSAGE = (
    "One of your analyses is still running. Wait for it to finish, then delete your account."
)
_OWN_ACCOUNT_MESSAGES = {
    # Users have no stop route (only admins do), so don't tell them to stop it.
    "running_analysis": OWN_ACCOUNT_RUNNING_ANALYSIS_MESSAGE,
    "running_chat": "Wait for your active chat to finish before deleting your account",
    "last_admin": "The last administrator cannot delete their account",
}


def fail_dead_chat_turns(db, user_id: int) -> None:
    """Clear "running" chat turns no worker owns, so they don't block deletion with 409.

    Must run before prepare_user_deletion: it commits or rolls back, which
    would drop that function's row lock. Imported here to keep admin_actions
    importable without the chat stack.
    """
    from services.chat_turn_service import get_chat_turn_service
    get_chat_turn_service().fail_dead_turns_for_user(db, user_id)


def prepare_user_deletion(db, user_id: int, *, own_account: bool = False):
    """Run every check that must pass before a user row may be deleted.

    Deleting the user cascades to their executions, the AnalysisJob holding
    the one-run lock and running ChatTurn rows, while the worker thread keeps
    paying for LLM calls with nobody left to bill. So both the admin delete and
    the user's own DELETE /api/auth/account refuse until that work is finished.
    Leaves the deletion and commit to the caller; on refusal nothing is changed
    (the caller rolls back the row lock).
    """
    messages = _OWN_ACCOUNT_MESSAGES if own_account else _ADMIN_MESSAGES
    # Serialize last-admin checks as well as cascading work/ledger changes.
    db.execute(text("UPDATE users SET id=id WHERE is_admin=true OR id=:id"), {"id": user_id})
    user = db.query(User).filter_by(id=user_id).populate_existing().first()
    if user is None:
        raise LookupError("User not found")
    if user.is_admin and db.query(User).filter_by(is_admin=True).count() <= 1:
        raise AdminConflict(messages["last_admin"])
    executions = db.query(Execution).filter_by(creator_id=user_id).all()
    for execution in executions:
        try:
            _require_terminal(db, execution)
        except AdminConflict:
            raise AdminConflict(messages["running_analysis"]) from None
    if db.query(ChatTurn).filter_by(user_id=user_id, status="running").first():
        raise AdminConflict(messages["running_chat"])
    for execution in executions:
        _settle_failed_execution(db, execution)
    return user


def delete_user(db, user_id: int, actor_id: int):
    if user_id == actor_id:
        raise AdminConflict("You cannot delete your own administrator account")
    fail_dead_chat_turns(db, user_id)
    user = prepare_user_deletion(db, user_id)
    db.delete(user)
    db.commit()
