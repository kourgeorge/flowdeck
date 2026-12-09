"""The old weighted-sentiment helpers must stay gone.

Event odds say nothing about which way a stock moves, so `_aggregate_sentiment`
refuses to produce a direction. `_group_by_narrative` and `_time_decay_factor`
were leftovers from the weighting scheme; keeping them around made it look like
a direction could be wired back in.
"""

from backend.services.polymarket_service import PolymarketService


def test_dead_weighting_helpers_removed():
    service = PolymarketService()
    assert not hasattr(service, "_group_by_narrative")
    assert not hasattr(service, "_time_decay_factor")
    assert not hasattr(service, "mapper")


def test_aggregate_sentiment_still_refuses_direction():
    markets = [
        {"id": "1", "question": "Will X happen?", "probability": 0.9,
         "volume": 1_000_000, "relevance_score": 0.8},
        {"id": "2", "question": "Will Y happen?", "probability": 0.1,
         "volume": 500, "relevance_score": 0.3},
    ]
    result = PolymarketService()._aggregate_sentiment(markets, ["x", "y"])
    assert result["overall_sentiment"] is None
    assert result["confidence"] is None
    assert result["trend"] == "unknown"
    assert result["narratives"] == {}
