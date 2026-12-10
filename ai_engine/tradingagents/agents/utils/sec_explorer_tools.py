"""
SEC filing exploration tools - like file exploration tools for code.
Agent can grep, read sections, get TOC, etc.
"""

import re
import threading
from collections import OrderedDict

from langchain_core.tools import tool
from typing import Annotated, Optional

from ...datasources.info_service_client import get_edgar_full_text, require_info_service
from .sec_file_explorer import SECFilingExplorer


# Loaded filings, keyed by (ticker, form), most recently used last. Analyses
# run in parallel threads (FLOWDECK_ANALYSIS_WORKERS, up to 5) and each one
# alternates between its company's 10-K and 10-Q. A single shared slot made
# those threads evict each other's filing on every call and re-download full
# 10-Ks from SEC.gov (thousands of fetches instead of one per filing), and any
# failed re-download then read as "could not be loaded" mid-analysis. 8 entries
# covers 5 workers x 1-2 forms; a 10-K explorer holds a few MB of text.
_CACHE_MAX = 8
_explorers: "OrderedDict[tuple, SECFilingExplorer]" = OrderedDict()
# Guards _explorers and _load_locks. Never held during a download.
_cache_lock = threading.Lock()
# One lock per (ticker, form) so two threads asking for the same uncached
# filing download it once: the second waits, then finds it in the cache.
_load_locks: dict = {}

# No longer used; kept because T-263's test fixture resets these two names
# with monkeypatch.setattr, which fails if they are missing.
_current_explorer: Optional[SECFilingExplorer] = None
_current_key: Optional[tuple] = None


def _clear_explorer_cache() -> None:
    with _cache_lock:
        _explorers.clear()
        _load_locks.clear()


def _cached(key: tuple) -> Optional[SECFilingExplorer]:
    """Return the cached explorer for key and mark it recently used. Caller holds _cache_lock."""
    explorer = _explorers.get(key)
    if explorer is not None:
        _explorers.move_to_end(key)
    return explorer


_FORM_ALIASES = {
    # Domestic issuers
    "10K": "10-K",
    "10-K": "10-K",
    "10Q": "10-Q",
    "10-Q": "10-Q",
    # Foreign private issuers
    "20F": "20-F",
    "20-F": "20-F",
    "6K": "6-K",
    "6-K": "6-K",
    "40F": "40-F",
    "40-F": "40-F",
}


def _normalize_form(form: str) -> str:
    """Normalize an agent-supplied filing type to the exact SEC form string."""
    f = (form or "").strip().upper().replace(" ", "")
    try:
        return _FORM_ALIASES[f]
    except KeyError:
        raise ValueError(
            f"Unsupported form '{form}'. Use '10-K' or '10-Q' (US issuers), "
            f"or '20-F', '6-K' or '40-F' (foreign private issuers)."
        ) from None


class FilingUnavailable(Exception):
    """The requested filing could not be fetched or does not exist."""

    def __init__(self, form: str, reason: Optional[str] = None):
        self.form = form
        self.reason = reason
        super().__init__(reason or f"No {form} filing available")

    def message(self) -> str:
        return (
            f"The {self.form} filing could not be loaded (or does not exist for "
            f"this ticker); do not draw conclusions about its contents."
        )


def _get_explorer(ticker: str, form: str) -> SECFilingExplorer:
    """
    Get or create an explorer for a specific (ticker, form) filing.

    `form` is required so every tool operates on the same filing the agent is
    analyzing (the latest annual or interim report), rather than whatever the
    newest filing happens to be - business/competition disclosures live only in
    the annual report (10-K Item 1, or 20-F Item 4 for foreign private issuers).
    """
    ticker = ticker.upper()
    form = _normalize_form(form)
    key = (ticker, form)

    with _cache_lock:
        explorer = _cached(key)
        if explorer is not None:
            return explorer
        load_lock = _load_locks.setdefault(key, threading.Lock())

    with load_lock:
        # Another thread may have loaded it while we waited for load_lock.
        with _cache_lock:
            explorer = _cached(key)
            if explorer is not None:
                return explorer

        # Fetch full text of the requested form from backend (raw=true)
        require_info_service()
        result = get_edgar_full_text(ticker, form=form)

        # An empty text means SEC.gov failed or there is no such filing. Never
        # cache that: a stored empty explorer would make every later analysis in
        # this worker report "no matches / no competitors" as if the filing said so.
        text = result.get("text") or ""
        if result.get("error") or not text.strip():
            raise FilingUnavailable(form, result.get("error"))

        explorer = SECFilingExplorer(
            filing_text=text,
            filing_metadata=result.get("filing") or {},
        )
        with _cache_lock:
            _explorers[key] = explorer
            _explorers.move_to_end(key)
            while len(_explorers) > _CACHE_MAX:
                _explorers.popitem(last=False)
        return explorer


@tool
def grep_sec_filing(
    ticker: Annotated[str, "ticker symbol"],
    form: Annotated[str, "filing type to search: '10-K'/'10-Q' (US) or '20-F'/'6-K'/'40-F' (foreign private issuer)"],
    pattern: Annotated[str, "search pattern (regex)"],
    context: Annotated[int, "context lines (default 3)"] = 3,
    max_results: Annotated[int, "max results (default 10)"] = 10,
) -> str:
    """
    Search SEC filing for pattern (like grep -C).
    Use to find specific terms, phrases, or concerns.

    Examples:
        grep_sec_filing("AAPL", "10-K", "revenue growth")
        grep_sec_filing("MSFT", "10-Q", "regulatory|antitrust")
    """
    try:
        explorer = _get_explorer(ticker, form)
    except FilingUnavailable as e:
        return e.message()
    matches = explorer.grep(pattern, context, max_results)
    
    if not matches:
        try:
            re.compile(pattern)
        except re.error as e:
            return (
                f"No matches for literal text '{pattern}' "
                f"(the pattern was not a valid regex: {e})"
            )
        return f"No matches for '{pattern}'"
    
    lines = [f"grep '{pattern}' - {len(matches)} matches:\n"]
    for i, m in enumerate(matches, 1):
        lines.append(f"Match {i} (Line {m['line_number']}):")
        for ctx in m['context_before']:
            lines.append(f"  {ctx}")
        lines.append(f"→ {m['matched_line']}")
        for ctx in m['context_after']:
            lines.append(f"  {ctx}")
        lines.append("")
    
    return '\n'.join(lines)


@tool
def read_sec_section(
    ticker: Annotated[str, "ticker symbol"],
    form: Annotated[str, "filing type to read from: '10-K'/'10-Q' (US) or '20-F'/'6-K'/'40-F' (foreign private issuer)"],
    section: Annotated[str, "section: risk_factors, mda, business, competition, legal_proceedings, market_risk"],
    max_chars: Annotated[int, "max chars (default 20000)"] = 20000,
) -> str:
    """
    Read specific section from SEC filing.
    Like reading a specific function/class from a code file.
    """
    try:
        explorer = _get_explorer(ticker, form)
    except FilingUnavailable as e:
        return e.message()
    content = explorer.find_section(section, max_chars)
    
    if content:
        return f"Section: {section}\n\n{content}"
    return f"Section '{section}' not found"


@tool
def get_sec_toc(
    ticker: Annotated[str, "ticker symbol"],
    form: Annotated[str, "filing type: '10-K'/'10-Q' (US) or '20-F'/'6-K'/'40-F' (foreign private issuer)"],
) -> str:
    """
    Get table of contents for SEC filing.
    Like listing all functions/classes in a code file.
    Use this FIRST to see what's in the filing.
    """
    try:
        explorer = _get_explorer(ticker, form)
    except FilingUnavailable as e:
        return e.message()
    sections = explorer.get_toc()
    
    if not sections:
        return "No TOC found"
    
    filing = explorer.metadata
    lines = [f"TOC: {filing.get('form')} filed {filing.get('filing_date')}\n"]
    
    for sec in sections:
        lines.append(f"Item {sec['item']}: {sec['name']}")
        lines.append(f"  Lines {sec['line_start']}-{sec['line_end']} ({sec['char_count']:,} chars)")
        lines.append(f"  {sec['preview']}\n")
    
    return '\n'.join(lines)


@tool
def get_sec_stats(
    ticker: Annotated[str, "ticker symbol"],
    form: Annotated[str, "filing type: '10-K'/'10-Q' (US) or '20-F'/'6-K'/'40-F' (foreign private issuer)"],
) -> str:
    """Get filing statistics (size, word count, top terms)."""
    try:
        explorer = _get_explorer(ticker, form)
    except FilingUnavailable as e:
        return e.message()
    stats = explorer.get_stats()
    filing = explorer.metadata
    
    lines = [f"Stats: {filing.get('form')}"]
    lines.append(f"{stats['total_chars']:,} chars, {stats['total_words']:,} words, {stats['total_lines']:,} lines\n")
    lines.append("Top terms:")
    for term, count in stats['top_terms'][:10]:
        lines.append(f"  {term}: {count}")
    
    return '\n'.join(lines)


@tool
def read_sec_lines(
    ticker: Annotated[str, "ticker symbol"],
    form: Annotated[str, "filing type: '10-K'/'10-Q' (US) or '20-F'/'6-K'/'40-F' (foreign private issuer)"],
    start: Annotated[int, "start line (1-indexed)"],
    end: Annotated[int, "end line (inclusive)"],
) -> str:
    """
    Read specific line range from filing.
    Like reading lines X-Y from a code file.
    """
    try:
        explorer = _get_explorer(ticker, form)
    except FilingUnavailable as e:
        return e.message()
    return explorer.get_lines(start, end)


@tool
def extract_competitors(
    ticker: Annotated[str, "ticker symbol"],
    form: Annotated[str, "competition sits in the annual report - use '10-K' (US) or '20-F'/'40-F' (foreign private issuer)"],
) -> str:
    """
    Mine the SEC filing for sentences that name or describe direct competitors.

    Targets Competition language: "We compete with ...",
    "Our competitors include ...", "competitive landscape", etc.
    Competition is disclosed only in the annual report - Item 1 Business of a
    10-K, or Item 4.B Business Overview of a 20-F - so choose form="10-K"
    (US issuers) or form="20-F"/"40-F" (foreign private issuers). An interim
    report (10-Q, 6-K) contains none.

    Returns JSON with:
      - total_matches (int)
      - signals: list of {line_number, matched_line, context_before, context_after, signal_type}
      - summary: human-readable count string

    Use this when you need to identify named competitors, assess competitive
    intensity, or evaluate the company's stated competitive position.
    """
    try:
        explorer = _get_explorer(ticker, form)
    except FilingUnavailable as e:
        return e.message()
    return explorer.extract_competitors()


@tool
def extract_tam_disclosures(
    ticker: Annotated[str, "ticker symbol"],
    form: Annotated[str, "TAM/market-size sits in the annual report - use '10-K' (US) or '20-F'/'40-F' (foreign private issuer)"],
) -> str:
    """
    Mine the SEC filing for Total Addressable Market (TAM), Serviceable
    Addressable Market (SAM), and CAGR disclosures.

    Companies cite third-party market size estimates (Gartner, IDC, etc.)
    inside their Business Overview. This tool finds those passages.
    That section exists only in the annual report - Item 1 of a 10-K, or Item 4
    of a 20-F - so choose form="10-K" (US issuers) or form="20-F"/"40-F"
    (foreign private issuers). An interim report (10-Q, 6-K) contains none.

    Returns JSON with:
      - total_matches (int)
      - signals: list of {line_number, matched_line, context_before, context_after,
                          signal_type}  # "tam_label" | "dollar_market_size" | "cagr" | "market_opportunity"
      - summary: human-readable count string

    Use this when you need to assess the company's stated market opportunity,
    growth potential, or industry size claims.
    """
    try:
        explorer = _get_explorer(ticker, form)
    except FilingUnavailable as e:
        return e.message()
    return explorer.extract_tam_disclosures()


@tool
def extract_customer_concentration(
    ticker: Annotated[str, "ticker symbol"],
    form: Annotated[str, "filing type: '10-K'/'10-Q' (US) or '20-F'/'6-K'/'40-F' (foreign private issuer). The annual report has the fullest disclosures"],
) -> str:
    """
    Mine the SEC filing for customer and supplier concentration disclosures.

    Under ASC 280, companies must disclose any customer exceeding 10% of
    revenue. Sole-source supplier risk appears in risk factors.

    Returns JSON with:
      - total_matches (int)
      - signals: list of {line_number, matched_line, context_before, context_after,
                          signal_type}  # "customer_revenue_pct" | "major_customer" |
                                        # "sole_supplier" | "supplier_concentration"
      - summary: human-readable count string

    Use this when you need to assess revenue concentration risk, customer
    dependency, or supply-chain single-source vulnerabilities.
    """
    try:
        explorer = _get_explorer(ticker, form)
    except FilingUnavailable as e:
        return e.message()
    return explorer.extract_customer_concentration()


@tool
def extract_porter_signals(
    ticker: Annotated[str, "ticker symbol"],
    form: Annotated[str, "filing type: '10-K'/'10-Q' (US) or '20-F'/'6-K'/'40-F' (foreign private issuer). The annual report has the richest risk factors"],
) -> str:
    """
    Mine the filing's Risk Factors (Item 1A of a 10-K, Item 3.D of a 20-F) for
    language that maps to Porter's Five Forces.

    Each matched passage is tagged with the force it represents:
      - rivalry        : pricing pressure, market share, intense competition
      - new_entrants   : barriers to entry, capital requirements
      - substitutes    : switching costs, alternative products/platforms
      - buyer_power    : customer bargaining, volume discounts, churn
      - supplier_power : sole-source supplier, raw material shortage

    Returns JSON with:
      - total_matches (int)
      - by_force: dict keyed by force name, each containing a list of
                  {line_number, matched_line, context_before, context_after, signal_type}
      - summary: human-readable string listing active forces

    Use this to synthesize a Porter's Five Forces analysis grounded in the
    company's own disclosed risk language.
    """
    try:
        explorer = _get_explorer(ticker, form)
    except FilingUnavailable as e:
        return e.message()
    return explorer.extract_porter_signals()

# Made with Bob
