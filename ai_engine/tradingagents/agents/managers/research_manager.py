from typing import List, Literal
from pydantic import BaseModel, Field

from ai_engine.llm_provider import structured_output
from ai_engine.processing.numbers import to_finite_float, to_positive_price

from ..analysts.helpers import _UsageCaptureCallback, _capture_usage
from ..researchers._debate import NO_PAST_MEMORIES
from ..utils.trace_utils import make_agent_step


class ResearchManagerOutput(BaseModel):
    """Structured output for research manager: strategy narrative, directional call, score and summaries."""
    investment_plan: str = Field(
        description="Comprehensive investment plan with directional thesis, rationale, and strategic actions for the Trader"
    )
    recommendation: Literal["BUY", "SELL", "HOLD"] = Field(
        description="Final actionable recommendation after weighing the debate: BUY, SELL, or HOLD."
    )
    recommendation_score: int = Field(
        ge=1, le=5,
        description="Directional conviction score from 1-5. 1: Very weak/low conviction, 2: Weak conviction, 3: Moderate conviction, 4: Strong conviction, 5: Very strong conviction"
    )
    bull_summary: List[str] = Field(
        default_factory=list,
        description="3-5 bullet points summarizing the bull analyst's key arguments from the debate"
    )
    bear_summary: List[str] = Field(
        default_factory=list,
        description="3-5 bullet points summarizing the bear analyst's key arguments from the debate"
    )
    neutral_summary: List[str] = Field(
        default_factory=list,
        description="3-5 bullet points summarizing the neutral analyst's key arguments from the debate"
    )
    # No return-percentage fields: the model used to fill them even when the valuation
    # refused to compute, and the ticker page turned those guesses into price levels.
    # They are now computed in code from the fair values (see valuation_returns).
    key_takeaways: List[str] = Field(
        default_factory=list,
        description="3-5 one-sentence takeaways for traders from this investment plan and debate resolution.",
    )


VALUATION_NOT_AVAILABLE = (
    "Valuation figures: not available\n"
    "Do NOT invent return percentages from fair values: none were computed."
)


def _fmt(value) -> str:
    return "n/a" if value is None else f"{value:,.2f}"


def _valuation_figures(state):
    """(bear, base, bull, price) from the state; each is None when unusable.

    The state has no current-price field: the valuation_bridge that holds it is not part
    of AgentState, so LangGraph drops it. current_discount_pct is defined as
    (base - price) / base * 100, so the price the valuation used is recovered from it.
    """
    base = to_positive_price(state.get("fair_value_base"))
    bear = to_positive_price(state.get("fair_value_bear"))
    bull = to_positive_price(state.get("fair_value_bull"))
    discount = to_finite_float(state.get("current_discount_pct"))
    price = (
        to_positive_price(base * (1 - discount / 100))
        if base is not None and discount is not None
        else None
    )
    return bear, base, bull, price


def valuation_returns(state) -> dict:
    """Return scenarios (%) computed from the fair values, never from the model.

    The model used to supply these and kept giving numbers even when the valuation
    refused to compute, which broke "refuse to compute rather than guess". A scenario
    with no fair value (or no price) is None so the ticker page hides it.
    """
    bear, base, bull, price = _valuation_figures(state)

    def _ret(fair):
        if fair is None or price is None:
            return None
        return round((fair / price - 1) * 100, 1)

    return {
        "expected_return_pct": _ret(base),
        "bear_case_return_pct": _ret(bear),
        "bull_case_return_pct": _ret(bull),
    }


def build_valuation_figures_block(state) -> str:
    """The Valuation Analyst's headline numbers, so the plan's narrative uses the real ones.

    The debate history never carries them, so without this block the model guessed them.
    Only the headline numbers go in, not the whole valuation report.
    """
    bear, base, bull, price = _valuation_figures(state)
    if base is None:
        # No base fair value means the valuation refused to compute (or never ran):
        # say so plainly rather than let the model make up a number.
        return VALUATION_NOT_AVAILABLE
    score = state.get("valuation_score")
    score_text = str(score) if isinstance(score, int) and not isinstance(score, bool) else "n/a"
    lines = [
        "Valuation Analyst figures:",
        f"- Bear-case fair value: {_fmt(bear)}",
        f"- Base-case fair value: {_fmt(base)}",
        f"- Bull-case fair value: {_fmt(bull)}",
        f"- Valuation score (1-5): {score_text}",
        f"- Current price used by the valuation: {_fmt(price)}",
    ]
    if price is None:
        lines.append(
            "The current price is not available: do NOT invent return percentages from these fair values."
        )
    elif bear is None or bull is None:
        lines.append(
            "Where a fair value is n/a, do NOT invent one or a return for that scenario."
        )
    return "\n".join(lines)


def create_research_manager(llm):
    def research_manager_node(state) -> dict:
        history = state["investment_debate_state"].get("history", "")
        # The analyst reports were only read to look up past memories and are not put in
        # this prompt. The three required ones are still read so a state missing them fails
        # with the same KeyError as before.
        state["market_report"], state["sentiment_report"], state["fundamentals_report"]
        events_report = state.get("events_report", "")

        investment_debate_state = state["investment_debate_state"]
        valuation_block = build_valuation_figures_block(state)

        # Build on the prior investment plan for this ticker (cumulative continuity).
        # The prior plan is seeded into state["prior_reports"] alongside the analyst reports;
        # here the fresh inputs are the CURRENT analyst reports + debate (not tool calls).
        prior_plan = (state.get("prior_reports") or {}).get("investment_plan")
        prior_date = state.get("prior_analysis_date") or "your previous analysis"
        prior_plan_block = ""
        if prior_plan and prior_plan.strip():
            prior_plan_block = f"""

## BUILD ON YOUR PRIOR INVESTMENT PLAN
Below is YOUR prior investment plan for this ticker from {prior_date} — your standing thesis and recommendation. The analyst reports and debate in this prompt are the CURRENT, fresh inputs.
- Carry forward the parts of the thesis that still hold; update or reverse them where the current analysis and debate have changed the picture. Treat the prior plan as a PRIOR, not a commitment.
- Produce a COMPLETE, self-contained investment plan for today written as a standalone narrative — do NOT write it as a diff.
- Close with a SHORT note on what changed since {prior_date}, explicitly calling out any change in the directional recommendation (e.g. BUY → HOLD) and the reason for it.

--- BEGIN YOUR PRIOR INVESTMENT PLAN ({prior_date}) ---
{prior_plan}
--- END YOUR PRIOR INVESTMENT PLAN ---
"""

        prompt = f"""As the portfolio manager and debate facilitator, your role is to critically evaluate this round of debate between the Bull, Bear, and Neutral analysts and make an honest directional call: align with the bear analyst (bearish/sell), the bull analyst (bullish/buy), or take the neutral/hold stance when the evidence is genuinely mixed, uncertain, or when the risk/reward does not clearly favor action.

Summarize the key points from all three sides concisely, focusing on the most compelling evidence or reasoning. Weigh the Neutral analyst's balanced perspective when reconciling the bull and bear cases. Your directional stance must be clear and actionable for the Trader. Avoid defaulting to hold-bias simply because both sides have valid points; commit to a stance grounded in the debate's strongest arguments. That said, a HOLD is the right call when signals are genuinely conflicting, conviction is low, or the risk/reward does not clearly favor entering or exiting a position.

**CRITICAL: You MUST provide a final `recommendation` of exactly BUY, SELL, or HOLD reflecting your directional call — this is the authoritative trade signal.**

Additionally, develop a detailed investment plan for the trader. This should include:

Directional Stance: A clear thesis (bullish, bearish, or hold/neutral) supported by the most convincing arguments.
Rationale: An explanation of why these arguments lead to your conclusion.
Strategic Actions: Concrete steps the Trader can use to implement the plan (including waiting/monitoring if the stance is hold).
Take into account your past mistakes on similar situations. Use these insights to refine your decision-making and ensure you are learning and improving. Present your analysis conversationally, as if speaking naturally.

**Formatting:** Structure the investment plan for readability: use clear paragraphs and subparagraphs, Markdown tables for key data or comparisons (e.g. bull vs bear points, return scenarios), and headings (## or ###) to organize sections. Avoid long unbroken blocks of text so the output is well organized and easy to scan. 

**CRITICAL: You MUST provide a Conviction Score between 1-5 as part of your structured output. This score measures how strongly and clearly the directional thesis (bullish, bearish, or hold) is supported by the debate — it is NOT a quality rating of the recommendation, but a measure of directional conviction.**
- Scoring guidelines:
  * 1: Very weak directional conviction, highly mixed signals, unclear direction
  * 2: Weak directional conviction, mostly mixed signals
  * 3: Moderate directional conviction, balanced arguments, moderate clarity
  * 4: Strong directional conviction, clear signals, well-supported thesis
  * 5: Very strong directional conviction, very clear signals, strongly supported thesis
- Base your score on: clarity of signals, strength of arguments, confidence in directional stance, alignment of evidence, and overall conviction

**CRITICAL: You MUST provide bull_summary, bear_summary, and neutral_summary as lists of 3-5 bullet points each:**
- bull_summary: Summarize the bull analyst's key arguments in a short list (each item one sentence).
- bear_summary: Summarize the bear analyst's key arguments in a short list (each item one sentence).
- neutral_summary: Summarize the neutral analyst's key arguments in a short list (each item one sentence).

**CRITICAL: You MUST provide key_takeaways as a list of 3-5 one-sentence trader-facing takeaways summarizing the plan and thesis.**

Here are your past reflections on mistakes:
\"{NO_PAST_MEMORIES}\"

Deterministic event context:
{events_report if events_report else "No deterministic event summary available."}

{valuation_block}
{prior_plan_block}
Here is the debate:
Debate History:
{history}"""
        
        # Return scenarios come from the fair values, never from the model, so they are
        # the same whether or not the structured call succeeds.
        returns = valuation_returns(state)
        expected_return_pct = returns["expected_return_pct"]
        bear_case_return_pct = returns["bear_case_return_pct"]
        bull_case_return_pct = returns["bull_case_return_pct"]
        usage_meta = None
        usage_cb = _UsageCaptureCallback()
        try:
            structured_llm = structured_output(llm, ResearchManagerOutput)
            structured_response = structured_llm.invoke(
                prompt, config={"callbacks": [usage_cb]}
            )
            investment_plan = structured_response.investment_plan
            if usage_cb.last_message is not None:
                usage_meta = _capture_usage(usage_cb.last_message, llm)
            recommendation = getattr(structured_response, "recommendation", None)
            recommendation_score = structured_response.recommendation_score
            bull_summary = getattr(structured_response, "bull_summary", None) or []
            bear_summary = getattr(structured_response, "bear_summary", None) or []
            neutral_summary = getattr(structured_response, "neutral_summary", None) or []
            plan_key_takeaways = list(
                getattr(structured_response, "key_takeaways", None) or []
            )[:5]
            plan_key_takeaways = [str(t).strip() for t in plan_key_takeaways if str(t).strip()]

            # Create a regular response object for compatibility
            class Response:
                def __init__(self, content):
                    self.content = content
            response = Response(investment_plan)
        except Exception:
            response = llm.invoke(prompt)
            investment_plan = response.content
            usage_meta = _capture_usage(response, llm)
            recommendation = None
            recommendation_score = None
            bull_summary = []
            bear_summary = []
            neutral_summary = []
            plan_key_takeaways = []

        new_investment_debate_state = {
            "judge_decision": investment_plan,
            "history": investment_debate_state.get("history", ""),
            "bear_history": investment_debate_state.get("bear_history", ""),
            "bull_history": investment_debate_state.get("bull_history", ""),
            "neutral_history": investment_debate_state.get("neutral_history", ""),
            "latest_speaker": investment_debate_state.get("latest_speaker", ""),
            "current_response": investment_plan,
            "count": investment_debate_state["count"],
        }

        out = {
            "investment_debate_state": new_investment_debate_state,
            "investment_plan": investment_plan,
            "investment_plan_key_takeaways": plan_key_takeaways,
            "recommendation": recommendation,
            "recommendation_score": recommendation_score,
            "bull_summary": bull_summary,
            "bear_summary": bear_summary,
            "neutral_summary": neutral_summary,
            "expected_return_pct": expected_return_pct,
            "bear_case_return_pct": bear_case_return_pct,
            "bull_case_return_pct": bull_case_return_pct,
            "report_steps_by_report": {
                "investment_plan": [
                    make_agent_step(
                        agent="Research Manager",
                        phase="investment_decision",
                        kind="report_synthesis",
                        report_key="investment_plan",
                        status="completed" if recommendation_score is not None else "fallback",
                        summary="Research Manager synthesized the analyst debate into the investment plan",
                        output_preview=investment_plan,
                        usage=usage_meta,
                        extra={
                            "recommendation": recommendation,
                            "recommendation_score": recommendation_score,
                            "bull_summary": bull_summary,
                            "bear_summary": bear_summary,
                            "neutral_summary": neutral_summary,
                            "key_takeaways": plan_key_takeaways,
                            "expected_return_pct": expected_return_pct,
                            "bear_case_return_pct": bear_case_return_pct,
                            "bull_case_return_pct": bull_case_return_pct,
                        },
                    )
                ]
            },
        }
        if usage_meta:
            out["report_usage"] = {"investment_plan": usage_meta}
        return out

    return research_manager_node
