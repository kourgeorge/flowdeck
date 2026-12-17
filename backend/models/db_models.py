"""SQLAlchemy database models."""

from datetime import datetime
from sqlalchemy import (
    Boolean,
    Column,
    Date,
    DateTime,
    ForeignKey,
    Float,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import relationship
from sqlalchemy import event, text
import secrets

from database import Base


class EntitySequence(Base):
    """Persistent high-water marks for identities retained in the transaction ledger."""
    __tablename__ = "entity_sequences"
    name = Column(String(64), primary_key=True)
    last_id = Column(Integer, nullable=False, default=0)


class User(Base):
    __tablename__ = "users"

    id = Column(Integer, primary_key=True, autoincrement=True)
    auth_subject = Column(String(64), nullable=False, unique=True, default=lambda: secrets.token_urlsafe(32))
    email = Column(String(255), unique=True, nullable=False, index=True)
    name = Column(String(255), nullable=True)
    hashed_password = Column(String(255), nullable=True)  # Nullable for Google OAuth users
    google_id = Column(String(255), nullable=True, unique=True, index=True)  # Google user ID
    token_balance = Column(Integer, nullable=False, default=1000)
    is_admin = Column(Boolean, nullable=False, default=False)
    # Naive UTC. Login tokens issued before this are refused (auth.py).
    password_changed_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    updated_at = Column(DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)

    subscriptions = relationship("Subscription", back_populates="user", cascade="all, delete-orphan")
    profile = relationship("UserProfile", back_populates="user", uselist=False, cascade="all, delete-orphan")
    watchlist_updates = relationship("WatchlistUpdate", cascade="all, delete-orphan")


class UserProfile(Base):
    __tablename__ = "user_profiles"

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, unique=True, index=True)
    date_of_birth = Column(Date, nullable=True)
    persona_type = Column(String(32), nullable=True)
    experience_level = Column(String(32), nullable=True)
    risk_tolerance = Column(String(32), nullable=True)
    time_horizon = Column(String(32), nullable=True)
    primary_goal = Column(String(64), nullable=True)
    goals_json = Column(Text, nullable=True)
    constraints_json = Column(Text, nullable=True)
    preferred_style = Column(String(32), nullable=True)
    ai_memory_text = Column(Text, nullable=True)
    onboarding_completed_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    updated_at = Column(DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)

    user = relationship("User", back_populates="profile")


class Execution(Base):
    """One row per AI run; subject is generic (execution_type, subject_type, subject_id)."""
    __tablename__ = "executions"

    id = Column(Integer, primary_key=True, autoincrement=True)
    execution_type = Column(String(64), nullable=False, index=True)  # e.g. ticker, daily_digest
    subject_type = Column(String(32), nullable=False, index=True)  # e.g. ticker, user_date
    subject_id = Column(String(255), nullable=False, index=True)  # e.g. AAPL, 123:2025-03-13
    creator_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    earned_tokens = Column(Integer, nullable=False, default=0)
    status = Column(String(32), nullable=False, default="running", index=True)  # running | completed | failed
    error_message = Column(Text, nullable=True)
    completed_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)

    __table_args__ = (
        Index("idx_executions_type_subject", "execution_type", "subject_type", "subject_id"),
        Index("idx_executions_created_at", "created_at"),
    )


class Report(Base):
    __tablename__ = "reports"

    id = Column(Integer, primary_key=True, autoincrement=True)
    execution_id = Column(Integer, ForeignKey("executions.id", ondelete="CASCADE"), nullable=False, index=True)
    report_type = Column(String(64), nullable=False)  # market_report, sentiment_report, daily_digest, etc.
    content = Column(Text, nullable=True)
    metadata_json = Column(Text, nullable=True)  # JSON: score, score_label, key_takeaways, etc.
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)

    __table_args__ = (
        UniqueConstraint("execution_id", "report_type", name="uq_report_execution_type"),
        Index("idx_reports_execution_id", "execution_id"),
        Index("idx_reports_created_at", "created_at"),
    )


class ReportView(Base):
    """Unique views per run per viewer; used for rewarding creators and enforcing uniqueness."""
    __tablename__ = "report_views"

    id = Column(Integer, primary_key=True, autoincrement=True)
    execution_id = Column(Integer, ForeignKey("executions.id", ondelete="CASCADE"), nullable=False, index=True)
    viewer_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    viewed_at = Column(DateTime, nullable=False, default=datetime.utcnow)

    __table_args__ = (
        UniqueConstraint("execution_id", "viewer_id", name="uq_report_view_execution_viewer"),
        Index("idx_report_views_execution_id", "execution_id"),
    )


class Subscription(Base):
    __tablename__ = "subscriptions"

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    ticker = Column(String(32), nullable=False, index=True)
    email_updates = Column(Boolean, nullable=False, default=True)
    # The user's own "why I hold this" text. Only ever returned to its owner by
    # /api/subscriptions; never put it in prompts, emails, share links or public pages.
    note = Column(String(500), nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)

    user = relationship("User", back_populates="subscriptions")

    __table_args__ = (
        UniqueConstraint("user_id", "ticker", name="uq_subscription_user_ticker"),
    )


class ChatSession(Base):
    """One chat session per user; holds many messages."""
    __tablename__ = "chat_sessions"

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    title = Column(String(255), nullable=True)  # e.g. first user message snippet
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    updated_at = Column(DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)

    messages = relationship("ChatMessage", back_populates="session", cascade="all, delete-orphan", order_by="ChatMessage.sort_order")
    turns = relationship("ChatTurn", back_populates="session", cascade="all, delete-orphan", order_by="ChatTurn.created_at")

    __table_args__ = (
        Index("idx_chat_sessions_user_updated", "user_id", "updated_at"),
    )


class ChatMessage(Base):
    """One message in a chat session; assistant messages store token/tool metadata as JSON."""
    __tablename__ = "chat_messages"

    id = Column(Integer, primary_key=True, autoincrement=True)
    session_id = Column(Integer, ForeignKey("chat_sessions.id", ondelete="CASCADE"), nullable=False, index=True)
    role = Column(String(32), nullable=False)  # user | assistant
    content = Column(Text, nullable=False, default="")
    sort_order = Column(Integer, nullable=False, default=0)
    model_metadata_json = Column(Text, nullable=True)  # JSON: provider, input_tokens, output_tokens, total_tokens, cost_usd, per_call
    tools_called = Column(Integer, nullable=True)
    tool_calls_json = Column(Text, nullable=True)  # JSON array of {name, input, output}
    skill_events_json = Column(Text, nullable=True)
    charts_json = Column(Text, nullable=True)
    follow_up_questions_json = Column(Text, nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)

    session = relationship("ChatSession", back_populates="messages")

    __table_args__ = (
        Index("idx_chat_messages_session_id", "session_id"),
    )


class ChatTurn(Base):
    """Server-owned execution state for one chat turn."""
    __tablename__ = "chat_turns"

    id = Column(Integer, primary_key=True, autoincrement=True)
    session_id = Column(Integer, ForeignKey("chat_sessions.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    status = Column(String(32), nullable=False, default="running", index=True)  # running | completed | failed
    user_message_id = Column(Integer, ForeignKey("chat_messages.id", ondelete="SET NULL"), nullable=True)
    assistant_message_id = Column(Integer, ForeignKey("chat_messages.id", ondelete="SET NULL"), nullable=True)
    last_thinking_status = Column(Text, nullable=True)
    error_message = Column(Text, nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    updated_at = Column(DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)

    session = relationship("ChatSession", back_populates="turns", foreign_keys=[session_id])

    __table_args__ = (
        Index("idx_chat_turns_session_status", "session_id", "status"),
        Index("idx_chat_turns_user_created", "user_id", "created_at"),
    )


class ApiKey(Base):
    """API keys for programmatic access to FlowDeck."""
    __tablename__ = "api_keys"

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    user_subject = Column(String(64), nullable=True)
    key_hash = Column(String(255), unique=True, nullable=False, index=True)  # SHA256 hash of the key
    key_prefix = Column(String(16), nullable=False)  # First 8 chars for display (e.g., "fd_live_12345678")
    name = Column(String(255), nullable=False)  # User-friendly name (e.g., "Production Bot", "Dev Testing")
    last_used_at = Column(DateTime, nullable=True)
    is_active = Column(Boolean, nullable=False, default=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    expires_at = Column(DateTime, nullable=True)  # Optional expiration date

    __table_args__ = (
        Index("idx_api_keys_user_id", "user_id"),
        Index("idx_api_keys_key_hash", "key_hash"),
    )

    @staticmethod
    def generate_key() -> tuple[str, str]:
        """
        Generate a new API key and its hash.
        
        Returns:
            tuple: (full_key, key_hash) where full_key is "fd_live_..." and key_hash is SHA256
        """
        import hashlib
        # Generate 32 random bytes (256 bits) for strong security
        key_secret = secrets.token_urlsafe(32)
        full_key = f"fd_live_{key_secret}"
        # Hash the full key for storage
        key_hash = hashlib.sha256(full_key.encode()).hexdigest()
        return full_key, key_hash

    @staticmethod
    def hash_key(key: str) -> str:
        """Hash an API key for comparison."""
        import hashlib
        return hashlib.sha256(key.encode()).hexdigest()

class Usage(Base):
    """
    Transaction ledger for all token balance changes.
    Tracks both platform tokens (user balance) and LLM tokens (actual usage for chat).
    Uses polymorphic association to link to any related entity.
    """
    __tablename__ = "usage"

    id = Column(Integer, primary_key=True, autoincrement=True)
    operation_key = Column(String(255), nullable=True, unique=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    
    # Platform tokens (what users see and spend)
    amount = Column(Integer, nullable=False)  # Positive for credits, negative for debits
    balance_after = Column(Integer, nullable=False)  # Snapshot for verification
    
    # LLM tokens (for chat operations - tracks actual LLM usage)
    llm_tokens = Column(Integer, nullable=True)  # Raw LLM token count (input + output)
    
    transaction_type = Column(String(32), nullable=False, index=True)
    # Types: "initial_balance", "purchase", "analysis_cost", "digest_cost",
    #        "chat_cost", "view_reward", "refund", "admin_adjustment"
    
    # Generic reference to related entity (polymorphic association)
    related_entity_type = Column(String(32), nullable=True)  # e.g., "execution", "chat_message", "report", "digest"
    related_entity_id = Column(Integer, nullable=True)  # ID of the related entity
    
    # Metadata
    metadata_json = Column(Text, nullable=True)  # Store context: ticker, conversion_rate, model, etc.
    description = Column(String(255), nullable=True)  # Human-readable description
    
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    
    __table_args__ = (
        Index("idx_token_tx_user_created", "user_id", "created_at"),
        Index("idx_token_tx_type", "transaction_type"),
        Index("idx_token_tx_related_entity", "related_entity_type", "related_entity_id"),
    )


class OperationCost(Base):
    """Content-free usage facts, retained when an account or its content is deleted.

    A source is a report within an execution or an assistant turn. Report upserts
    refresh the same fact; they never create another operation. IDs intentionally
    have no cascading foreign keys and use the persistent entity sequences.
    """
    __tablename__ = "operation_costs"
    source_key = Column(String(255), primary_key=True)
    operation_type = Column(String(24), nullable=False)
    operation_id = Column(Integer, nullable=False)
    user_id = Column(Integer, nullable=False, index=True)
    subject = Column(String(255), nullable=False)
    occurred_at = Column(DateTime, nullable=False, index=True)
    cost_usd = Column(Float, nullable=False, default=0)
    total_tokens = Column(Integer, nullable=False, default=0)
    model_usage_json = Column(Text, nullable=False, default="[]")



class OAuthState(Base):
    __tablename__ = "oauth_states"
    nonce_hash = Column(String(64), primary_key=True)
    expires_at = Column(DateTime, nullable=False)


class PaymentOrder(Base):
    __tablename__ = "payment_orders"
    payment_id = Column(String(255), primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    package_id = Column(String(32), nullable=False)
    tokens = Column(Integer, nullable=False)
    amount = Column(String(32), nullable=False)
    currency = Column(String(3), nullable=False, default="USD")
    status = Column(String(32), nullable=False, default="created")
    payer_id = Column(String(255), nullable=True)
    error_message = Column(Text, nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    updated_at = Column(DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)


class ChatReservation(Base):
    __tablename__ = "chat_reservations"
    turn_id = Column(Integer, ForeignKey("chat_turns.id", ondelete="CASCADE"), primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    amount = Column(Integer, nullable=False)
    settled = Column(Boolean, nullable=False, default=False)


class AnalysisJob(Base):
    __tablename__ = "analysis_jobs"
    execution_id = Column(Integer, ForeignKey("executions.id", ondelete="CASCADE"), primary_key=True)
    active_key = Column(String(255), nullable=True, unique=True)
    parameters_json = Column(Text, nullable=False)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)


class EventMonitorCheck(Base):
    """When the event monitor last looked at a ticker, whatever the outcome.

    The monitor caps each run, and ordering by last completed analysis alone never moves
    a quiet ticker forward (it gets no new run), so the same head of the list was checked
    every day. This record is what lets the cap rotate, and it must survive restarts.
    """

    __tablename__ = "event_monitor_checks"
    ticker = Column(String(32), primary_key=True)
    last_checked_at = Column(DateTime, nullable=False)  # UTC


class WatchlistUpdate(Base):
    """Durable daily watchlist check and email delivery record."""

    __tablename__ = "watchlist_updates"

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    local_date = Column(String(10), nullable=False)
    status = Column(String(24), nullable=False, default="pending")
    attempts = Column(Integer, nullable=False, default=0)
    available_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    moves_json = Column(Text, nullable=True)
    article_json = Column(Text, nullable=True)
    error_message = Column(Text, nullable=True)
    sent_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    updated_at = Column(DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)

    __table_args__ = (
        UniqueConstraint("user_id", "local_date", name="uq_watchlist_update_user_day"),
    )


class UserSchedule(Base):
    """
    Generic scheduling configuration.

    One row represents a single scheduled job, which can be:
    - associated with a user (user_id not null), e.g. daily/weekly digest
    - global/system-level (user_id null), e.g. system maintenance tasks
    """

    __tablename__ = "user_schedules"

    id = Column(Integer, primary_key=True, autoincrement=True)
    # When null, this schedule is system-level rather than per-user.
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=True, index=True)

    # Logical job type, e.g. "daily_digest", "weekly_digest"
    schedule_type = Column(String(64), nullable=False, index=True)

    # Whether this schedule is active. Disabled rows are ignored by the scheduler.
    enabled = Column(Boolean, nullable=False, default=True)

    # Cron expression in standard 5-field format: "min hour day month weekday"
    # Examples:
    # - "0 8 * * *"  -> every day at 08:00
    # - "0 18 * * 1" -> every Monday at 18:00
    cron_expression = Column(String(64), nullable=False)

    # IANA timezone name, e.g. "Europe/Athens". When null, backend falls back to a default (e.g. UTC).
    timezone = Column(String(64), nullable=True)

    # Arbitrary JSON payload for schedule-type-specific options (e.g. digest narrative_style, user_note, focus tickers).
    metadata_json = Column(Text, nullable=True)

    # Last time this schedule successfully executed (UTC).
    last_executed_at = Column(DateTime, nullable=True)

    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    updated_at = Column(DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)

    __table_args__ = (
        # At most one row per (user, schedule_type) for now; can be relaxed later if needed.
        UniqueConstraint("user_id", "schedule_type", name="uq_user_schedule_user_type"),
        Index("idx_user_schedules_type_enabled", "schedule_type", "enabled"),
    )


def _allocate_persistent_id(_mapper, connection, target):
    """Allocate under SQLite's writer lock, including deleted IDs in legacy ledgers.

    Existing SQLite tables do not have AUTOINCREMENT. A separate high-water mark
    avoids a destructive table rebuild and prevents deleted entities from sharing
    an idempotency key or historical usage with newly created entities.
    """
    if connection.dialect.name != "sqlite":
        return
    table = target.__tablename__  # Fixed ORM names, never request input.
    kind = {"executions": "execution", "chat_messages": "chat_message",
            "chat_turns": "chat_turn"}.get(table, "")
    connection.execute(text(
        "INSERT INTO entity_sequences(name, last_id) VALUES (:name, 0) "
        "ON CONFLICT(name) DO NOTHING"
    ), {"name": table})
    allocated = connection.execute(text(f"""
        UPDATE entity_sequences
        SET last_id = MAX(last_id, :explicit_id,
            COALESCE((SELECT MAX(id) FROM "{table}"), 0),
            COALESCE((SELECT MAX(related_entity_id) FROM usage
                      WHERE related_entity_type=:kind), 0)) + :increment
        WHERE name=:name RETURNING last_id
    """), {"name": table, "kind": kind, "explicit_id": target.id or 0,
           "increment": 1 if target.id is None else 0}).scalar_one()
    if target.id is None:
        target.id = allocated


for _entity in (User, Execution, ChatSession, ChatMessage, ChatTurn):
    event.listen(_entity, "before_insert", _allocate_persistent_id)


def _capture_report_cost(_mapper, connection, report):
    from services.cost_facts import capture_report
    capture_report(connection, report)


def _capture_turn_cost(_mapper, connection, turn):
    from services.cost_facts import capture_turn
    capture_turn(connection, turn)


for _event in ("after_insert", "after_update"):
    event.listen(Report, _event, _capture_report_cost)
    event.listen(ChatTurn, _event, _capture_turn_cost)
