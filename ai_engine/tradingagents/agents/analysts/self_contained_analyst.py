"""
Self-contained analyst implementation using proper ReAct pattern.

This module provides a complete analyst node that handles all tool calling
internally without requiring external graph loops.
"""

import json
import logging
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List

from langchain_core.messages import HumanMessage, ToolMessage
from pydantic import BaseModel

from ai_engine.llm_provider import structured_output

from .helpers import _capture_usage, try_structured_response
from ..utils.resource_extraction import extract_resources_from_tool
from ..utils.trace_utils import make_agent_step


logger = logging.getLogger(__name__)

_FINAL_REPORT_INSTRUCTION = (
    "You have finished gathering data. Write the complete final report now, "
    "using only the tool results above."
)


def _message_text(message: Any) -> str:
    """Text of an AIMessage, including Responses-API style list-of-blocks content."""
    content = getattr(message, "content", message)
    if isinstance(content, list):
        return "".join(
            block.get("text", "") if isinstance(block, dict) else str(block)
            for block in content
        )
    return content if isinstance(content, str) else str(content)


def _json_safe(value: Any) -> Any:
    """Convert arbitrary values into JSON-safe data for persistence."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_json_safe(v) for v in value]
    return str(value)


def _parse_tool_output_snapshot(tool_result: Any) -> Any:
    """Preserve the tool result as structured JSON when possible, otherwise as text."""
    if isinstance(tool_result, str):
        stripped = tool_result.strip()
        if stripped.startswith("{") or stripped.startswith("["):
            try:
                return json.loads(stripped)
            except Exception:
                return tool_result
        return tool_result
    return _json_safe(tool_result)


def _valuation_unavailable_reason(snapshot: Any) -> str:
    """Reason the valuation result is untrustworthy, or "" when it is usable."""
    if not isinstance(snapshot, dict):
        return "valuation tool returned an unparseable payload"
    if snapshot.get("error"):
        return str(snapshot["error"])
    if snapshot.get("valuation_available") is False:
        return str(snapshot.get("valuation_unavailable_reason", "unknown reason"))
    return ""


# Fields where the tool's "n/a" answer (None, or {} for the dicts) must win over
# whatever the model wrote. Since T-231 calculate_valuation_summary returns a null
# bear/bull fair value when any weighted method has no real value in that case, and
# then leaves the distribution and scenario interpretation empty. Models still fill
# these with plausible numbers (the prompt used to call them REQUIRED floats), so
# the prompt alone is not enough: refuse to show a number the tool would not compute.
_TOOL_NULL_FIELDS = ("fair_value_bear", "fair_value_bull")
_TOOL_EMPTY_DICT_FIELDS = ("probability_distribution", "scenario_interpretation")
# Per-method scenarios can be None on their own (a bear DCF that does not cover net
# debt). Blanking only the headline fair_value_bear (T-240) still let the model's
# invented dcf.bear reach the report card and the API.
_TOOL_METHOD_FIELDS = ("dcf", "pe_comps", "ev_ebitda")
_SCENARIO_KEYS = ("bear", "base", "bull")
# calculate_valuation_summary builds these deterministically from the method values,
# so the model has nothing to add; its copy was the source of made-up summary rows.
_TOOL_SUMMARY_KEYS = ("rows", "weighted_avg")


def _enforce_tool_na_scenarios(extra_state: Dict[str, Any], snapshot: Any) -> Dict[str, Any]:
    """Overwrite model output with None / {} where the valuation tool returned that.

    Only fields the tool actually returned are touched: a missing key (the index/ETF
    path has no distribution) says nothing about what the model may show.
    """
    if not isinstance(snapshot, dict):
        return extra_state
    for field in _TOOL_NULL_FIELDS:
        if field in snapshot and snapshot[field] is None and field in extra_state:
            extra_state[field] = None
    for field in _TOOL_EMPTY_DICT_FIELDS:
        if field in snapshot and not snapshot[field] and field in extra_state:
            extra_state[field] = {}
    for field in _TOOL_METHOD_FIELDS:
        tool_method = snapshot.get(field)
        model_method = extra_state.get(field)
        if not isinstance(tool_method, dict) or not isinstance(model_method, dict):
            continue
        for scenario in _SCENARIO_KEYS:
            if scenario in tool_method and tool_method[scenario] is None:
                model_method[scenario] = None
    tool_summary = snapshot.get("valuation_summary")
    model_summary = extra_state.get("valuation_summary")
    if isinstance(tool_summary, dict) and isinstance(model_summary, dict):
        for key in _TOOL_SUMMARY_KEYS:
            if key in tool_summary:
                model_summary[key] = _json_safe(tool_summary[key])
    return extra_state


def _format_tool_output_preview(snapshot: Any, max_chars: int = 4500) -> str:
    """Create a compact preview for UI inspection while keeping the full snapshot separately."""
    try:
        if isinstance(snapshot, (dict, list)):
            text = json.dumps(snapshot, indent=2, sort_keys=True, default=str)
        else:
            text = str(snapshot)
    except Exception:
        text = str(snapshot)
    if len(text) <= max_chars:
        return text
    return text[:max_chars].rstrip() + "\n...[truncated preview]"


def build_tool_resource_snapshots(
    tool_name: str,
    tool_args: Dict[str, Any],
    tool_result: Any,
) -> List[Dict[str, Any]]:
    """Build persisted resource entries with the actual tool data snapshot."""
    tool_input = _json_safe(tool_args or {})
    tool_output = _parse_tool_output_snapshot(tool_result)
    tool_output_preview = _format_tool_output_preview(tool_output)
    tool_result_text = (
        tool_result if isinstance(tool_result, str) else json.dumps(_json_safe(tool_result), default=str)
    )
    captured_at = datetime.now(timezone.utc).isoformat()

    resource_entries = extract_resources_from_tool(tool_name, tool_args or {}, tool_result_text)
    if not resource_entries:
        ticker = str((tool_args or {}).get("ticker") or (tool_args or {}).get("symbol") or "").strip().upper()
        resource_entries = [{
            "type": "tool",
            "ticker": ticker or None,
            "description": tool_name,
        }]

    snapshots: List[Dict[str, Any]] = []
    for entry in resource_entries:
        snapshot_entry = dict(entry)
        snapshot_entry["tool_name"] = tool_name
        snapshot_entry["tool_input"] = tool_input
        snapshot_entry["tool_output"] = tool_output
        snapshot_entry["tool_output_preview"] = tool_output_preview
        snapshot_entry["captured_at"] = captured_at
        snapshots.append(snapshot_entry)
    return snapshots


def run_self_contained_analyst(
    state: Dict[str, Any],
    llm: Any,
    tools: List[Callable],
    prompt_builder: Callable,
    structured_output_class: type[BaseModel],
    score_field: str,
    report_field: str,
    agent_name: str,
    max_iterations: int = 5,
) -> Dict[str, Any]:
    """
    Run a self-contained analyst that handles all tool calling internally.
    
    This implements the ReAct pattern properly:
    1. Think (LLM decides what to do)
    2. Act (Execute tools if needed)
    3. Observe (Get tool results)
    4. Repeat until done
    5. Return final report
    
    All of this happens in ONE graph node execution, eliminating external loops.
    
    Args:
        state: Current agent state
        llm: Language model to use
        tools: List of tools available to the analyst
        prompt_builder: Function to build the analyst prompt
        structured_output_class: Pydantic model for structured output
        score_field: Name of the score field in structured output (e.g., "technical_score")
        report_field: Name of the report field in state (e.g., "technical_report")
        agent_name: Name of the analyst (for logging)
        max_iterations: Maximum number of tool-calling iterations
    
    Returns:
        Dictionary with report, score, usage metadata, and resources
    """
    # Validate that score_field exists in the structured output class
    # Use model_fields for Pydantic V2 compatibility
    model_fields = getattr(structured_output_class, 'model_fields', None) or getattr(structured_output_class, '__fields__', {})
    if score_field not in model_fields:
        raise ValueError(
            f"{agent_name}: score_field '{score_field}' not found in {structured_output_class.__name__}. "
            f"Available fields: {list(model_fields.keys())}"
        )
    current_date = state["trade_date"]
    ticker = state["company_of_interest"]
    
    # Build prompt. If a prior completed run seeded this aspect's report into state,
    # pass it through so the analyst updates it instead of starting from scratch.
    tool_names = [t.name if hasattr(t, 'name') else t.__name__ for t in tools]
    prior_report = (state.get("prior_reports") or {}).get(report_field) or None
    prior_analysis_date = state.get("prior_analysis_date") or None
    prompt = prompt_builder(
        tool_names=tool_names,
        current_date=current_date,
        ticker=ticker,
        prior_report=prior_report,
        prior_analysis_date=prior_analysis_date,
    )
    
    # Initialize local message context
    local_messages = []
    tool_map = {(t.name if hasattr(t, 'name') else t.__name__): t for t in tools}
    total_usage = {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0, "cost_usd": 0.0, "per_call": []}
    resources_used = []
    agent_steps = []
    # Empty string means the deterministic valuation tool produced usable output.
    # Set to a human-readable reason when the tool errored, reported
    # valuation_available=False, or (see valuation_tool_called below) was never
    # called at all.  Latest tool call wins, so a successful retry clears an
    # earlier failure.
    valuation_unavailable_reason: str = ""
    # Tracks whether calculate_multi_method_valuation actually ran this turn, so a
    # model that skips it entirely isn't indistinguishable from one whose tool call
    # succeeded.  Only meaningful when that tool is in tool_map (valuation analyst).
    valuation_tool_called: bool = False
    # Parsed output of the latest calculate_multi_method_valuation call, so the
    # structured output can be checked against it (_enforce_tool_na_scenarios).
    valuation_snapshot: Any = None
    
    # ReAct loop - all happens internally
    for iteration in range(max_iterations):
        logger.info(f"{agent_name} iteration {iteration + 1}/{max_iterations}")
        
        # Think: Ask LLM what to do next
        chain_with_tools = prompt | llm.bind_tools(tools)
        # The prompt is a ChatPromptTemplate, which takes a dict; the history goes in
        # its "messages" placeholder. A bare list raises INVALID_PROMPT_INPUT
        # (NVDA 4152, META 4151/4146).
        result = chain_with_tools.invoke({"messages": local_messages})

        # Track usage
        usage = _capture_usage(result, llm)
        if usage:
            total_usage["per_call"].extend(usage.get("per_call", []))
            for key in ["input_tokens", "output_tokens", "total_tokens", "cost_usd"]:
                total_usage[key] += usage.get(key, 0)

        local_messages.append(result)
        
        # Check if LLM wants to use tools
        tool_calls = getattr(result, "tool_calls", [])
        agent_steps.append(
            make_agent_step(
                agent=agent_name,
                phase="analysis",
                kind="llm_decision",
                report_key=report_field,
                iteration=iteration + 1,
                status="tool_calls_requested" if tool_calls else "final_answer_ready",
                summary=(
                    f"{agent_name} requested {len(tool_calls)} tool call(s)"
                    if tool_calls
                    else f"{agent_name} completed tool gathering"
                ),
                message_preview=getattr(result, "content", ""),
                tool_calls=tool_calls,
                usage=usage,
            )
        )

        if not tool_calls:
            # No more tools needed - generate final report
            logger.info(f"{agent_name} completed tool calling, generating final report")
            break
        
        # Act: Execute the tools
        logger.info(f"{agent_name} executing {len(tool_calls)} tool(s)")
        tool_results = []
        
        for tool_call in tool_calls:
            tool_name = tool_call["name"]
            tool_args = tool_call["args"]
            tool_id = tool_call["id"]
            
            if tool_name in tool_map:
                try:
                    tool_func = tool_map[tool_name]
                    # Call tool - handle both callable and LangChain tool objects
                    if hasattr(tool_func, 'invoke'):
                        tool_result = tool_func.invoke(tool_args)
                    else:
                        tool_result = tool_func(**tool_args)
                    
                    tool_results.append(
                        ToolMessage(
                            content=str(tool_result),
                            tool_call_id=tool_id,
                            name=tool_name,
                        )
                    )
                    if tool_name == "calculate_multi_method_valuation":
                        valuation_tool_called = True
                        # The tool returns a JSON string, so parse before inspecting.
                        valuation_snapshot = _parse_tool_output_snapshot(tool_result)
                        valuation_unavailable_reason = _valuation_unavailable_reason(
                            valuation_snapshot
                        )
                    resources_used.extend(
                        build_tool_resource_snapshots(tool_name, tool_args, tool_result)
                    )
                    # Create a single combined step with both input and output
                    agent_steps.append(
                        make_agent_step(
                            agent=agent_name,
                            phase="analysis",
                            kind="tool_result",
                            report_key=report_field,
                            iteration=iteration + 1,
                            status="completed",
                            summary=f"{tool_name} returned successfully",
                            tool_name=tool_name,
                            tool_args=tool_args,
                            observation_preview=_format_tool_output_preview(
                                _parse_tool_output_snapshot(tool_result)
                            ),
                        )
                    )
                except Exception as e:
                    logger.error(f"{agent_name} tool {tool_name} failed: {e}")
                    if tool_name == "calculate_multi_method_valuation":
                        valuation_tool_called = True
                        valuation_unavailable_reason = (
                            f"calculate_multi_method_valuation tool failed: {e}"
                        )
                        valuation_snapshot = None
                    tool_results.append(
                        ToolMessage(
                            content=f"Error: {str(e)}",
                            tool_call_id=tool_id,
                            name=tool_name,
                        )
                    )
                    agent_steps.append(
                        make_agent_step(
                            agent=agent_name,
                            phase="analysis",
                            kind="tool_result",
                            report_key=report_field,
                            iteration=iteration + 1,
                            status="error",
                            summary=f"{tool_name} failed",
                            tool_name=tool_name,
                            tool_args=tool_args,
                            observation_preview=str(e),
                        )
                    )
        
        # Observe: Add tool results to context
        local_messages.extend(tool_results)

    # The valuation analyst is the only one with calculate_multi_method_valuation in
    # tool_map.  If it left the loop above without ever calling it (either it stopped
    # asking for tools, or it exhausted max_iterations), give it one direct nudge and
    # one extra think/act/observe cycle before accepting the loss.
    if "calculate_multi_method_valuation" in tool_map and not valuation_tool_called:
        logger.warning(f"{agent_name} never called calculate_multi_method_valuation, nudging")
        local_messages.append(HumanMessage(content=(
            "You have not called calculate_multi_method_valuation. It is the only "
            "source of real valuation numbers. Call it now with the ticker before "
            "writing any report."
        )))

        chain_with_tools = prompt | llm.bind_tools(tools)
        result = chain_with_tools.invoke({"messages": local_messages})

        usage = _capture_usage(result, llm)
        if usage:
            total_usage["per_call"].extend(usage.get("per_call", []))
            for key in ["input_tokens", "output_tokens", "total_tokens", "cost_usd"]:
                total_usage[key] += usage.get(key, 0)
        local_messages.append(result)

        tool_calls = getattr(result, "tool_calls", [])
        agent_steps.append(
            make_agent_step(
                agent=agent_name,
                phase="analysis",
                kind="llm_decision",
                report_key=report_field,
                iteration=max_iterations + 1,
                status="tool_calls_requested" if tool_calls else "final_answer_ready",
                summary=(
                    f"{agent_name} requested {len(tool_calls)} tool call(s) after nudge"
                    if tool_calls
                    else f"{agent_name} ignored the calculator nudge"
                ),
                message_preview=getattr(result, "content", ""),
                tool_calls=tool_calls,
                usage=usage,
            )
        )

        if tool_calls:
            tool_results = []
            for tool_call in tool_calls:
                tool_name = tool_call["name"]
                tool_args = tool_call["args"]
                tool_id = tool_call["id"]

                if tool_name in tool_map:
                    try:
                        tool_func = tool_map[tool_name]
                        if hasattr(tool_func, 'invoke'):
                            tool_result = tool_func.invoke(tool_args)
                        else:
                            tool_result = tool_func(**tool_args)

                        tool_results.append(
                            ToolMessage(
                                content=str(tool_result),
                                tool_call_id=tool_id,
                                name=tool_name,
                            )
                        )
                        if tool_name == "calculate_multi_method_valuation":
                            valuation_tool_called = True
                            valuation_snapshot = _parse_tool_output_snapshot(tool_result)
                            valuation_unavailable_reason = _valuation_unavailable_reason(
                                valuation_snapshot
                            )
                        resources_used.extend(
                            build_tool_resource_snapshots(tool_name, tool_args, tool_result)
                        )
                        agent_steps.append(
                            make_agent_step(
                                agent=agent_name,
                                phase="analysis",
                                kind="tool_result",
                                report_key=report_field,
                                iteration=max_iterations + 1,
                                status="completed",
                                summary=f"{tool_name} returned successfully",
                                tool_name=tool_name,
                                tool_args=tool_args,
                                observation_preview=_format_tool_output_preview(
                                    _parse_tool_output_snapshot(tool_result)
                                ),
                            )
                        )
                    except Exception as e:
                        logger.error(f"{agent_name} tool {tool_name} failed: {e}")
                        if tool_name == "calculate_multi_method_valuation":
                            valuation_tool_called = True
                            valuation_unavailable_reason = (
                                f"calculate_multi_method_valuation tool failed: {e}"
                            )
                            valuation_snapshot = None
                        tool_results.append(
                            ToolMessage(
                                content=f"Error: {str(e)}",
                                tool_call_id=tool_id,
                                name=tool_name,
                            )
                        )
                        agent_steps.append(
                            make_agent_step(
                                agent=agent_name,
                                phase="analysis",
                                kind="tool_result",
                                report_key=report_field,
                                iteration=max_iterations + 1,
                                status="error",
                                summary=f"{tool_name} failed",
                                tool_name=tool_name,
                                tool_args=tool_args,
                                observation_preview=str(e),
                            )
                        )
            local_messages.extend(tool_results)

        if not valuation_tool_called:
            valuation_unavailable_reason = (
                "calculate_multi_method_valuation was never called, so no valuation was computed"
            )

    # Generate final structured report
    structured_chain = prompt | structured_output(llm, structured_output_class)
    report, score, final_usage, key_takeaways, structured_result = try_structured_response(
        structured_chain,
        {"messages": local_messages},
        report_field=report_field,
        score_field=score_field,
        logger=logger,
        agent_name=agent_name,
        llm=llm,
    )
    
    # Derive state keys from report_field
    # e.g., "technical_report" -> "technical_key_takeaways"
    takeaways_state_key = report_field.replace("_report", "_key_takeaways")
    # Use the explicit score_field instead of deriving it
    score_state_key = score_field
    
    # Track final usage
    if final_usage:
        total_usage["per_call"].extend(final_usage.get("per_call", []))
        for key in ["input_tokens", "output_tokens", "total_tokens", "cost_usd"]:
            total_usage[key] += final_usage.get(key, 0)
    
    if report is not None:
        extra_state = {}
        if structured_result is not None:
            try:
                extra_state = structured_result.model_dump()
            except Exception:
                extra_state = {}
            for key in ("report", report_field, score_field, "key_takeaways"):
                extra_state.pop(key, None)
            extra_state = _enforce_tool_na_scenarios(extra_state, valuation_snapshot)
        # Without trustworthy deterministic output the LLM invents plausible-looking
        # numbers (or, worse, copies unfilled template placeholders like "$XX"
        # verbatim). Blank every fabricated field to the same shape the deterministic
        # tool itself returns for "unavailable" (_valuation_unavailable() in
        # valuation_tools.py) so the analyst and tool layers agree, and replace the
        # report body entirely rather than just flagging it — there is no reliable
        # number in it to salvage.
        if valuation_unavailable_reason:
            note = f"⚠️ VALUATION_UNAVAILABLE: {valuation_unavailable_reason}"
            # score_field (valuation_score) was already popped out of extra_state above,
            # so blanking it there is a no-op — the returned score comes from the local
            # `score` variable below instead.
            score = None
            for fv_field in ("fair_value_base", "fair_value_bull", "fair_value_bear", "current_discount_pct"):
                if fv_field in extra_state:
                    extra_state[fv_field] = None
            for method_field in ("dcf", "pe_comps", "ev_ebitda"):
                if method_field in extra_state:
                    extra_state[method_field] = {"bear": None, "base": None, "bull": None}
            for empty_dict_field in (
                "valuation_score_breakdown",
                "valuation_bridge",
                "valuation_sensitivity",
                "probability_distribution",
                "scenario_interpretation",
            ):
                if empty_dict_field in extra_state:
                    extra_state[empty_dict_field] = {}
            if "valuation_conviction" in extra_state:
                extra_state["valuation_conviction"] = "UNAVAILABLE"
            extra_state["valuation_key_assumptions"] = [note]
            report = (
                f"Valuation for {ticker} is unavailable: {valuation_unavailable_reason}. "
                "No fair-value estimate could be computed from real data, so none is shown."
            )
        agent_steps.append(
            make_agent_step(
                agent=agent_name,
                phase="analysis",
                kind="report_synthesis",
                report_key=report_field,
                status="completed",
                summary=f"{agent_name} produced the final structured report",
                output_preview=report,
                usage=final_usage,
                extra={"score": score, "key_takeaways": key_takeaways},
            )
        )
        logger.info(f"{agent_name} completed successfully with score {score}")
        return {
            report_field: report,
            score_state_key: score,
            takeaways_state_key: key_takeaways,
            **extra_state,
            "report_usage": {report_field: total_usage},
            "report_resources": resources_used,
            "report_resources_by_report": {report_field: resources_used},
            "report_steps_by_report": {report_field: agent_steps},
        }
    
    # Fallback: generate narrative response
    logger.warning(f"{agent_name} falling back to narrative response")
    fallback_report = ""
    fallback_usage = None
    # gpt-6.1-sol on the LiteLLM chatgpt/ route answered a 9k-45k token history
    # that ends on tool results / its own prior turn with ~17 tokens of empty
    # content (NVDA run 2618), and re-sending the identical history got the
    # identical empty reply. An explicit closing instruction gets a real report,
    # so retry once with it rather than persisting an empty report.
    for attempt_messages in (
        local_messages,
        local_messages + [HumanMessage(content=_FINAL_REPORT_INSTRUCTION)],
    ):
        fallback_result = (prompt | llm).invoke({"messages": attempt_messages})
        fallback_report = _message_text(fallback_result)
        attempt_usage = _capture_usage(fallback_result, llm)
        if attempt_usage:
            fallback_usage = attempt_usage
            total_usage["per_call"].extend(attempt_usage.get("per_call", []))
            for key in ["input_tokens", "output_tokens", "total_tokens", "cost_usd"]:
                total_usage[key] += attempt_usage.get(key, 0)
        if fallback_report.strip():
            break
        logger.warning(f"{agent_name} narrative response was empty")
    
    # Use explicit score_field instead of string manipulation
    score_state_key = score_field
    
    return {
        report_field: fallback_report,
        score_state_key: None,
        takeaways_state_key: [],
        "report_usage": {report_field: total_usage},
        "report_resources": resources_used,
        "report_resources_by_report": {report_field: resources_used},
        "report_steps_by_report": {
            report_field: agent_steps + [
                make_agent_step(
                    agent=agent_name,
                    phase="analysis",
                    kind="report_synthesis",
                    report_key=report_field,
                    status="fallback",
                    summary=f"{agent_name} fell back to an unstructured narrative report",
                    output_preview=fallback_report,
                    usage=fallback_usage,
                )
            ]
        },
    }


def create_self_contained_analyst(
    llm: Any,
    tools: List[Callable],
    prompt_builder: Callable,
    structured_output_class: type[BaseModel],
    score_field: str,
    report_field: str,
    agent_name: str,
    max_iterations: int = 5,
) -> Callable:
    """
    Factory function to create a self-contained analyst node.
    
    Returns a function that can be used directly as a LangGraph node.
    """
    def analyst_node(state: Dict[str, Any]) -> Dict[str, Any]:
        return run_self_contained_analyst(
            state=state,
            llm=llm,
            tools=tools,
            prompt_builder=prompt_builder,
            structured_output_class=structured_output_class,
            score_field=score_field,
            report_field=report_field,
            agent_name=agent_name,
            max_iterations=max_iterations,
        )
    
    return analyst_node

# Made with Bob
