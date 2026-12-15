"""Describe the requested settings behind an unsent cell or provider refusal."""

import re

from ..configuration.search_locations import qualification
from ..configuration.schema import StudyError
from ..model_metadata.reasoning_modes import model_modes
from ..providers.capabilities import DIRECT_MAPPING, MATRIX_VERSION, endpoint_conflicts, search_tool_issue
from .request_policy import SEARCH_EFFORT_WARNING


UNAVAILABLE = {"unsupported", "unverified", "skipped"}
REJECTION_FIELDS = {
    "reasoning": "reasoning", "thinking": "reasoning", "reasoning_effort": "reasoning",
    "web_search": "search", "search": "search", "user_location": "location",
    "location": "location", "language": "language",
}


def requested_condition(request, language):
    """Keep provider defaults distinct from an explicit off assignment."""
    return dict(reasoning=request.get("reasoning", {}).get("requested", "provider_default"),
                search="on" if request["web_search"] else "off",
                location=(request.get("search_location") or {}).get("profile"),
                language=language)


def _mode_axes(request):
    axes = ["reasoning"]
    # Some models only allow the disabled mode on a turn without tools.
    if request["web_search"] and request.get("reasoning", {}).get("requested") == "off":
        model = request["provider"], request["model"]
        rules = request.get("model_rules")
        if model_modes(*model, web_search=True, override=rules).off != model_modes(*model, override=rules).off:
            axes.append("search")
    return axes


def _gateway_axes(request, reason):
    """The gateway can record endpoint selection errors in reasoning eligibility."""
    axes = []
    options = request.get("search_options", {})
    if "web search" in reason.lower() or "search engine" in reason or "search controls" in reason:
        axes.append("search")
        if "native" in reason.lower() and "engine" in options:
            axes.append("engine")
        if "search controls" in reason:
            axes.extend(k for k in ("mode", "max_uses", "max_results") if k in options)
    if "strict ZDR" in reason:
        axes.append("zdr")
    if ("route " in reason and "absent" in reason) or reason == "preferred endpoint is unavailable":
        axes.append("route")
    if "output tokens" in reason or "output or context limit" in reason or "output exceeds" in reason:
        axes.append("max_output_tokens")
    return axes


def _policy_axes(request, reason, generation):
    if reason == SEARCH_EFFORT_WARNING:
        return ["search", "reasoning_effort"]
    model = request["model"]
    reason = reason.removeprefix(f"{model}: ").removeprefix(f"{model} ")
    reason = reason.removeprefix(f"OpenRouter model {model} ").removeprefix(f"No eligible endpoint for {model}: ")
    axes = _gateway_axes(request, reason) if request["provider"] == "openrouter" else []
    controls = [key for key in sorted(generation) if key in reason]
    if "sampling" in reason:
        controls.extend(key for key in ("temperature", "top_p") if key in generation)
    if "reasoning effort" in reason and "reasoning_effort" in generation:
        controls.append("reasoning_effort")
    if "thinking_budget < max_output_tokens" in reason:
        controls = ["thinking_budget", "max_output_tokens"]
    if reason.startswith(("disabled mode is ", "default-effort enablement is ", "reasoning off may", "reasoning on may")):
        axes.extend(_mode_axes(request))
    elif (request.get("reasoning", {}).get("requested") in ("on", "off")
          and ("reasoning" in reason or "thinking" in reason)):
        axes.append("reasoning")
    return axes + controls


def _rejection_axes(reason, code, parameter, values):
    """Only attribute a receipt to a setting the provider explicitly rejects."""
    axes = []
    if isinstance(parameter, str):
        for name in parameter.split("."):
            if name in REJECTION_FIELDS:
                axes.append(REJECTION_FIELDS[name])
            if name in values:
                axes.append(name)
    message = reason.lower().replace("web search", "web_search")
    for name, axis in REJECTION_FIELDS.items():
        if code in (f"unsupported_{name}", f"{name}_unsupported", f"invalid_{name}") or re.search(
                rf"\b(?:unsupported {name}|{name} (?:is )?(?:unsupported|not supported))\b", message):
            axes.append(axis)
    return axes


def describe_condition(request, language, status, reason, *, code=None, parameter=None):
    """Build report-only metadata from the saved request, without changing admission or exports."""
    condition = requested_condition(request, language)
    generation = request.get("generation_policy", {}).get("effective", request.get("generation", {}))
    values = {**generation, **request.get("search_options", {}), "zdr": request.get("gateway_zdr"),
              **{key: request.get(key) for key in ("route", "region", "endpoint", "api_version")}}
    axes = []
    if status == "skipped":
        names = {"search_location": "location", "web_search": "search"}
        return condition, [names.get(k, k) for k in request["study_skip"]]
    if status in UNAVAILABLE:
        if reason == DIRECT_MAPPING:
            axes.extend(endpoint_conflicts(request))
        # An endpoint conflict can take precedence over an independent location restriction.
        location_issue = qualification(request)
        if location_issue:
            axes.append("location")
            if "native search" in location_issue[1]:
                axes.append("search")
                if "engine" in values:
                    axes.append("engine")
        if not location_issue or reason != location_issue[1]:
            axes.extend(_policy_axes(request, reason, generation))
        eligibility = request.get("reasoning", {}).get("eligibility")
        if eligibility and eligibility["reason"] != reason:
            axes.extend(_policy_axes(request, eligibility["reason"], generation))
        tool_issue = search_tool_issue(request)
        if tool_issue and (tool_issue == reason or request.get("capability_matrix") == MATRIX_VERSION):
            axes.extend(["search", "tool_version"])
    if not axes:
        axes = _rejection_axes(reason, code, parameter, values)
    for key in axes:
        if key in values and values[key] is not None:
            condition[key] = values[key]
    return condition, list(dict.fromkeys(key for key in axes if condition.get(key) is not None))


def condition_label(condition, axes):
    return ", ".join(f"{key} = {condition[key]}" for key in axes) or "condition not identified"


def capability_error(request, status, reason):
    """Name the condition even when a strict preflight stops before admission."""
    condition, axes = describe_condition(request, None, status, reason)
    return StudyError(f"{request['provider']}/{request['model']}   {condition_label(condition, axes)}   {reason}")
