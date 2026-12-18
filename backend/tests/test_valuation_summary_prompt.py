"""The model must be told to copy valuation_summary from a tool it actually has.

The old summary-table tool was never in the valuation analyst's tool
list, yet the prompt and the Field description told the model to match its
output. These checks keep both texts pointed at calculate_multi_method_valuation.
"""

from ai_engine.tradingagents.agents.analysts import valuation_analyst
from ai_engine.tradingagents.agents.analysts.prompts import (
    VALUATION_ANALYST_SYSTEM_MESSAGE,
)
from ai_engine.tradingagents.agents.analysts.valuation_analyst import (
    ValuationAnalysisOutput,
)
from ai_engine.tradingagents.agents.utils import valuation_tools

# Split so a repo-wide grep for the removed name stays empty.
DEAD_TOOL = "calculate_valuation_summary" + "_table"


def test_prompt_points_valuation_summary_at_multi_method_tool():
    line = next(
        l for l in VALUATION_ANALYST_SYSTEM_MESSAGE.splitlines()
        if "**valuation_summary**" in l
    )
    assert "calculate_multi_method_valuation" in line
    assert DEAD_TOOL not in VALUATION_ANALYST_SYSTEM_MESSAGE


def test_field_description_points_at_multi_method_tool():
    desc = ValuationAnalysisOutput.model_fields["valuation_summary"].description
    assert "calculate_multi_method_valuation" in desc
    assert DEAD_TOOL not in desc


def test_dead_summary_table_tool_is_gone_but_helper_stays():
    assert not hasattr(valuation_tools, DEAD_TOOL)
    assert not hasattr(valuation_analyst, DEAD_TOOL)
    assert callable(valuation_tools.calculate_valuation_summary)
