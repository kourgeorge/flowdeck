"""
Extract token usage and cost from LLM responses (LangChain AIMessage).

Used by the agent graph to record tokens in/out and cost per LLM call,
and to return totals in run() / stream().
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

# Pricing USD per 1M tokens (input, output). Fill in for models you use.
# Sources: OpenAI pricing page, Azure same as OpenAI for same models.
_DEFAULT_PRICING: Dict[str, tuple[float, float]] = {
    # gpt-6.x: per price trackers / LiteLLM, 2026-12-13; check against OpenAI's pricing page.
    # The live deployment runs chatgpt/gpt-6.1-sol; before these entries it was priced
    # as gpt-4o-mini and every recorded cost was ~16x too low.
    "gpt-6.1-sol": (2.00, 10.00),
    "gpt-6.2-sol": (2.00, 10.00),
    "gpt-6.1-terra": (1.00, 5.00),
    "gpt-6-astra": (10.00, 50.00),
    "gpt-6-luna": (0.10, 0.50),
    # gpt-5.6-sol is on promotional pricing through at least 2026-11-21; standard is (5.00, 30.00).
    # Listed first among gpt-5.6 so the plain "gpt-5.6" alias (which routes to Sol) prices as Sol.
    "gpt-5.6-sol": (4.00, 20.00),
    "gpt-5.6-terra": (2.00, 12.00),
    "gpt-5.6-luna": (0.20, 1.20),
    "gpt-4o": (2.50, 10.00),
    "gpt-4o-mini": (0.15, 0.60),
    "gpt-4o-2024-08-06": (2.50, 10.00),
    "gpt-4o-mini-2024-07-18": (0.15, 0.60),
    "gpt-4-turbo": (10.00, 30.00),
    "gpt-3.5-turbo": (0.50, 1.50),
    "o1": (15.00, 60.00),
    "o1-mini": (1.10, 4.40),
    "o3-mini": (1.10, 4.40),
    "o3-mini-2025-01-31": (1.10, 4.40),
    "o4-mini": (1.10, 4.40),
}


# Bare aliases whose routing we know. "gpt-5.6" goes to Sol. "gpt-6" is left out on
# purpose: llm_provider passes the name straight to the LiteLLM proxy, which decides
# the routing, so from here it could be astra (10/50) or luna (0.10/0.50); a 100x
# guess is worse than no number.
_ALIASES: Dict[str, str] = {
    "gpt-5.6": "gpt-5.6-sol",
}

_warned_unknown_models: set = set()


def _warn_unknown_model(model: Optional[str]) -> None:
    key = model or "<none>"
    if key in _warned_unknown_models:
        return
    _warned_unknown_models.add(key)
    logger.warning(
        "LLM pricing: no price for model %r; its cost is recorded as unknown (None). "
        "Add it to _DEFAULT_PRICING in ai_engine/llm_usage.py.",
        model,
    )


def _normalize_model_for_pricing(model: Optional[str]) -> Optional[str]:
    """Map deployment/model name to a pricing key, or None when the price is unknown.

    Unknown models used to fall back to gpt-4o-mini, which made gpt-6.1-sol runs look
    ~16x cheaper than they were; an unknown cost is now reported as unknown.
    """
    if not model:
        return None
    m = model.strip().lower()
    # Provider prefixes such as "chatgpt/" or "azure/" do not change the price.
    bare = m.rsplit("/", 1)[-1]
    if bare in _DEFAULT_PRICING:
        return bare
    if bare in _ALIASES:
        return _ALIASES[bare]
    # Longest contained key wins, so "gpt-4o-mini-..." is not priced as "gpt-4o"
    contained = [key for key in _DEFAULT_PRICING if key in bare]
    if contained:
        return max(contained, key=len)
    return None


@dataclass
class LLMUsageRecord:
    """One LLM call: token counts and cost."""
    input_tokens: int
    output_tokens: int
    cost_usd: Optional[float]  # None = model has no price (unknown, not zero)
    model: Optional[str] = None

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens


def parse_usage_from_message(message: Any) -> Optional[Dict[str, int]]:
    """
    Extract input_tokens and output_tokens from an AIMessage (or chunk).

    Handles OpenAI-style (token_usage.prompt_tokens/completion_tokens) and
    Anthropic-style (usage.input_tokens/output_tokens) in response_metadata
    or usage_metadata.
    """
    meta = getattr(message, "response_metadata", None) or {}
    if not isinstance(meta, dict):
        return None
    # OpenAI
    token_usage = meta.get("token_usage")
    if isinstance(token_usage, dict):
        pi = token_usage.get("prompt_tokens")
        po = token_usage.get("completion_tokens")
        if pi is not None and po is not None:
            return {"input_tokens": int(pi), "output_tokens": int(po)}
    # Anthropic / Azure (usage with input_tokens/output_tokens or prompt_tokens/completion_tokens)
    usage = meta.get("usage")
    if isinstance(usage, dict):
        pi = usage.get("input_tokens") or usage.get("prompt_tokens")
        po = usage.get("output_tokens") or usage.get("completion_tokens")
        if pi is not None and po is not None:
            return {"input_tokens": int(pi), "output_tokens": int(po)}
    # Some providers use usage_metadata
    usage_meta = getattr(message, "usage_metadata", None) or meta.get("usage_metadata")
    if isinstance(usage_meta, dict):
        pi = usage_meta.get("input_tokens") or usage_meta.get("prompt_token_count")
        po = usage_meta.get("output_tokens") or usage_meta.get("candidates_token_count")
        if pi is not None and po is not None:
            return {"input_tokens": int(pi), "output_tokens": int(po)}
    return None


def get_model_name_from_llm(llm: Any) -> Optional[str]:
    """Get model name from a LangChain chat model for pricing."""
    if llm is None:
        return None
    return getattr(llm, "model_name", None) or getattr(llm, "model", None)


def compute_cost_usd(
    model_name: Optional[str],
    input_tokens: int,
    output_tokens: int,
    pricing_overrides: Optional[Dict[str, tuple[float, float]]] = None,
) -> Optional[float]:
    """Compute cost in USD from model name and token counts; None if the model has no price."""
    table = pricing_overrides or _DEFAULT_PRICING
    m = (model_name or "").strip().lower()
    key = m if m in table else _normalize_model_for_pricing(model_name)
    if key is None or key not in table:
        _warn_unknown_model(model_name)
        return None
    in_per_m, out_per_m = table[key]
    return (input_tokens / 1_000_000 * in_per_m) + (output_tokens / 1_000_000 * out_per_m)


def record_usage_from_message(
    message: Any,
    llm: Any,
    out_list: Optional[List[LLMUsageRecord]] = None,
    pricing_overrides: Optional[Dict[str, tuple[float, float]]] = None,
) -> Optional[LLMUsageRecord]:
    """
    Parse usage from an AIMessage, compute cost, optionally append to out_list.

    Returns one LLMUsageRecord if usage was parsed, else None.
    """
    usage = parse_usage_from_message(message)
    if not usage:
        return None
    inp = usage.get("input_tokens", 0)
    out = usage.get("output_tokens", 0)
    model = get_model_name_from_llm(llm)
    cost = compute_cost_usd(model, inp, out, pricing_overrides)
    record = LLMUsageRecord(
        input_tokens=inp,
        output_tokens=out,
        cost_usd=cost,
        model=model,
    )
    if out_list is not None:
        out_list.append(record)
    return record


def usage_record_to_metadata(record: Optional[LLMUsageRecord]) -> Optional[Dict[str, Any]]:
    """Convert an LLMUsageRecord to a dict suitable for report metadata."""
    if record is None:
        return None
    return {
        "input_tokens": record.input_tokens,
        "output_tokens": record.output_tokens,
        "total_tokens": record.total_tokens,
        "cost_usd": _round_cost(record.cost_usd),
    }


# Convention for unknown costs in usage dicts (reports, chat turns, per-analyst totals):
# if any call's cost is unknown, "cost_usd" is None rather than a partial sum that would
# look like the real total. "known_cost_usd" keeps the sum of the calls that were priced
# and "unknown_cost_calls" counts the rest, so nothing measured is thrown away.
# When every call is priced, neither extra key is present and "cost_usd" is a float.


def _round_cost(cost: Optional[float]) -> Optional[float]:
    return None if cost is None else round(cost, 6)


def cost_parts(usage: Dict[str, Any]) -> tuple[float, int]:
    """(known cost, number of unknown-cost calls) of a usage dict, per the convention above."""
    cost = usage.get("cost_usd", 0.0)
    if cost is None:
        return float(usage.get("known_cost_usd") or 0.0), int(usage.get("unknown_cost_calls") or 1)
    return float(cost), int(usage.get("unknown_cost_calls") or 0)


def set_cost(usage: Dict[str, Any], known: float, unknown_calls: int) -> None:
    """Write a total cost into a usage dict, per the convention above."""
    if unknown_calls:
        usage["cost_usd"] = None
        usage["known_cost_usd"] = round(known, 6)
        usage["unknown_cost_calls"] = unknown_calls
    else:
        usage["cost_usd"] = round(known, 6)
        usage.pop("known_cost_usd", None)
        usage.pop("unknown_cost_calls", None)


def add_cost(total: Dict[str, Any], usage: Dict[str, Any]) -> None:
    """Add one usage dict's cost into a running total, keeping unknown costs unknown."""
    known_t, unknown_t = cost_parts(total)
    known_u, unknown_u = cost_parts(usage)
    set_cost(total, known_t + known_u, unknown_t + unknown_u)


def sum_usage(records: List[LLMUsageRecord]) -> Dict[str, Any]:
    """Aggregate a list of usage records into totals."""
    total_in = sum(r.input_tokens for r in records)
    total_out = sum(r.output_tokens for r in records)
    result: Dict[str, Any] = {
        "input_tokens": total_in,
        "output_tokens": total_out,
        "total_tokens": total_in + total_out,
        "cost_usd": 0.0,
        "calls": len(records),
        "per_call": [
            {
                "input_tokens": r.input_tokens,
                "output_tokens": r.output_tokens,
                "cost_usd": _round_cost(r.cost_usd),
                "model": r.model,
            }
            for r in records
        ],
    }
    set_cost(
        result,
        sum(r.cost_usd for r in records if r.cost_usd is not None),
        sum(1 for r in records if r.cost_usd is None),
    )
    return result
