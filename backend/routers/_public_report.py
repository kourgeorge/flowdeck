"""What of a stored report may be shown to someone who is not an admin.

Shared by the share-link route (no login) and the public ticker routes
(logged out or normal users). Both use allowlists, not blocklists: a new step
or resource field stays private until someone decides it is public.
"""

import ipaddress
import os
from typing import Any, Dict, List
from urllib.parse import urlsplit

from ai_engine.tradingagents.agents.utils.trace_utils import sort_agent_steps

# Agent step fields anyone may see. Left out on purpose:
#   - message_preview is the full prompt. Daily-brief prompts embed
#     user_context_snapshot (owner's email, name, date of birth, goals, token
#     balance, admin flag, saved AI memory).
#   - extra holds raw provider errors (str(e)) that can include internal
#     LiteLLM URLs.
#   - observation_preview / tool_args / tool_calls echo tool inputs and
#     outputs. self_contained_analyst stores str(e) of a failed tool call
#     there (requests' "HTTPConnectionPool(host='info-service.internal'...")
#     and "completed" steps can still hold a tool's "Error: ..." text.
#   - usage is cost data; only admins see cost.
# output_preview is handled in public_step: it is kept only for steps that
# did not fail.
PUBLIC_STEP_FIELDS = (
    "agent", "phase", "kind", "report_key", "iteration", "round_number",
    "status", "summary", "tool_name", "captured_at",
)
# Agents do not agree on the word: briefing/discovery runners write "failed",
# self_contained_analyst writes "error", and case is not consistent either.
_FAILED_STEP_STATUSES = {"failed", "error"}
FAILED_STEP_PREVIEW = "This step failed."


def is_failed_status(status: Any) -> bool:
    return isinstance(status, str) and status.strip().lower() in _FAILED_STEP_STATUSES


def public_step(step: Dict[str, Any], failed_preview: Any = None) -> Dict[str, Any]:
    """One step cut down to the public fields.

    A failed step's output is the fallback text built from the exception
    (e.g. "(Market summary unavailable: <raw error>)"), so it leaks what
    extra.error does. It is dropped, or replaced by failed_preview if given.
    """
    clean = {k: step[k] for k in PUBLIC_STEP_FIELDS if k in step}
    if "output_preview" in step:
        if not is_failed_status(step.get("status")):
            clean["output_preview"] = step["output_preview"]
        elif failed_preview is not None:
            clean["output_preview"] = failed_preview
    return clean


def public_agent_steps(steps: Any) -> List[Dict[str, Any]]:
    """Share-link form: sorted timeline, failed output dropped."""
    return [public_step(step) for step in sort_agent_steps(steps or [])]


# Resource fields anyone may see. Each resource also carries the raw tool
# output (build_tool_resource_snapshots in self_contained_analyst.py); when a
# tool failed that output is the error text, e.g. requests' "500 Server Error
# for url: <INFO_SERVICE_URL>". We drop outputs rather than try to spot errors.
PUBLIC_RESOURCE_FIELDS = ("type", "title", "ticker", "description", "url", "tool_name", "captured_at")
PUBLIC_RESOURCE_TOOL_INPUT = ("ticker", "curr_date", "start_date", "end_date")


def internal_hosts() -> set:
    hosts = set()
    for name in ("INFO_SERVICE_URL", "LITELLM_BASE_URL", "OPENAI_BASE_URL", "AZURE_OPENAI_ENDPOINT"):
        host = urlsplit(os.getenv(name) or "").hostname
        if host:
            hosts.add(host.lower())
    return hosts


def is_public_url(url: Any) -> bool:
    """Only plain public http(s) links may go on a public page.

    resource_extraction._resources_from_global_news takes the first URL it
    finds in the tool's text, so a failed call turns the error's
    "for url: http://info-internal:9000/..." into the resource link. A
    javascript: link would also run on the page. We cannot tell every
    internal host apart, so refuse anything that does not look like a normal
    public site: no IPs, no ports, a dotted name, not one of our service hosts.
    """
    if not isinstance(url, str) or len(url) > 2000:
        return False
    try:
        parts = urlsplit(url.strip())
        port = parts.port
    except ValueError:
        return False
    host = (parts.hostname or "").lower()
    if parts.scheme not in ("http", "https") or not host or port is not None or parts.username or parts.password:
        return False
    if "." not in host or host.endswith((".local", ".internal", ".localhost", ".svc", ".lan")):
        return False
    try:
        ipaddress.ip_address(host)
        return False
    except ValueError:
        pass
    return host not in internal_hosts()


def public_resource_base(res: Dict[str, Any]) -> Dict[str, Any]:
    clean = {k: res[k] for k in PUBLIC_RESOURCE_FIELDS if k in res}
    if "url" in clean and not is_public_url(clean["url"]):
        del clean["url"]
    tool_input = res.get("tool_input")
    if isinstance(tool_input, dict):
        clean["tool_input"] = {k: tool_input[k] for k in PUBLIC_RESOURCE_TOOL_INPUT if k in tool_input}
    return clean


def public_resources(resources: Any) -> List[Dict[str, Any]]:
    return [public_resource_base(r) for r in (resources if isinstance(resources, list) else []) if isinstance(r, dict)]


# Report-level cost and token fields report_service adds to every report dict.
# Only admins see cost (ReportViewer canViewCost); the ticker routes never
# return these because ReportData has no such fields.
PRIVATE_REPORT_FIELDS = ("cost_usd", "input_tokens", "output_tokens", "total_tokens")


def public_report(report: Any) -> Any:
    """One report_service report dict as a non-admin may see it.

    Used by /api/data/reports/{ticker} and /reports/batch, which return the
    report dicts as stored and used to hand any signed-in user raw tool
    outputs, provider errors naming internal hosts, full prompts and cost.
    Resources and steps get the same cut as the public ticker routes
    (tickers._resources_for_viewer / _steps_for_viewer), so both show a
    non-admin the same thing. Everything else (content, recommendation,
    confidence, tps_plan, valuation fields) is kept: the app's own agents
    (platform_reports HTTP fallback, portfolio deep research) read those.
    """
    if not isinstance(report, dict):
        return report
    clean = {k: v for k, v in report.items() if k not in PRIVATE_REPORT_FIELDS}
    if "resources" in report:
        clean["resources"] = public_resources(report.get("resources"))
    if "agent_steps" in report:
        steps = report.get("agent_steps")
        clean["agent_steps"] = [
            public_step(step, FAILED_STEP_PREVIEW)
            for step in (steps if isinstance(steps, list) else [])
            if isinstance(step, dict)
        ]
    return clean


def public_reports(reports: Any) -> Any:
    """public_report applied to each value of a {report_type: report} map."""
    if not isinstance(reports, dict):
        return reports
    return {key: public_report(value) for key, value in reports.items()}


def viewer_is_admin(user: Any) -> bool:
    """Only a real admin flag counts; a truthy "yes" or 1 does not (as data_api)."""
    return getattr(user, "is_admin", False) is True


# Live activity fields anyone may see. detail is left out: for tool calls it is
# the tool's arguments, for tool results the raw tool output, which for a
# failed call is requests' "500 Server Error for url:
# http://info-service.internal:8000/quote". It is replaced by a fixed text.
PUBLIC_ACTIVITY_FIELDS = ("id", "kind", "agent", "tool_name", "status", "captured_at", "summary")


def public_activity(activity: Dict[str, Any]) -> Dict[str, Any]:
    clean = {k: activity[k] for k in PUBLIC_ACTIVITY_FIELDS if k in activity}
    kind = activity.get("kind")
    if kind == "reasoning":
        # The summary of a reasoning activity is the model's own text, which
        # can quote tool errors or the user context the prompt carried.
        clean["summary"] = f"{activity.get('agent') or 'Agent'} is reasoning"
    if "detail" in activity:
        # The frontend tells activities from trace steps by the "detail" key,
        # so keep the key with a fixed text instead of dropping it.
        failed = is_failed_status(activity.get("status"))
        if kind in ("tool_call", "tool_result") and failed:
            clean["detail"] = "Tool failed."
        elif kind == "tool_result":
            clean["detail"] = "Tool returned data."
        elif kind == "tool_call":
            clean["detail"] = "Tool called."
        else:
            clean["detail"] = FAILED_STEP_PREVIEW if failed else ""
    return clean


def _dict_items(value: Any) -> List[Dict[str, Any]]:
    return [v for v in (value if isinstance(value, list) else []) if isinstance(v, dict)]


def public_live_fields(data: Dict[str, Any]) -> Dict[str, Any]:
    """A live status or progress payload as a non-admin may see it.

    The live run status (AnalysisService.get_analysis_status, the WebSocket
    status/progress frames) carries the same private step data saved reports
    do, before the report is saved: live_trace is built from the agent steps
    (message_preview, observation_preview, tool_args, tool_calls, extra,
    usage), live_activities hold raw tool arguments and output, and the
    progress frame's chunk is str() of the raw graph state. Every other key
    (status, agent_statuses, current_agent(s), ticker, date, error, which is
    already user_facing_error) is kept so the progress view still works.
    """
    if not isinstance(data, dict):
        return data
    clean = {k: v for k, v in data.items() if k not in ("chunk", "activity_fingerprints", "trace_fingerprints")}
    if "live_trace" in data:
        clean["live_trace"] = [public_step(s, FAILED_STEP_PREVIEW) for s in _dict_items(data.get("live_trace"))]
    if "live_activities" in data:
        clean["live_activities"] = [public_activity(a) for a in _dict_items(data.get("live_activities"))]
    if "reports" in data:
        clean["reports"] = public_reports(data.get("reports"))
    return clean
