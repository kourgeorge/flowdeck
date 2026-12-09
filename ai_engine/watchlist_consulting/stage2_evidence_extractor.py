"""
Stage 2: Per-Ticker Evidence Extractor.
Input: watchlist_payload.entries.
Output: List of EvidencePacket per ticker (thesis, risks, catalysts, signals, scenario_range, numbers_used, action_candidate).
Uses LLM structured extraction; fallback to heuristic when LLM unavailable.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

from pipeline_schemas import ActionCandidate, EvidencePacket, ScenarioRange, normalize_recommendation, NO_PLATFORM_REPORT_TEXT

try:
    from report_agent import _get_llm
except ImportError:
    _get_llm = None

logger = logging.getLogger(__name__)


def _entry_to_text(entry: Dict[str, Any]) -> str:
    """Condense one payload entry for the LLM."""
    lines = [
        f"Ticker: {entry.get('ticker')}",
        f"Name: {entry.get('name', entry.get('ticker'))}",
        f"Recommendation: {normalize_recommendation(entry.get('recommendation')) or 'none (no platform report for this ticker)'}",
        f"Confidence: {entry.get('confidence')}",
        f"Report date: {entry.get('report_date')}",
        f"Expected return %: {entry.get('expected_return_pct')}",
        f"Bear/Base/Bull return %: {entry.get('bear_case_return_pct')} / {entry.get('expected_return_pct')} / {entry.get('bull_case_return_pct')}",
    ]
    qt = entry.get("quote") or {}
    if qt:
        lines.append(f"Quote: price={qt.get('current_price')}, daily_change%={qt.get('daily_change_percent')}")
    for key in ("key_takeaways", "bull_viewpoint", "bear_viewpoint"):
        val = entry.get(key)
        if val:
            if isinstance(val, list):
                val = " | ".join(str(v)[:200] for v in val[:5])
            else:
                val = str(val)[:500]
            lines.append(f"{key}: {val}")
    scores = entry.get("report_scores") or {}
    if scores:
        lines.append("Scores: " + ", ".join(f"{k}={v.get('score_label') or v.get('score')}" for k, v in list(scores.items())[:6]))
    return "\n".join(lines)


def _extract_one_llm(llm: Any, entry: Dict[str, Any]) -> EvidencePacket:
    """Single-ticker LLM extraction -> EvidencePacket."""
    from langchain_core.messages import HumanMessage

    text = _entry_to_text(entry)
    ticker = (entry.get("ticker") or "").upper()

    from ai_engine.llm_provider import structured_output
    structured_llm = structured_output(llm, EvidencePacket)
    prompt = (
        "You are an analyst extracting structured evidence from a single stock's report summary. "
        "Output only the requested structure. Use the ticker from the input. "
        "thesis_bullets: 2-5 short bullets summarizing the investment thesis. "
        "key_risks: 2-4 main risks. catalysts: near-term catalysts (earnings, product, macro). "
        "valuation_signal, quality_signal, momentum_signal: one short phrase each if evident from the text, else empty. "
        "news_drivers: top 3 if mentioned; else leave empty. "
        "scenario_range: fill bear_return_pct, base_return_pct, bull_return_pct, confidence from the numbers given. "
        "numbers_used: list of field names you used (e.g. expected_return_pct, bear_case_return_pct). "
        "action_candidate: one of buy/hold/sell/watch and a brief rationale.\n\n"
        "Report summary for this ticker:\n" + text
    )
    out = structured_llm.invoke([HumanMessage(content=prompt)])
    if isinstance(out, EvidencePacket):
        packet = out
    elif isinstance(out, dict):
        packet = EvidencePacket(ticker=ticker, **{k: v for k, v in out.items() if k != "ticker"})
    else:
        # structured_output() forces a function call, but GPT-6 on LiteLLM
        # sometimes answers in plain text instead; the parser then returns None.
        # An empty packet here used to drop the ticker's thesis, risks and
        # BUY/SELL action from stage 7, even though the payload has them.
        logger.warning("Evidence extractor: LLM gave no structured answer for %s; using heuristic", ticker)
        return _extract_one_heuristic(entry)
    if not packet.thesis_bullets and not packet.key_risks:
        # A packet with no thesis and no risks is the same failure in another
        # shape (tool called with empty arguments). Prefer the payload's own data.
        fallback = _extract_one_heuristic(entry)
        if fallback.thesis_bullets or fallback.key_risks:
            logger.warning("Evidence extractor: LLM packet for %s was empty; using heuristic", ticker)
            return fallback
    if normalize_recommendation(entry.get("recommendation")) is None:
        # The prompt forces buy/hold/sell/watch, so the LLM will invent one even
        # when the platform never analysed the stock. Drop it rather than show a
        # rating with nothing behind it.
        packet.action_candidate = None
    return packet


def _extract_one_heuristic(entry: Dict[str, Any]) -> EvidencePacket:
    """Build EvidencePacket from entry without LLM."""
    ticker = (entry.get("ticker") or "").upper()
    takeaways = entry.get("key_takeaways") or []
    thesis_bullets = [str(t)[:300] for t in takeaways[:5]]
    bull = entry.get("bull_viewpoint")
    bear = entry.get("bear_viewpoint")
    if bull:
        pts = bull if isinstance(bull, list) else [str(bull)]
        thesis_bullets.extend([str(p)[:200] for p in pts[:2]])
    key_risks: List[str] = []
    if bear:
        pts = bear if isinstance(bear, list) else [str(bear)]
        key_risks = [str(p)[:200] for p in pts[:3]]

    rec = normalize_recommendation(entry.get("recommendation"))
    if rec is None:
        thesis_bullets.insert(0, NO_PLATFORM_REPORT_TEXT)
    numbers_used = []
    for f in ("expected_return_pct", "bear_case_return_pct", "bull_case_return_pct"):
        if entry.get(f) is not None:
            numbers_used.append(f)

    scenario = None
    if any(entry.get(f) is not None for f in ("expected_return_pct", "bear_case_return_pct", "bull_case_return_pct")):
        scenario = ScenarioRange(
            bear_return_pct=entry.get("bear_case_return_pct"),
            base_return_pct=entry.get("expected_return_pct"),
            bull_return_pct=entry.get("bull_case_return_pct"),
            confidence=entry.get("confidence"),
        )

    return EvidencePacket(
        ticker=ticker,
        thesis_bullets=thesis_bullets[:5],
        key_risks=key_risks[:4],
        catalysts=[],
        valuation_signal=None,
        quality_signal=None,
        momentum_signal=None,
        news_drivers=[],
        scenario_range=scenario,
        numbers_used=numbers_used,
        # No platform report -> no action at all; defaulting to "hold" made
        # never-analysed stocks look like considered HOLD calls.
        action_candidate=(
            ActionCandidate(action=rec.lower(), rationale=f"Recommendation: {rec}") if rec else None
        ),
    )


def run_evidence_extractor(entries: List[Dict[str, Any]], use_llm: bool = True) -> List[EvidencePacket]:
    """
    Run evidence extraction on watchlist_payload.entries.
    Returns one EvidencePacket per entry; uses LLM when available and use_llm=True.
    """
    if not entries:
        return []

    llm = None
    if use_llm and _get_llm:
        try:
            llm = _get_llm()
        except (ValueError, ImportError):
            pass

    out: List[EvidencePacket] = []
    for entry in entries:
        if not entry.get("ticker"):
            continue
        if llm:
            try:
                out.append(_extract_one_llm(llm, entry))
            except Exception:
                out.append(_extract_one_heuristic(entry))
        else:
            out.append(_extract_one_heuristic(entry))
    return out
