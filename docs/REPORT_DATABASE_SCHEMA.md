# Report Database Schema

## Overview

Every AI run is one row in the `executions` table. Each report belongs to one execution. A report is uniquely identified by `(execution_id, report_type)`.

```
executions (1) ──< reports (many)
     │
     └──< report_views (one row per viewer)
```

Models live in [`backend/models/db_models.py`](../backend/models/db_models.py).

## Table: `executions`

One row per run. The subject of the run is generic, so the same table holds ticker analyses and other runs (such as daily digests).

| Field | Type | Nullable | Description |
|-------|------|----------|-------------|
| `id` | Integer | No | Primary key. This is the id used in the API and in `execution_id` columns. |
| `execution_type` | String(64) | No | Kind of run, e.g. `ticker`, `daily_digest`. Indexed. |
| `subject_type` | String(32) | No | Kind of subject, e.g. `ticker`, `user_date`. Indexed. |
| `subject_id` | String(255) | No | The subject, e.g. `AAPL` (uppercase) or `123:2025-03-13`. Indexed. |
| `creator_id` | Integer | No | User who started the run (`users.id`). Indexed. Used for the token economy. |
| `earned_tokens` | Integer | No | Tokens earned by the creator from views. Default 0. |
| `status` | String(32) | No | `running`, `completed` or `failed`. Default `running`. Indexed. |
| `error_message` | Text | Yes | Why the run failed. |
| `completed_at` | DateTime | Yes | When the run finished. |
| `created_at` | DateTime | No | When the run started (UTC). |

Indexes: `idx_executions_type_subject` on `(execution_type, subject_type, subject_id)` and `idx_executions_created_at` on `created_at`.

### Run status and "latest"

A run starts as `running`. It ends as `completed` or `failed`. A failed run keeps any reports it wrote before it stopped, for audit.

"Latest" always means the newest run with status `completed`. A failed or running run never counts, so one failed analysis does not hide the last good report. Use `update_execution_status()` in [`report_service.py`](../backend/services/report_service.py) to change the status.

## Table: `reports`

```python
class Report(Base):
    __tablename__ = "reports"

    id = Column(Integer, primary_key=True, autoincrement=True)
    execution_id = Column(Integer, ForeignKey("executions.id", ondelete="CASCADE"), nullable=False, index=True)
    report_type = Column(String(64), nullable=False)
    content = Column(Text, nullable=True)
    metadata_json = Column(Text, nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)

    __table_args__ = (
        UniqueConstraint("execution_id", "report_type", name="uq_report_execution_type"),
        Index("idx_reports_execution_id", "execution_id"),
        Index("idx_reports_created_at", "created_at"),
    )
```

### Fields

| Field | Type | Nullable | Description |
|-------|------|----------|-------------|
| `id` | Integer | No | Primary key, auto-increment |
| `execution_id` | Integer | No | The run this report belongs to. Deleting the run deletes its reports. |
| `report_type` | String(64) | No | Type of report (see Report Types below) |
| `content` | Text | Yes | Markdown content of the report |
| `metadata_json` | Text | Yes | JSON string with metadata (see Metadata Fields below) |
| `created_at` | DateTime | No | When the report was created (UTC) |

### Constraints & Indexes

1. **Unique constraint** `uq_report_execution_type`: `(execution_id, report_type)`. A run has at most one report of each type.
2. **Index** `idx_reports_execution_id`: fast lookup of all reports in a run.
3. **Index** `idx_reports_created_at`: fast lookup by time.

The ticker and the date are not stored on the report. Join to `executions` to get them.

## Report Types

The following report types are generated during analysis:

### Analyst Reports
- `market_report` - Market Analyst's analysis
- `sentiment_report` - Social Analyst's news and sentiment analysis
- `fundamentals_report` - Fundamentals Analyst's financial analysis
- `technical_report` - Technical Analyst's chart analysis
- `sec_report` - SEC Analyst's regulatory filings analysis (US stocks only)
- `valuation_report` - Valuation Analyst's fair value estimate

### Decision Reports
- `investment_plan` - Research Manager's plan after the bull/bear debate, with the BUY/SELL/HOLD recommendation
- `trader_investment_plan` - Trader's execution plan
- `final_trade_decision` - Only on old runs, from a risk step that has been removed. New runs do not write it

## Metadata Fields

The `metadata_json` field stores a JSON object with the following possible fields:

### Common Fields (All Reports)
```json
{
  "score": 7.5,                    // Numeric score (0-10)
  "score_label": "Market Score",   // Label for the score
  "analysis_date": "2024-01-15",   // Date of analysis
  "generated_at": "2024-01-15T10:30:00Z",  // ISO timestamp
  "key_takeaways": [               // Array of key points (max 5)
    "Key point 1",
    "Key point 2"
  ],
  "models_used": {                 // LLM models used
    "provider": "azure",
    "deep_think": "gpt-4",
    "quick_think": "gpt-3.5-turbo"
  }
}
```

### Investment Plan Specific
```json
{
  "recommendation_score": 8.0,     // Conviction score (0-10)
  "expected_return_pct": 15.5,     // Expected return percentage
  "bull_case_return_pct": 25.0,    // Bull case return
  "bear_case_return_pct": -5.0,    // Bear case return
  "bull_viewpoint": [              // Bull researcher's arguments
    "Argument 1",
    "Argument 2"
  ],
  "bear_viewpoint": [              // Bear researcher's arguments
    "Argument 1",
    "Argument 2"
  ]
}
```

### Trader Plan Specific
```json
{
  "recommendation": "BUY",         // BUY, SELL, or HOLD
  "tps_plan": "..."               // Trade plan as a compact JSON string; empty when the plan is withheld
}
```

### Final Decision Specific
```json
{
  "recommendation": "BUY",         // Final recommendation
  "confidence": 0.85,              // Confidence level (0-1)
  "risk_score": 8.5,              // Risk score (0-10)
  "risky_viewpoint": [            // Aggressive analyst's view
    "Point 1"
  ],
  "safe_viewpoint": [             // Conservative analyst's view
    "Point 1"
  ],
  "neutral_viewpoint": [          // Neutral analyst's view
    "Point 1"
  ]
}
```

## Data Flow

All functions below are in [`backend/services/report_service.py`](../backend/services/report_service.py).

### Writing Reports

```python
save_report(
    execution_id=42,
    report_type="market_report",
    content="# Market Analysis\n...",
    metadata={
        "score": 7.5,
        "score_label": "Market Score",
        "key_takeaways": ["Point 1", "Point 2"],
    },
)
```

`save_report()` is an upsert:
1. Looks for a report with this `(execution_id, report_type)`.
2. If found, it replaces the content and metadata.
3. If not, it inserts a new row.
4. Commits.

### Reading Reports

`ReportService` has the read methods. Reports are read by execution id. You must also pass `execution_type`, which has to match the run's own type. Otherwise nothing is returned. This stops a user-supplied id from reading someone's private `daily_digest`.

```python
# Find the latest completed run for a ticker
latest = report_service.get_latest_execution_for_ticker("AAPL")
# -> (42, "2024-01-15 10:30")   or None if there is no completed run

execution_id, date_display = latest
reports = report_service.get_reports_with_scores(execution_id, execution_type="ticker")

# Returns, keyed by report type:
{
    "market_report": {
        "content": "...",
        "score": 7.5,
        "score_label": "Market Score",
        "key_takeaways": [...],
        "analysis_date": "2024-01-15",
        "generated_at": "2024-01-15T10:30:00Z",
        "days_ago": 0,
        # ... other fields
    },
    "sentiment_report": { ... },
}
```

Other lookups:

- `get_latest_execution(execution_type, subject_type, subject_id, exclude_execution_id=None)` returns `(execution_id, date_display)` for the newest completed run, or `None`. `get_latest_execution_for_ticker(ticker, exclude_execution_id=None)` is the same for a ticker. Pass `exclude_execution_id` to skip one run, for example a new analysis looking up the run before it.
- `get_analysis_run_for_date(ticker, date_str)` finds a run by its numeric id or by `YYYY-MM-DD`.
- `has_report_for_date(ticker, date)` is `True` if the ticker had a run on that date.
- `get_tickers_with_reports_for_date(date)` lists tickers with a run on that date.

### Historical Analyses

```python
history = report_service.get_historical_analyses("AAPL")
# [
#   {
#     "analysis_...": 42,              # the execution id
#     "date": "2024-01-15",
#     "date_display": "2024-01-15 10:30",
#     "available_reports": ["market_report", "sentiment_report", ...],
#   },
#   ...
# ]
```

Newest first. The first key (it starts with `analysis_`) holds the execution id.

## Table: `report_views`

Records one view per viewer per run. It is used to reward the creator of a run.

```python
class ReportView(Base):
    __tablename__ = "report_views"

    id = Column(Integer, primary_key=True, autoincrement=True)
    execution_id = Column(Integer, ForeignKey("executions.id", ondelete="CASCADE"), nullable=False, index=True)
    viewer_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    viewed_at = Column(DateTime, nullable=False, default=datetime.utcnow)

    __table_args__ = (
        UniqueConstraint("execution_id", "viewer_id", name="uq_report_view_execution_viewer"),
        Index("idx_report_views_execution_id", "execution_id"),
    )
```

The unique constraint means a viewer is counted once per run.

## Multi-Worker Considerations

With multiple uvicorn workers, the unique constraint on `(execution_id, report_type)` protects the database from duplicate reports. It does NOT stop two workers from starting duplicate analyses (each would get its own execution). See [`docs/MULTI_WORKER_ISSUE.md`](./MULTI_WORKER_ISSUE.md).

`save_report()` looks for an existing row first and updates it, so a repeated write for the same run replaces the report instead of failing.

## Related Documentation

- Database Models: [`backend/models/db_models.py`](../backend/models/db_models.py)
- Report Service: [`backend/services/report_service.py`](../backend/services/report_service.py)
- Analysis Service: [`backend/services/analysis_service.py`](../backend/services/analysis_service.py)
- Multi-Worker Issue: [`docs/MULTI_WORKER_ISSUE.md`](./MULTI_WORKER_ISSUE.md)