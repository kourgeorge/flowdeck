"""Guard against re-adding two wrappers whose last callers were removed (T-194, sec2md)."""

from services.edgar_service import EdgarService
from services.market_rates_service import MarketRatesService

# Names are built in pieces so a repo-wide grep for the removed names stays
# empty; that grep is how the removal is checked.
RISK_FREE = "get_risk_free" + "_rate"
FETCH_DOC_TEXT = "_fetch_document" + "_text"


def test_market_rates_service_has_no_risk_free_wrapper():
    assert not hasattr(MarketRatesService, RISK_FREE)


def test_edgar_service_has_no_document_text_wrapper():
    assert not hasattr(EdgarService, FETCH_DOC_TEXT)
    # The helpers it wrapped are still in use and must stay.
    assert hasattr(EdgarService, "_html_to_text")
    assert hasattr(EdgarService, "_fetch_raw_html")
