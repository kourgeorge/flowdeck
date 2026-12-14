from __future__ import annotations

from typing import Dict, List, Optional

from pydantic import BaseModel, Field

from .event import DetectedEvent, TickerEventSummary, event_contribution


class ImportantEvent(BaseModel):
    """Digest-facing event payload derived from ticker-level event summaries."""

    ticker: str = Field(description="Ticker symbol associated with the event.")
    importance_score: float = Field(description="Deterministic contribution score used for ranking.")
    event: DetectedEvent = Field(description="Canonical detected event payload.")


def _event_importance_score(event: DetectedEvent) -> float:
    return round(event_contribution(event), 4)


def build_important_events(
    event_summaries: Dict[str, TickerEventSummary],
    *,
    ticker_order: Optional[List[str]] = None,
    max_events: Optional[int] = 10,
) -> List[ImportantEvent]:
    """Flatten ticker event summaries into an ordered digest payload."""

    ordered_tickers = [str(t).upper() for t in (ticker_order or list(event_summaries.keys()))]
    ticker_rank = {ticker: idx for idx, ticker in enumerate(ordered_tickers)}
    flattened: List[tuple[float, int, int, ImportantEvent]] = []

    for ticker in ordered_tickers:
        summary = event_summaries.get(ticker)
        if summary is None:
            continue
        for event_idx, event in enumerate(summary.events):
            importance_score = _event_importance_score(event)
            flattened.append(
                (
                    importance_score,
                    ticker_rank.get(ticker, len(ticker_rank)),
                    event_idx,
                    ImportantEvent(
                        ticker=ticker,
                        importance_score=importance_score,
                        event=event.model_copy(deep=True),
                    ),
                ),
            )

    flattened.sort(key=lambda item: (-item[0], item[1], item[2]))
    important_events = [event for _, _, _, event in flattened]
    if max_events is None or max_events < 0:
        return important_events
    return important_events[:max_events]
