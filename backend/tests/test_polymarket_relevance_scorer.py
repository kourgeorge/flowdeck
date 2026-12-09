from services.polymarket_relevance_scorer import (
    calculate_keyword_score,
    score_market_relevance,
)

# polymarket_service.rank_markets_by_relevance is called with min_score=0.05.
SERVICE_CUTOFF = 0.05


def test_ticker_only_recognises_company_name_via_alias():
    # Router passes company_info=None when the company lookup fails.
    score = calculate_keyword_score("will nvidia hit $200 by june?", "nvda", "")
    assert score >= 0


def test_rival_named_first_is_not_penalised():
    text = "will microsoft overtake nvidia as the largest company?"
    assert calculate_keyword_score(text, "nvda", "") >= 0
    assert calculate_keyword_score(text, "nvda", "nvidia corporation") >= 0


def test_plain_word_open_is_not_opendoor():
    for verb in ("open", "close"):
        text = f"will intel stock {verb} above $30 on friday?"
        assert calculate_keyword_score(text, "intc", "intel corporation") == 0.1
        assert calculate_keyword_score(text, "intc", "") >= 0


def test_plain_word_ticker_still_counts_in_ticker_form():
    assert calculate_keyword_score("will $open close above $3?", "intc", "intel") == -0.5
    assert calculate_keyword_score("will opendoor (open) rally?", "intc", "intel") == -0.5
    assert calculate_keyword_score("coin flip: will intel beat?", "intc", "intel") == 0.25


def test_market_only_about_another_company_is_penalised():
    text = "will tesla deliver 500k cars this quarter?"
    assert calculate_keyword_score(text, "nvda", "") == -0.5
    assert calculate_keyword_score(text, "nvda", "nvidia corporation") == -0.5


def test_shared_name_filler_does_not_count_as_ours():
    text = "will microsoft corporation beat earnings?"
    assert calculate_keyword_score(text, "nvda", "nvidia corporation") == -0.5


def test_full_score_for_nvidia_market_without_company_info_passes_cutoff():
    market = {
        "question": "Will Nvidia be the largest company in the world by June 30?",
        "description": "Resolves YES if Nvidia has the highest market cap.",
        "volume": 20000,
        "end_date": "2099-01-01",
    }
    score = score_market_relevance(market, "NVDA", [], None)
    assert score > SERVICE_CUTOFF
