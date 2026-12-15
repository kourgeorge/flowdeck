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


# Limits on what one tool call may return. A 20-F/40-F can be 5M+ chars, and
# the SEC prompt has the model rebuild sections with get_sec_toc +
# read_sec_lines, so it does ask for huge ranges: read_sec_lines(1, 10**9)
# used to return the whole filing and grep(max_results=100000, context=50)
# built a 440 MB string, either of which overflows the model's context.
# Big reads are served in pages instead, with a note saying where to resume.
MAX_TOOL_OUTPUT_CHARS = 30_000
MAX_GREP_CONTEXT = 10
MAX_GREP_RESULTS = 50
MAX_SECTION_CHARS = 20_000
MAX_LINES_PER_READ = 400


def _clamp(value, low: int, high: int) -> int:
    try:
        value = int(value)
    except (TypeError, ValueError):
        value = low
    return max(low, min(high, value))


def _cap_output(text: str) -> str:
    """Cut any tool's final text at MAX_TOOL_OUTPUT_CHARS, saying so plainly."""
    if not isinstance(text, str) or len(text) <= MAX_TOOL_OUTPUT_CHARS:
        return text
    note = (
        f"\n\n[Output cut at {MAX_TOOL_OUTPUT_CHARS:,} of {len(text):,} chars. "
        f"Ask for a smaller piece, e.g. read_sec_lines on a narrower line range.]"
    )
    return text[: MAX_TOOL_OUTPUT_CHARS - len(note)] + note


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
    context: Annotated[int, "context lines (default 3, max 10)"] = 3,
    max_results: Annotated[int, "max results (default 10, max 50)"] = 10,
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
    context = _clamp(context, 0, MAX_GREP_CONTEXT)
    max_results = _clamp(max_results, 1, MAX_GREP_RESULTS)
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
    
    return _cap_output('\n'.join(lines))


@tool
def read_sec_section(
    ticker: Annotated[str, "ticker symbol"],
    form: Annotated[str, "filing type to read from: '10-K'/'10-Q' (US) or '20-F'/'6-K'/'40-F' (foreign private issuer)"],
    section: Annotated[str, "section: risk_factors, mda, business, competition, legal_proceedings, market_risk"],
    max_chars: Annotated[int, "max chars (default 20000, max 20000)"] = 20000,
) -> str:
    """
    Read specific section from SEC filing.
    Like reading a specific function/class from a code file.
    """
    try:
        explorer = _get_explorer(ticker, form)
    except FilingUnavailable as e:
        return e.message()
    max_chars = _clamp(max_chars, 1, MAX_SECTION_CHARS)
    content = explorer.find_section(section, max_chars)
    
    if content:
        return _cap_output(f"Section: {section}\n\n{content}")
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
    
    return _cap_output('\n'.join(lines))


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
    
    return _cap_output('\n'.join(lines))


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
    Returns at most 400 lines per call; when the range is longer the reply
    ends with the line to continue from, so read on with another call.
    """
    try:
        explorer = _get_explorer(ticker, form)
    except FilingUnavailable as e:
        return e.message()
    return _read_lines_page(explorer, start, end)


def _read_lines_page(explorer: SECFilingExplorer, start: int, end: int) -> str:
    """
    Return at most MAX_LINES_PER_READ lines and MAX_TOOL_OUTPUT_CHARS chars of
    start..end, ending with the line to continue from when the range was cut,
    so the model can page through a whole 20-F section.
    """
    start = max(1, int(start))
    end = int(end)
    total = len(explorer.lines)
    if end < 0:
        # A model asking for "to the end" sends end=-1; get_lines' Python
        # slice would read that as nearly the whole filing, past every cap.
        # Treat it as the filing's last line and page as usual.
        end = total
    stop = min(end, total, start + MAX_LINES_PER_READ - 1)
    if stop < start:
        # Past the end, end < start, or end=0: nothing to show (same as before).
        return ""

    # Leave room for the note so the whole reply stays under the limit.
    budget = MAX_TOOL_OUTPUT_CHARS - 300
    shown: list = []
    used = 0
    for n in range(start, stop + 1):
        line = explorer.lines[n - 1]
        if used + len(line) + 1 > budget:
            if not shown:
                # One line longer than the whole budget (some filings put a
                # full table on one line): show its start rather than nothing.
                shown.append(line[:budget] + " ...(line cut)")
                n += 1
            break
        shown.append(line)
        used += len(line) + 1
    else:
        n = stop + 1
    text = '\n'.join(shown)

    wanted_end = min(end, total)
    if n <= wanted_end:
        text += (
            f"\n\n[Showed lines {start}-{n - 1} of the {start}-{wanted_end} asked for "
            f"(at most {MAX_LINES_PER_READ} lines or {MAX_TOOL_OUTPUT_CHARS:,} chars per call). "
            f"To read on, continue from line {n}.]"
        )
    return text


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
    return _cap_output(explorer.extract_competitors())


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
    return _cap_output(explorer.extract_tam_disclosures())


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
    return _cap_output(explorer.extract_customer_concentration())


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
    return _cap_output(explorer.extract_porter_signals())

# Made with Bob
