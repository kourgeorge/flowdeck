"""Shared debate-turn node for the Bull, Bear and Neutral researchers.

The three researchers used to be near-copies of one function, and the Neutral one
(untested at the time) was the easiest to let drift. Each side now passes only its own
text; everything else about a debate turn lives here once.
"""

from ..analysts.helpers import _capture_usage
from ..utils.trace_utils import make_agent_step

_HISTORY_KEYS = ("bull_history", "bear_history", "neutral_history")


def create_debate_researcher(
    llm,
    memory,
    *,
    side: str,
    intro: str,
    last_argument_label: str,
    closing: str,
):
    """Build a graph node that adds one debate turn for ``side``.

    ``intro`` is everything in the prompt before the market research line, including
    "Resources available:" and whatever blank lines follow it; it is passed whole
    because the sides do not share the same blank-line layout and the prompts must stay
    word for word as they were.
    """
    lower = side.lower()
    own_history_key = f"{lower}_history"
    agent_name = f"{side} Researcher"

    def node(state) -> dict:
        investment_debate_state = state["investment_debate_state"]
        history = investment_debate_state.get("history", "")

        current_response = investment_debate_state.get("current_response", "")
        market_research_report = state["market_report"]
        sentiment_report = state["sentiment_report"]
        fundamentals_report = state["fundamentals_report"]
        technical_report = state.get("technical_report", "")
        events_report = state.get("events_report", "")

        curr_situation = f"{market_research_report}\n\n{sentiment_report}\n\n{fundamentals_report}"
        if technical_report:
            curr_situation += f"\n\n{technical_report}"
        if events_report:
            curr_situation += f"\n\n{events_report}"
        past_memories = memory.get_memories(curr_situation, n_matches=2)

        past_memory_str = ""
        for rec in past_memories:
            past_memory_str += rec["recommendation"] + "\n\n"
        if not past_memories:
            past_memory_str = "No past memories found."

        prompt = f"""{intro}Market research report: {market_research_report}
News & sentiment report: {sentiment_report}
Company fundamentals report: {fundamentals_report}
{f"Advanced technical analysis report: {technical_report}" if technical_report else ""}
{f"Deterministic event summary: {events_report}" if events_report else ""}
Conversation history of the debate: {history}
{last_argument_label}: {current_response}
Reflections from similar situations and lessons learned: {past_memory_str}
{closing}
"""

        response = llm.invoke(prompt)

        usage_meta = _capture_usage(response, llm)

        argument = f"{side} Analyst: {response.content}"

        new_investment_debate_state = {"history": history + "\n" + argument}
        for key in _HISTORY_KEYS:
            if key == own_history_key:
                new_investment_debate_state[key] = investment_debate_state.get(key, "") + "\n" + argument
            else:
                new_investment_debate_state[key] = investment_debate_state.get(key, "")
        new_investment_debate_state.update(
            {
                "latest_speaker": side,
                "current_response": argument,
                "count": investment_debate_state["count"] + 1,
            }
        )

        out = {"investment_debate_state": new_investment_debate_state}
        if usage_meta:
            out["report_usage"] = {f"{lower}_researcher": usage_meta}
        out["report_steps_by_report"] = {
            "investment_plan": [
                make_agent_step(
                    agent=agent_name,
                    phase="investment_debate",
                    kind="debate_turn",
                    report_key="investment_plan",
                    round_number=investment_debate_state["count"] + 1,
                    status="completed",
                    summary=f"{agent_name} added a debate turn",
                    message_preview=prompt,
                    output_preview=argument,
                    usage=usage_meta,
                )
            ]
        }
        return out

    node.__name__ = f"{lower}_node"
    return node
