"""Recover interrupted operations before a single-instance server accepts traffic."""
import logging
from datetime import datetime, timedelta
from models.db_models import AnalysisJob, ChatReservation, ChatTurn, Execution, Usage
from services import token_service

logger = logging.getLogger(__name__)


def recover_interrupted_work():
    from database import SessionLocal
    from services.data_cache import clear_stop_requested, delete_analysis_status
    with SessionLocal() as db:
        interrupted = db.query(Execution).filter(Execution.status.in_(['queued', 'running'])).all()
        for execution in interrupted:
            execution.status = 'failed'
            execution.error_message = 'Server restarted before this operation completed. Any charge is refunded.'
            execution.completed_at = datetime.utcnow()
        for job in db.query(AnalysisJob).filter(AnalysisJob.active_key.isnot(None)):
            job.active_key = None
        ids = [row.id for row in interrupted]
        db.commit()
    for run_id in ids:
        delete_analysis_status('ticker', run_id)
        clear_stop_requested(run_id)
    reconcile_failed_charges()
    with SessionLocal() as db:
        for reservation in db.query(ChatReservation).filter_by(settled=False).all():
            token_service.record_transaction(reservation.user_id, reservation.amount, 'chat_release', db,
                commit=False, related_entity_type='chat_turn', related_entity_id=reservation.turn_id)
            reservation.settled = True
        for turn in db.query(ChatTurn).filter_by(status='running').all():
            turn.status = 'failed'
            turn.error_message = 'Server restarted. Reserved tokens were released.'
        db.commit()


# A failure is normally refunded right away or on the next 2-minute pass, so only
# a long outage could leave one behind. 7 days covers that with a wide margin
# while keeping the scan size bounded by recent traffic, not by all history.
RECONCILE_WINDOW = timedelta(days=7)


def reconcile_failed_charges():
    from database import SessionLocal
    cutoff = datetime.utcnow() - RECONCILE_WINDOW
    with SessionLocal() as db:
        already_refunded = db.query(Usage.id).filter(
            Usage.related_entity_type == 'execution',
            Usage.related_entity_id == Execution.id,
            Usage.transaction_type == 'refund').exists()
        failed = [(r.id, r.execution_type) for r in db.query(Execution.id, Execution.execution_type).filter(
            Execution.status == 'failed', Execution.created_at >= cutoff, ~already_refunded)]
    for run_id, kind in failed:
        # One bad row must not stop the sweep for every run after it.
        try:
            with SessionLocal() as db:
                if kind == 'ticker':
                    token_service.refund_for_failed_execution(run_id, db)
                elif kind in ('daily_digest', 'weekly_digest'):
                    token_service.refund_for_failed_digest(run_id, db)
        except Exception:
            logger.exception('Refund sweep failed for execution %s (%s); continuing', run_id, kind)
