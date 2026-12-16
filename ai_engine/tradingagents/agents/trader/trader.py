import functools
import json
import logging
import re
from pathlib import Path
from typing import List, Literal, Optional, Union
from langchain_core.messages import AIMessage, BaseMessage
from pydantic import BaseModel, Field

from ai_engine.llm_provider import structured_output
from ai_engine.processing.numbers import to_positive_price

from ..analysts.helpers import _UsageCaptureCallback, _capture_usage
from ..researchers._debate import NO_PAST_MEMORIES
from ..utils.trace_utils import make_agent_step
from ...datasources.info_service_client import get_quote, require_info_service

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Pydantic models mirroring TPS-YAML v0.1 JSON Schema exactly
# ---------------------------------------------------------------------------

class TpsEntry(BaseModel):
    """entry block — required: near; optional: scale, confirm."""
    near: Union[float, str] = Field(
        description="Entry trigger: a positive price number (e.g. 607.99) or a price-band string (e.g. '607.99 ±1%')."
    )
    scale: Optional[str] = Field(
        default=None,
        description="Tranche allocation as '100' or '40/30/30' (percent-of-intended position per tranche)."
    )
    confirm: Optional[List[str]] = Field(
        default=None,
        description="List of confirmation conditions; all must evaluate true to allow entry."
    )


class TpsRisk(BaseModel):
    """risk block — required: max_loss, stop; optional: max_position, invalidate."""
    max_loss: str = Field(
        description="Maximum allowed portfolio loss for the trade, e.g. '1%' or '2.5%'."
    )
    stop: float = Field(
        description="Hard stop-loss price level. Exit immediately when breached."
    )
    max_position: Optional[str] = Field(
        default=None,
        description="Maximum exposure allowed for this instrument, e.g. '5%'."
    )
    invalidate: Optional[str] = Field(
        default=None,
        description="Persistence-based exit rule, e.g. 'close < 595.83 for 2d -> exit'."
    )


class TpsTakeProfit(BaseModel):
    """take_profit block — all optional."""
    tp1: Optional[str] = Field(
        default=None,
        description=(
            "First target price, written first, then the partial reduction rule, "
            "e.g. '165.00 sell 50%'. Start with the price; no 'TP1:' label."
        ),
    )
    trail: Optional[str] = Field(
        default=None,
        description="Trailing stop distance applied to remaining position, e.g. '4%'."
    )


class TpsPlan(BaseModel):
    """
    TPS-YAML v0.1 trade plan instance.
    Mirrors the JSON Schema at backend/TPS/TPS-YAML-v0.1.schema-1.json exactly.
    """
    instrument: str = Field(description="Ticker symbol, e.g. 'META'.")
    timeframe: str = Field(description="Candle resolution, e.g. '1D', '4H', '15m'.")
    side: Literal["long", "short"] = Field(description="Trade direction: 'long' or 'short'.")
    entry: TpsEntry = Field(description="Entry configuration.")
    risk: TpsRisk = Field(description="Risk configuration.")
    take_profit: Optional[TpsTakeProfit] = Field(
        default=None,
        description="Take-profit configuration."
    )
    vol_guard: Optional[str] = Field(
        default=None,
        description="Volatility guard rule, e.g. 'atr20 > 1.5x avg -> reduce 30%'."
    )
    add_if: Optional[str] = Field(
        default=None,
        description="Conditional position increase rule, e.g. 'macd bull & close > ma50 -> max_position 7%'."
    )


# ---------------------------------------------------------------------------
# Outer structured output: narrative + recommendation + TPS plan
# ---------------------------------------------------------------------------

class TraderOutput(BaseModel):
    """Structured output for the Trader agent."""

    trader_investment_plan: str = Field(
        description="Detailed trader decision narrative with rationale and execution considerations."
    )
    recommendation: Literal["BUY", "SELL", "HOLD"] = Field(
        description="Clear actionable recommendation: BUY, SELL, or HOLD."
    )
    tps_plan: TpsPlan = Field(
        description=(
            "Structured TPS-YAML v0.1 trade plan. "
            "instrument: ticker; timeframe: default '1D'; "
            "side: 'long' for BUY/HOLD-long, 'short' for SELL/SHORT; "
            "entry.near: entry price (number) or price-band string; "
            "risk.stop: hard stop price; risk.max_loss: default '1%'. "
            "Omit optional sub-fields you cannot reasonably infer. Never fabricate prices."
        )
    )
    key_takeaways: List[str] = Field(
        default_factory=list,
        description="3-5 one-sentence takeaways for traders from this decision and plan.",
    )


def _tps_to_json(plan: TpsPlan) -> str:
    """Serialize a TpsPlan Pydantic model to a compact, clean JSON string."""
    # model_dump instead of copying fields by hand, so a new optional field on the
    # plan reaches the published JSON rather than being silently left out.
    d = plan.model_dump(exclude_none=True)
    # An empty confirm list or an empty take_profit block says nothing; leave it out.
    if not d["entry"].get("confirm"):
        d["entry"].pop("confirm", None)
    if not d.get("take_profit"):
        d.pop("take_profit", None)
    return json.dumps(d, indent=2, ensure_ascii=False)


# Thousands commas must be read as one number: "5,120.00" used to read as 5, which
# withheld the plan of every stock over $999 (BKNG, AZO, NVR, MELI). European
# "5.120,00" is not handled.
_PRICE_NUMBER = re.compile(r"-?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?")
_FOLLOWED_BY_PERCENT = re.compile(r"\s*%")
# Models write tp1 as "TP1: 165", "sell 1/3 at 165" or "2R target 165"; taking the
# first number read these as 1 or 2, which withheld sound longs and let a short with
# its target above entry pass. These patterns pick out the numbers that are not prices.
_PRICE_ANCHOR_BEFORE = re.compile(r"(?:\bat|@|\$)\s*$", re.IGNORECASE)
_PART_OF_WORD_BEFORE = re.compile(r"[A-Za-z]$")
# Only a small whole-number fraction with the smaller number first (1/3, 2/3, 1/2)
# is a portion to sell. Anything else with "/" is a list of prices or a band
# ("165/170", "165 / 175 / 190", "148.50/149.00") and its first number is the price.
_FRACTION_BEFORE = re.compile(r"(?<![\d.,])(\d{1,2})\s*/\s*$")
_FRACTION_AFTER = re.compile(r"\s*/\s*(\d{1,2})(?!\d|[.,]\d)")
# "x" only counts when written right against the number ("2x ATR") or before ATR
# ("2 x ATR"): "165.5 x 100 shares" is a price times a quantity.
_MULTIPLE_AFTER = re.compile(r"(?:\s*[Rr]|[xX]|\s*[xX]\s*ATR)\b", re.IGNORECASE)
# The schema asks for the price first ("165.00 sell 50%, move stop to breakeven at
# 150"); a number at the very start is the price even when the rule has its own "at".
_AT_START_BEFORE = re.compile(r"^\s*\$?\s*$")
# An "at" only names the price when it belongs to the same phrase as the first
# number ("Target 1 @ 165", "sell 100 shares at 165"); after a comma, bracket or
# semicolon it is part of a later rule ("Entry 150 (buy 100 shares at 151)").
_CLAUSE_BREAK = re.compile(r"[,;()]")
# "Target 1: 165" / "TP 2) 180": a small number right after the label is its index.
_LABEL_BEFORE = re.compile(r"\b(?:target|tgt|tp)\s*#?\s*$", re.IGNORECASE)
_LABEL_AFTER = re.compile(r"\s*[:)\-]")


def _is_not_a_price(text: str, match: "re.Match") -> bool:
    before, end = text[: match.start()], match.end()
    number = match.group()
    if _FOLLOWED_BY_PERCENT.match(text, end) or _MULTIPLE_AFTER.match(text, end):
        return True
    if re.fullmatch(r"\d{1,2}", number):
        left = _FRACTION_BEFORE.search(before)
        if left and int(left.group(1)) < int(number):
            return True
        right = _FRACTION_AFTER.match(text, end)
        if right and int(number) < int(right.group(1)):
            return True
    if _PART_OF_WORD_BEFORE.search(before):
        return True
    if (
        _LABEL_BEFORE.search(before)
        and _LABEL_AFTER.match(text, end)
        and re.fullmatch(r"\d{1,2}", number)
    ):
        return True
    return False


def _leading_float(value) -> Optional[float]:
    """Extract the price from a TPS field (number or string like '135.00 ±1%').

    A number at the very start of the text, or right after "at", "@" or "$", is the
    price. Otherwise the next number is preferred when it follows "at", "@" or "$"
    with at most one word between ("Target 1 @ 165" -> 165). Otherwise labels (TP1, Target 1), fractions (1/3), multiples (1.5R, 2x ATR) and
    percentages are skipped and the first number left is taken. Returns None when no
    price is left.
    """
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value)
    candidates = [m for m in _PRICE_NUMBER.finditer(text) if not _is_not_a_price(text, m)]
    if not candidates:
        return None
    first = candidates[0]
    before_first = text[: first.start()]
    if (
        len(candidates) > 1
        and not _AT_START_BEFORE.match(before_first)
        and not _PRICE_ANCHOR_BEFORE.search(before_first)
    ):
        # Only the very next number, with at most one word before its "at" ("Target 1
        # @ 165", "sell 100 shares at 165"), names the price. A longer gap is a later
        # rule: in "target 165 then stop at 150" the 150 is the stop, not tp1.
        nxt = candidates[1]
        gap = text[first.end() : nxt.start()]
        if (
            not _CLAUSE_BREAK.search(gap)
            and _PRICE_ANCHOR_BEFORE.search(gap)
            and len(re.findall(r"[A-Za-z]+", _PRICE_ANCHOR_BEFORE.sub("", gap))) <= 1
        ):
            return float(nxt.group().replace(",", ""))
    return float(first.group().replace(",", ""))


def tps_levels(plan) -> Optional[dict]:
    """Read side, entry, stop and first target out of a stored TPS plan (the JSON string
    from _tps_to_json, or its dict) so the ticker page can say them in words.

    Read-only: it never fixes a plan. Each level goes through _leading_float, the rule
    the sanity check uses, so the page shows the same number the check judged; anything
    that is not a positive price ("current price ±1%", a 0 or NaN stop) is None rather
    than a guess. Returns None when there is no plan (withheld or an older report).
    """
    if isinstance(plan, str):
        if not plan.strip():
            return None
        try:
            plan = json.loads(plan)
        except ValueError:
            return None
    if not isinstance(plan, dict):
        return None

    def block(key):
        value = plan.get(key)
        return value if isinstance(value, dict) else {}

    def price(value):
        try:
            return to_positive_price(_leading_float(value))
        except (TypeError, ValueError):
            return None

    side = str(plan.get("side") or "").strip().lower()
    return {
        "side": side if side in ("long", "short") else None,
        "entry": price(block("entry").get("near")),
        "stop": price(block("risk").get("stop")),
        "tp1": price(block("take_profit").get("tp1")),
    }


# Entry this far from the live price almost always means the plan was anchored on a
# stale/remembered price rather than a deliberate pullback/breakout entry.
_STALE_ENTRY_DEVIATION = 0.30


# Yahoo adds a suffix the model often leaves off: an exchange (LUMI.TA, VOD.L), a future
# (CL=F), a currency pair (EURUSD=X) or a crypto quote currency (BTC-USD). Single-letter
# dot suffixes are limited to exchanges because ".A"/".B" are share classes: BRK.A is a
# different stock from BRK-B, not BRK on another exchange.
_YAHOO_SUFFIX = re.compile(r"(?:-(?:[A-Z]{2,3}|[LTVF])|=F|=X|-USD)$")


def _clean_ticker(symbol) -> str:
    """Upper-case and drop the decorations models add: "$AAPL", "^GSPC", "NASDAQ:AAPL",
    Bloomberg's "AAPL US", and "." / "/" / space written for Yahoo's "-" (BRK.B, BTC/USD)."""
    s = str(symbol or "").strip().upper()
    if ":" in s:
        s = s.rsplit(":", 1)[1].strip()
    s = s.lstrip("$^").strip()
    s = re.sub(r"\s+US$", "", s)
    return re.sub(r"[.\-/\s]+", "-", s).strip("-")


def _same_ticker(plan_symbol, report_symbol) -> bool:
    """True when the plan's instrument names the report's ticker, allowing for how the
    model spells it. A blank plan symbol never matches."""
    plan = _clean_ticker(plan_symbol)
    report = _clean_ticker(report_symbol)
    if not plan or not report:
        return False
    if plan == report:
        return True
    base = _YAHOO_SUFFIX.sub("", report)
    return bool(base) and base != report and plan == base


def _tps_sanity_warnings(
    plan: "TpsPlan",
    current_price: Optional[float],
    recommendation: Optional[str] = None,
    ticker: Optional[str] = None,
    manager_recommendation: Optional[str] = None,
) -> List[str]:
    """Flag TPS levels that are internally incoherent or detached from the live price.

    Safety net behind the price injection. It does NOT require the entry to be at/below
    the current price — a pullback or breakout entry is legitimate. It only flags:
      * internal incoherence (long: stop<entry<target; short: stop>entry>target), and
      * an entry so far from the current price it looks like a stale-price anchor,
      * a side that contradicts the BUY/SELL call, or a plan for a different ticker.
    Returns human-readable warnings (empty when coherent or price/plan unavailable).
    """
    warnings: List[str] = []
    if plan is None:
        return warnings
    try:
        side = plan.side
        raw_entry = plan.entry.near if plan.entry else None
        entry_number = _leading_float(raw_entry)
        raw_stop = plan.risk.stop if plan.risk else None
        raw_tp1 = plan.take_profit.tp1 if plan.take_profit else None
    except Exception:
        return warnings

    # The model fills the plan and the call in one go, and nothing tied them together:
    # a "long" plan next to a SELL call (or a plan for MSFT on an ACME report) was
    # published with a "Copy JSON" button. HOLD has no side rule: holding a long or
    # waiting for a short are both fine.
    rec = str(recommendation or "").strip().upper()
    if rec == "SELL" and side == "long":
        warnings.append("plan side long contradicts SELL")
    elif rec == "BUY" and side == "short":
        warnings.append("plan side short contradicts BUY")
    # The headline users see is the Research Manager's call, not the Trader's (the report
    # and signal code read state["recommendation"] first), so a Trader that flipped to BUY
    # got a long plan published next to a SELL headline. Same HOLD exemption as above.
    manager_rec = str(manager_recommendation or "").strip().upper()
    if manager_rec == "SELL" and side == "long":
        warnings.append("plan side long contradicts the Research Manager's SELL")
    elif manager_rec == "BUY" and side == "short":
        warnings.append("plan side short contradicts the Research Manager's BUY")
    plan_ticker = str(getattr(plan, "instrument", "") or "").strip().upper()
    report_ticker = str(ticker or "").strip().upper()
    if report_ticker and not _same_ticker(plan_ticker, report_ticker):
        warnings.append(f"plan is for {plan_ticker or 'no ticker'}, not {report_ticker}")

    # A NaN stop used to pass every check (any comparison with NaN is False), and a 0 or
    # negative level is not something a broker can act on.
    stop = to_positive_price(raw_stop)
    if raw_stop is not None and stop is None:
        warnings.append(f"stop is not a positive price ({raw_stop!r})")
    tp1 = None
    if raw_tp1 is not None and str(raw_tp1).strip():
        tp1 = to_positive_price(_leading_float(raw_tp1))
        if tp1 is None:
            warnings.append(f"take-profit tp1 is not a positive price ({raw_tp1!r})")

    # An entry like "at market" has no number, which used to skip every direction check
    # (a long with stop 500 / tp1 20 at a price of 150 was published). Such an entry fills
    # at the live price, so check against that; with no live price there is nothing to
    # check against, so refuse rather than guess.
    # Only an entry with no number at all means "at the live price"; an entry of 0 or
    # "-150" is a broken level, not a market order, so it must not be swapped for the
    # live price (that would publish it with entry.near = 0).
    entry_is_live_price = False
    entry = to_positive_price(entry_number)
    if entry_number is not None and entry is None:
        warnings.append(f"entry is not a positive price ({raw_entry!r})")
    elif entry is None:
        if current_price:
            entry = current_price
            entry_is_live_price = True
        else:
            warnings.append("entry has no price level")

    # Internal coherence (independent of the current price).
    if side == "long":
        if entry is not None and stop is not None and stop >= entry:
            warnings.append(f"long stop {stop:g} is not below entry {entry:g}")
        if entry is not None and tp1 is not None and tp1 <= entry:
            warnings.append(f"long take-profit tp1 {tp1:g} is not above entry {entry:g}")
    elif side == "short":
        if entry is not None and stop is not None and stop <= entry:
            warnings.append(f"short stop {stop:g} is not above entry {entry:g}")
        if entry is not None and tp1 is not None and tp1 >= entry:
            warnings.append(f"short take-profit tp1 {tp1:g} is not below entry {entry:g}")

    # Detached-from-reality check (only a very large gap — normal pullbacks are fine).
    if current_price and entry is not None and not entry_is_live_price:
        deviation = abs(entry - current_price) / current_price
        if deviation > _STALE_ENTRY_DEVIATION:
            warnings.append(
                f"entry {entry:g} is {deviation * 100:.0f}% from current price "
                f"{current_price:g} (possible stale-price anchor)"
            )
    return warnings


def create_trader(llm):
    def trader_node(state, name):
        company_name = state["company_of_interest"]
        investment_plan = state["investment_plan"]
        events_report = state.get("events_report", "")
        # The Research Manager's call is the report headline; tell the Trader which side the
        # plan must be on. Left out when the call is missing rather than guessing one.
        manager_rec = str(state.get("recommendation") or "").strip().upper()
        if manager_rec not in ("BUY", "SELL", "HOLD"):
            manager_rec = None
        manager_line = (
            f"Research Manager's call: {manager_rec}; build the plan for this call.\n\n"
            if manager_rec
            else ""
        )

        # Ground the trade plan in the live price. Without this the Trader (which has no
        # tools) invents entry/stop/take-profit levels anchored on stale/remembered prices.
        current_price = None
        price_line = (
            "CURRENT MARKET PRICE: unavailable — do NOT invent price levels; base any "
            "levels only on prices explicitly stated in the investment plan below."
        )
        try:
            require_info_service()
            quote = get_quote(company_name) or {}
            # A NaN or 0 quote used to be printed as "CURRENT MARKET PRICE: nan USD" and the
            # plan anchored on it; treat anything that is not a positive finite number as no price.
            cp = to_positive_price(quote.get("current_price"))
            if cp is not None:
                current_price = cp
                currency = (quote.get("currency") or "").strip()
                as_of = quote.get("last_update_time")
                price_line = (
                    f"CURRENT MARKET PRICE: {current_price:g} {currency}".rstrip()
                    + (f" (as of {as_of})" if as_of else "")
                )
        except Exception as e:
            logger.warning(f"[Trader] Could not fetch current quote for {company_name}: {e}")

        context = {
            "role": "user",
            "content": (
                f"Based on a comprehensive analysis by a team of analysts, here is an investment plan "
                f"tailored for {company_name}. This plan incorporates insights from current technical "
                f"market trends, macroeconomic indicators, and social media sentiment. Use this plan as "
                f"a foundation for evaluating your next trading decision.\n\n"
                f"{price_line}\n\n"
                f"{manager_line}"
                f"Deterministic event summary:\n{events_report or 'No deterministic event summary available.'}\n\n"
                f"Proposed Investment Plan: {investment_plan}\n\n"
                f"Leverage these insights to make an informed and strategic decision."
            ),
        }

        messages = [
            {
                "role": "system",
                "content": (
                    f"You are a trading agent analyzing market data to make investment decisions. "
                    f"Based on your analysis, provide a specific recommendation to buy, sell, or hold. "
                    f"In your structured output, provide:\n"
                    f"1) trader_investment_plan: a detailed narrative decision with reasoning and execution notes.\n"
                    f"2) recommendation: exactly one of BUY, SELL, or HOLD.\n"
                    f"3) tps_plan: a structured TPS-YAML v0.1 trade plan object with fields: "
                    f"instrument: exactly '{company_name}', timeframe (default '1D'), side ('long' or 'short'), "
                    f"entry.near (entry price as a number, or price-band string like '123.45 ±1%'), "
                    f"risk.stop (hard stop price as a number), risk.max_loss (default '1%'). "
                    f"Add optional fields only when you can infer them from the analysis. "
                    f"Never fabricate prices. Anchor every level to the CURRENT MARKET PRICE given in the "
                    f"user message — do NOT use stale or remembered prices. YOU decide the entry based on "
                    f"your strategy: it may be at, above, or below the current price (e.g. a limit entry on "
                    f"a pullback is perfectly valid) — just state the reasoning. Keep the plan internally "
                    f"coherent: for a long, stop below entry and take-profit above entry; for a short, "
                    f"mirror this.\n"
                    f"4) key_takeaways: 3-5 one-sentence trader takeaways.\n\n"
                    f"Do not forget to utilize lessons from past decisions to learn from your mistakes. "
                    f"Here are some reflections from similar situations you traded in and the lessons learned: "
                    f"{NO_PAST_MEMORIES}"
                ),
            },
            context,
        ]

        recommendation = None
        tps_plan_yaml = ""
        tps_sanity_warnings: List[str] = []
        tps_withheld_reason: Optional[str] = None
        usage_meta = None
        usage_cb = _UsageCaptureCallback()
        try:
            structured_llm = structured_output(llm, TraderOutput)
            structured_response = structured_llm.invoke(
                messages, config={"callbacks": [usage_cb]}
            )
            trader_investment_plan = structured_response.trader_investment_plan
            if usage_cb.last_message is not None:
                usage_meta = _capture_usage(usage_cb.last_message, llm)
            recommendation = getattr(structured_response, "recommendation", None)
            tps_obj = getattr(structured_response, "tps_plan", None)
            trader_key_takeaways = list(
                getattr(structured_response, "key_takeaways", None) or []
            )[:5]
            trader_key_takeaways = [
                str(t).strip() for t in trader_key_takeaways if str(t).strip()
            ]
            if tps_obj is not None:
                tps_sanity_warnings = _tps_sanity_warnings(
                    tps_obj, current_price, recommendation, company_name, manager_rec
                )
                # Refuse rather than guess: a plan built without a live price has levels the
                # model invented (the schema forces a stop even when told not to), and a plan
                # whose stop/target point the wrong way would lose money if followed. Both
                # used to be published with the warnings only in the log.
                withheld_reasons = ([] if current_price is not None else ["no live price"])
                withheld_reasons += tps_sanity_warnings
                if withheld_reasons:
                    tps_withheld_reason = "; ".join(withheld_reasons)
                    logger.warning(
                        f"[Trader] Withholding TPS plan for {company_name} "
                        f"(current price {current_price}): {tps_withheld_reason}"
                    )
                    withheld_line = f"Trade plan withheld: {tps_withheld_reason}"
                    trader_investment_plan = (
                        f"{trader_investment_plan.rstrip()}\n\n{withheld_line}"
                    )
                    trader_key_takeaways = [withheld_line] + trader_key_takeaways[:4]
                else:
                    # The plan passed the ticker check, possibly only after clean-up
                    # ("BRK.B" for BRK-B, "$AAPL"); publish it under the report's own
                    # symbol so a copied plan doesn't carry the model's spelling.
                    tps_obj.instrument = str(company_name).strip()
                    tps_plan_yaml = _tps_to_json(tps_obj)
            result_message = AIMessage(content=trader_investment_plan)
        except Exception:
            raw_result = llm.invoke(messages)
            usage_meta = _capture_usage(raw_result, llm)
            trader_investment_plan = (
                raw_result.content
                if hasattr(raw_result, "content")
                else str(raw_result)
            )
            result_message = (
                raw_result
                if isinstance(raw_result, BaseMessage)
                else AIMessage(content=trader_investment_plan)
            )
            trader_key_takeaways = []
        out = {
            "messages": [result_message],
            "trader_investment_plan": trader_investment_plan,
            "trader_key_takeaways": trader_key_takeaways,
            "trader_recommendation": recommendation,
            "trader_tps_plan": tps_plan_yaml,
            "report_steps_by_report": {
                "trader_investment_plan": [
                    make_agent_step(
                        agent="Trader",
                        phase="trade_execution",
                        kind="report_synthesis",
                        report_key="trader_investment_plan",
                        status="completed" if recommendation is not None else "fallback",
                        summary="Trader converted the investment plan into an actionable trade plan",
                        output_preview=trader_investment_plan,
                        usage=usage_meta,
                        extra={
                            "recommendation": recommendation,
                            "tps_plan": tps_plan_yaml or None,
                            "key_takeaways": trader_key_takeaways,
                            "current_price": current_price,
                            "tps_sanity_warnings": tps_sanity_warnings or None,
                            "tps_withheld_reason": tps_withheld_reason,
                        },
                    )
                ]
            },
            "sender": name,
        }
        if usage_meta:
            out["report_usage"] = {"trader_investment_plan": usage_meta}
        return out

    return functools.partial(trader_node, name="Trader")
