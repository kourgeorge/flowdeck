from ai_engine.processing.digest_projection import build_important_events
from ai_engine.processing.event import (
    _EVENT_WEIGHT,
    _STRENGTH_MULTIPLIER,
    DetectedEvent,
    TickerEventSummary,
    _score_events,
)

# An unlisted type checks that both paths fall back to the same default weight.
_EVENT_TYPES = list(_EVENT_WEIGHT) + ["some_future_event_type"]


def test_brief_importance_matches_event_score_for_every_type_and_strength():
    events = [
        DetectedEvent(event_type=event_type, domain="price_technical", strength=strength)
        for event_type in _EVENT_TYPES
        for strength in _STRENGTH_MULTIPLIER
    ]
    summaries = {"AAA": TickerEventSummary(ticker="AAA", events=events)}

    important = build_important_events(summaries, max_events=None)

    assert len(important) == len(events)
    for item in important:
        expected, _ = _score_events([item.event])
        assert item.importance_score == expected, (item.event.event_type, item.event.strength)
