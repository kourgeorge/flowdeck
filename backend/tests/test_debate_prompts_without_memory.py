"""Exact prompts the researchers, Research Manager and Trader send in production.

Each of these nodes used to take a per-agent vector memory, but nothing ever wrote to
it, so get_memories always returned [] and every prompt carried the literal "No past
memories found.". The memory was removed (T-418) because building five of them per
analysis was slow and could fail on a missing embedding config. These prompts were
captured with an empty memory before the removal; they must stay word for word the same.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from ai_engine.tradingagents.agents.managers import research_manager as rm_module
from ai_engine.tradingagents.agents.trader import trader as trader_mod


class _StubLLM:
    def __init__(self):
        self.prompts = []

    def invoke(self, prompt, **kwargs):
        self.prompts.append(prompt)
        return SimpleNamespace(content="stub reply", response_metadata={}, usage_metadata=None)


def _capturing_structured_output(captured):
    # Records what the node asks the structured model, then fails so the node takes its
    # plain-text fallback and needs no real schema-shaped answer.
    def fake(llm, schema):
        class _Structured:
            def invoke(self, prompt, config=None):
                captured.append(prompt)
                raise ValueError("stub: no structured answer")

        return _Structured()

    return fake


_DEBATE_RESOURCES = (
    "Market research report: Market data\n"
    "News & sentiment report: News & sentiment data\n"
    "Company fundamentals report: Fundamentals data\n"
    "Advanced technical analysis report: Technical data\n"
    "Deterministic event summary: Events data\n"
    "Conversation history of the debate: Prior debate history\n"
)

_NO_MEMORY_LINE = "Reflections from similar situations and lessons learned: No past memories found.\n"

_EXPECTED_DEBATE_PROMPTS = {
    "Bull": (
        "You are a Bull Analyst advocating for investing in the stock. Your task is to build a strong, evidence-based case emphasizing growth potential, competitive advantages, and positive market indicators. Leverage the provided research and data to address concerns and counter bearish arguments effectively.\n"
        "\n"
        "Key points to focus on:\n"
        "- Growth Potential: Highlight the company's market opportunities, revenue projections, and scalability.\n"
        "- Competitive Advantages: Emphasize factors like unique products, strong branding, or dominant market positioning.\n"
        "- Positive Indicators: Use financial health, industry trends, and recent positive news as evidence.\n"
        "- Bear Counterpoints: Critically analyze the bear argument with specific data and sound reasoning, addressing concerns thoroughly and showing why the bull perspective holds stronger merit.\n"
        "- Engagement: Present your argument in a conversational style, engaging directly with the bear analyst's points and debating effectively rather than just listing data.\n"
        "\n"
        "Resources available:\n"
        + _DEBATE_RESOURCES
        + "Last bear argument: Opponent response\n"
        + _NO_MEMORY_LINE
        + "Use this information to deliver a compelling bull argument, refute the bear's concerns, and engage in a dynamic debate that demonstrates the strengths of the bull position. You must also address reflections and learn from lessons and mistakes you made in the past.\n"
    ),
    "Bear": (
        "You are a Bear Analyst making the case against investing in the stock. Your goal is to present a well-reasoned argument emphasizing risks, challenges, and negative indicators. Leverage the provided research and data to highlight potential downsides and counter bullish arguments effectively.\n"
        "\n"
        "Key points to focus on:\n"
        "\n"
        "- Risks and Challenges: Highlight factors like market saturation, financial instability, or macroeconomic threats that could hinder the stock's performance.\n"
        "- Competitive Weaknesses: Emphasize vulnerabilities such as weaker market positioning, declining innovation, or threats from competitors.\n"
        "- Negative Indicators: Use evidence from financial data, market trends, or recent adverse news to support your position.\n"
        "- Bull Counterpoints: Critically analyze the bull argument with specific data and sound reasoning, exposing weaknesses or over-optimistic assumptions.\n"
        "- Engagement: Present your argument in a conversational style, directly engaging with the bull analyst's points and debating effectively rather than simply listing facts.\n"
        "\n"
        "Resources available:\n"
        "\n"
        + _DEBATE_RESOURCES
        + "Last bull argument: Opponent response\n"
        + _NO_MEMORY_LINE
        + "Use this information to deliver a compelling bear argument, refute the bull's claims, and engage in a dynamic debate that demonstrates the risks and weaknesses of investing in the stock. You must also address reflections and learn from lessons and mistakes you made in the past.\n"
    ),
    "Neutral": (
        "You are a Neutral Analyst providing a balanced, moderate perspective in the debate over investing in the stock. Your role is to weigh both the bull and bear arguments critically, pointing out where each side may be overly optimistic or overly pessimistic, and to advocate for a well-rounded, sustainable view.\n"
        "\n"
        "Key points to focus on:\n"
        "- Balance: Weigh the strongest growth arguments against the most credible risks; avoid anchoring to either extreme.\n"
        "- Critique both sides: Show where the bull case may be over-optimistic and where the bear case may be overly cautious, using specific data.\n"
        "- Broader context: Factor in market trends, macroeconomic conditions, valuation, and uncertainty when the evidence is genuinely mixed.\n"
        "- Engagement: Present your argument conversationally, directly engaging with the bull and bear analysts' points rather than just listing data.\n"
        "\n"
        "Resources available:\n"
        + _DEBATE_RESOURCES
        + "Last argument in the debate: Opponent response\n"
        + _NO_MEMORY_LINE
        + "Use this information to deliver a balanced perspective, challenge the weaknesses in both the bull and bear positions, and argue for the most reliable, moderate reading of the evidence. If there are no responses from the other viewpoints yet, do not hallucinate and just present your balanced point. You must also address reflections and learn from lessons and mistakes you made in the past.\n"
    ),
}


@pytest.mark.parametrize("side", ["Bull", "Bear", "Neutral"])
def test_researcher_prompt_says_no_past_memories(side):
    import importlib

    lower = side.lower()
    module = importlib.import_module(f"ai_engine.tradingagents.agents.researchers.{lower}_researcher")
    create = getattr(module, f"create_{lower}_researcher")
    state = {
        "investment_debate_state": {
            "history": "Prior debate history",
            "bull_history": "",
            "bear_history": "",
            "neutral_history": "",
            "current_response": "Opponent response",
            "count": 0,
        },
        "market_report": "Market data",
        "sentiment_report": "News & sentiment data",
        "fundamentals_report": "Fundamentals data",
        "technical_report": "Technical data",
        "events_report": "Events data",
    }

    llm = _StubLLM()
    create(llm)(state)

    assert llm.prompts == [_EXPECTED_DEBATE_PROMPTS[side]]


_EXPECTED_RESEARCH_MANAGER_PROMPT = """As the portfolio manager and debate facilitator, your role is to critically evaluate this round of debate between the Bull, Bear, and Neutral analysts and make an honest directional call: align with the bear analyst (bearish/sell), the bull analyst (bullish/buy), or take the neutral/hold stance when the evidence is genuinely mixed, uncertain, or when the risk/reward does not clearly favor action.

Summarize the key points from all three sides concisely, focusing on the most compelling evidence or reasoning. Weigh the Neutral analyst's balanced perspective when reconciling the bull and bear cases. Your directional stance must be clear and actionable for the Trader. Avoid defaulting to hold-bias simply because both sides have valid points; commit to a stance grounded in the debate's strongest arguments. That said, a HOLD is the right call when signals are genuinely conflicting, conviction is low, or the risk/reward does not clearly favor entering or exiting a position.

**CRITICAL: You MUST provide a final `recommendation` of exactly BUY, SELL, or HOLD reflecting your directional call — this is the authoritative trade signal.**

Additionally, develop a detailed investment plan for the trader. This should include:

Directional Stance: A clear thesis (bullish, bearish, or hold/neutral) supported by the most convincing arguments.
Rationale: An explanation of why these arguments lead to your conclusion.
Strategic Actions: Concrete steps the Trader can use to implement the plan (including waiting/monitoring if the stance is hold).
Take into account your past mistakes on similar situations. Use these insights to refine your decision-making and ensure you are learning and improving. Present your analysis conversationally, as if speaking naturally.

**Formatting:** Structure the investment plan for readability: use clear paragraphs and subparagraphs, Markdown tables for key data or comparisons (e.g. bull vs bear points, return scenarios), and headings (## or ###) to organize sections. Avoid long unbroken blocks of text so the output is well organized and easy to scan.\x20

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

**CRITICAL: You MUST provide numerical return expectations as percentages from current price (e.g. over a 12-month horizon):**
- expected_return_pct: Base-case expected percentage return (e.g. 0.64 for +0.64%).
- bear_case_return_pct: Downside scenario percentage return (e.g. -12.87 for -12.87%).
- bull_case_return_pct: Upside scenario percentage return (e.g. 9.41 for +9.41%).
Use the debate, analyst reports (especially the Valuation Analyst's fair value scenarios if available), and your view to estimate these three numbers. They must be numeric (can be negative for bear). If the Valuation Analyst has provided bear/base/bull fair values, use those as the foundation for calculating return percentages.

**CRITICAL: You MUST provide key_takeaways as a list of 3-5 one-sentence trader-facing takeaways summarizing the plan and thesis.**

Here are your past reflections on mistakes:
"No past memories found."

Deterministic event context:
Events data

Valuation figures: not available
Do NOT invent return percentages from fair values: none were computed. Base the three return figures on the debate alone and keep them modest.

Here is the debate:
Debate History:
Debate history"""


def test_research_manager_prompt_says_no_past_memories(monkeypatch):
    captured = []
    monkeypatch.setattr(rm_module, "structured_output", _capturing_structured_output(captured))
    state = {
        "market_report": "Market data",
        "sentiment_report": "Sentiment data",
        "fundamentals_report": "Fundamentals data",
        "sec_report": "SEC data",
        "technical_report": "Technical data",
        "valuation_report": "Valuation data",
        "events_report": "Events data",
        "investment_debate_state": {"history": "Debate history", "count": 1},
    }

    llm = _StubLLM()
    rm_module.create_research_manager(llm)(state)

    # Same prompt to the structured call and to the plain-text fallback.
    assert captured == [_EXPECTED_RESEARCH_MANAGER_PROMPT]
    assert llm.prompts == [_EXPECTED_RESEARCH_MANAGER_PROMPT]


_EXPECTED_TRADER_MESSAGES = [
    {
        "role": "system",
        "content": (
            "You are a trading agent analyzing market data to make investment decisions. Based on your analysis, provide a specific recommendation to buy, sell, or hold. In your structured output, provide:\n"
            "1) trader_investment_plan: a detailed narrative decision with reasoning and execution notes.\n"
            "2) recommendation: exactly one of BUY, SELL, or HOLD.\n"
            "3) tps_plan: a structured TPS-YAML v0.1 trade plan object with fields: instrument (ticker), timeframe (default '1D'), side ('long' or 'short'), entry.near (entry price as a number, or price-band string like '123.45 ±1%'), risk.stop (hard stop price as a number), risk.max_loss (default '1%'). Add optional fields only when you can infer them from the analysis. Never fabricate prices. Anchor every level to the CURRENT MARKET PRICE given in the user message — do NOT use stale or remembered prices. YOU decide the entry based on your strategy: it may be at, above, or below the current price (e.g. a limit entry on a pullback is perfectly valid) — just state the reasoning. Keep the plan internally coherent: for a long, stop below entry and take-profit above entry; for a short, mirror this.\n"
            "4) key_takeaways: 3-5 one-sentence trader takeaways.\n"
            "\n"
            "Do not forget to utilize lessons from past decisions to learn from your mistakes. Here are some reflections from similar situations you traded in and the lessons learned: No past memories found."
        ),
    },
    {
        "role": "user",
        "content": (
            "Based on a comprehensive analysis by a team of analysts, here is an investment plan tailored for ACME. This plan incorporates insights from current technical market trends, macroeconomic indicators, and social media sentiment. Use this plan as a foundation for evaluating your next trading decision.\n"
            "\n"
            "CURRENT MARKET PRICE: 151 USD\n"
            "\n"
            "Deterministic event summary:\n"
            "Events data\n"
            "\n"
            "Proposed Investment Plan: Plan text\n"
            "\n"
            "Leverage these insights to make an informed and strategic decision."
        ),
    },
]


def test_trader_prompt_says_no_past_memories(monkeypatch):
    captured = []
    monkeypatch.setattr(trader_mod, "structured_output", _capturing_structured_output(captured))
    monkeypatch.setattr(trader_mod, "require_info_service", lambda: None)
    monkeypatch.setattr(trader_mod, "get_quote", lambda ticker: {"current_price": 151.0, "currency": "USD"})
    state = {"company_of_interest": "ACME", "investment_plan": "Plan text", "events_report": "Events data"}

    llm = _StubLLM()
    trader_mod.create_trader(llm)(state)

    assert captured == [_EXPECTED_TRADER_MESSAGES]
    assert llm.prompts == [_EXPECTED_TRADER_MESSAGES]
