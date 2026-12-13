"""Snapshot usage alongside its source transaction, without retaining content."""
import json
import math

from sqlalchemy import select

from models.db_models import ChatMessage, ChatTurn, Execution, OperationCost, Report


def parse_metadata(raw):
    try:
        result = json.loads(raw) if isinstance(raw, str) else raw
        return result if isinstance(result, dict) else {}
    except (ValueError, TypeError):
        return {}


def number(value):
    try:
        result = float(value)
        return result if math.isfinite(result) and result >= 0 else 0.0
    except (ValueError, TypeError, OverflowError):
        return 0.0


def token_count(meta):
    return int(number(meta.get("total_tokens"))) if meta.get("total_tokens") is not None else (
        int(number(meta.get("input_tokens"))) + int(number(meta.get("output_tokens"))))


def cost_unknown(meta):
    """True when ai_engine could not price a call (cost_usd None for an unpriced model).

    Legacy rows without any cost key stay "0, known" as before; only an explicit None
    or an unknown_cost_calls count marks the cost as unknown.
    """
    return ("cost_usd" in meta and meta.get("cost_usd") is None) or bool(meta.get("unknown_cost_calls"))


def unknown_call_count(meta):
    """How many unpriced calls one item adds to a sum: 0 when its cost is known.

    An unknown cost is at least one unpriced call. A missing count, a hand-edited
    "x" or a negative stored value all count as 1, so a bad row (e.g. -3) cannot
    cancel out the real unpriced calls of the other rows it is summed with.
    """
    if not cost_unknown(meta):
        return 0
    try:
        return max(int(meta.get("unknown_cost_calls") or 1), 1)
    except (TypeError, ValueError, OverflowError):
        return 1


def known_cost(meta):
    """Best measured cost: the full cost, or the priced part of a partly-unknown one."""
    if meta.get("cost_usd") is None:
        if meta.get("known_cost_usd") is not None:
            return number(meta.get("known_cost_usd"))
        # analysis_report_helpers.apply_llm_usage stores cost_usd and per_call but not
        # known_cost_usd, so a mixed report would otherwise store its priced part as 0
        # while model_usage() still attributes it. Rebuild it from the priced calls.
        calls = meta.get("per_call")
        if isinstance(calls, list):
            return sum(number(c.get("cost_usd")) for c in calls
                       if isinstance(c, dict) and c.get("cost_usd") is not None)
    return number(meta.get("cost_usd"))


def display_cost(meta):
    """Cost to show a person: None (shown as "unknown") when any call was unpriced.

    known_cost() is right for sums and the NOT NULL column, but a lone 0.0 or a
    partial sum in a table cell reads as the real price of the report.
    """
    return None if cost_unknown(meta) else number(meta.get("cost_usd"))


def _part(model, provider, source, tokens):
    part = {"model": model, "provider": provider, "cost_usd": known_cost(source), "total_tokens": tokens}
    if cost_unknown(source):
        # The JSON can say what the NOT NULL cost column cannot: this 0 (or partial
        # sum) is not the real price, the model had no entry in the pricing table.
        part["cost_unknown"] = True
    return part


def model_usage(meta):
    """Use measured per-call usage; keep unmeasured legacy costs unattributed."""
    tokens = token_count(meta)
    config = meta.get("models_used") if isinstance(meta.get("models_used"), dict) else {}
    provider = str(meta.get("provider") or config.get("provider") or "unknown")
    calls = meta.get("per_call")
    parts = []
    if isinstance(calls, list):
        parts = [_part(str(c.get("model") or "unattributed"), str(c.get("provider") or provider),
                       c, token_count(c))
                 for c in calls if isinstance(c, dict)]
    used_cost, used_tokens = sum(p["cost_usd"] for p in parts), sum(p["total_tokens"] for p in parts)
    # An unknown total has no remainder to attribute; its known part is the per-call sum.
    cost = used_cost if cost_unknown(meta) and parts else known_cost(meta)
    if parts and used_cost <= cost + 0.000001 and used_tokens <= tokens:
        if cost - used_cost > 0.000001 or tokens > used_tokens:
            parts.append({"model": "unattributed", "provider": provider,
                          "cost_usd": max(0, cost - used_cost), "total_tokens": tokens - used_tokens})
        return parts
    model = meta.get("model")
    if not model and config.get("quick_think") == config.get("deep_think"):
        model = config.get("deep_think") or config.get("model")
    return [_part(str(model or "unattributed"), provider, meta, tokens)]


def _write(connection, values, meta, *, backfill=False):
    table = OperationCost.__table__
    key = values["source_key"]
    exists = connection.execute(select(table.c.source_key).where(table.c.source_key == key)).first()
    if exists and backfill:
        return
    # OperationCost.cost_usd is NOT NULL, so an unknown cost stores its priced part
    # (known_cost_usd) and model_usage_json flags the part that is missing.
    values.update(cost_usd=known_cost(meta), total_tokens=token_count(meta),
                  model_usage_json=json.dumps(model_usage(meta)))
    if exists:
        connection.execute(table.update().where(table.c.source_key == key).values(**values))
    else:
        connection.execute(table.insert().values(**values))


def capture_report(connection, report, *, backfill=False):
    ex = connection.execute(select(Execution.__table__).where(Execution.id == report.execution_id)).mappings().first()
    if not ex or ex["execution_type"] not in ("ticker", "daily_digest", "weekly_digest"):
        return
    _write(connection, {"source_key": f"execution:{ex['id']}:{report.report_type}",
        "operation_type": "analysis" if ex["execution_type"] == "ticker" else "digest",
        "operation_id": ex["id"], "user_id": ex["creator_id"],
        "subject": ex["subject_id"], "occurred_at": ex["created_at"]},
        parse_metadata(report.metadata_json), backfill=backfill)


def capture_turn(connection, turn, *, backfill=False):
    if turn.status != "completed" or not turn.assistant_message_id:
        return
    msg = connection.execute(select(ChatMessage.__table__).where(ChatMessage.id == turn.assistant_message_id)).mappings().first()
    if not msg or msg["role"] != "assistant":
        return
    _write(connection, {"source_key": f"chat:{turn.id}", "operation_type": "chat", "operation_id": turn.id,
        "user_id": turn.user_id, "subject": "Chat turn", "occurred_at": msg["created_at"]},
        parse_metadata(msg["model_metadata_json"]), backfill=backfill)


def backfill_cost_facts(engine):
    """Idempotent startup migration. Previously deleted content cannot be recovered."""
    from types import SimpleNamespace
    with engine.begin() as connection:
        connection.exec_driver_sql("CREATE TABLE IF NOT EXISTS schema_versions (version INTEGER PRIMARY KEY)")
        if connection.exec_driver_sql("SELECT 1 FROM schema_versions WHERE version=2").first():
            return
        # Stream metadata only, never report or conversation text.
        for row in connection.execute(select(Report.execution_id, Report.report_type, Report.metadata_json)).mappings():
            capture_report(connection, SimpleNamespace(**row), backfill=True)
        for row in connection.execute(select(ChatTurn.id, ChatTurn.user_id, ChatTurn.status,
                                             ChatTurn.assistant_message_id)).mappings():
            capture_turn(connection, SimpleNamespace(**row), backfill=True)
        connection.exec_driver_sql("INSERT INTO schema_versions(version) VALUES (2)")
