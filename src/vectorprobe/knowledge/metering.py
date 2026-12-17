"""Project normalized tariff units and the evidence behind search counts."""

from ..accounting.pricing import money, usd
from ..accounting.usage import search_usage
from ..evidence.reasoning_evidence import reported_tokens
from ..evidence.route_evidence import gateway_usage, obj
from ..evidence.search_evidence import search_evidence


# Only these signal types represent a metered counter, even if another
# signal (a URL, tool reference or pipeline stage) demonstrates execution.
_COUNTERS = {
    "anthropic": "web_search_requests",
    "xai": "server_side_web_search",
    "mistral": "web_search_connector",
    "openrouter": "gateway_web_search_requests",
}
SEARCH_UNITS = {
    "anthropic": "web_search_request",
    "openai": "completed_search_action",
    "gemini": "distinct_visible_web_query",
    "xai": "SERVER_SIDE_TOOL_WEB_SEARCH",
    "mistral": "web_search_connector",
    "openrouter": "gateway_web_search_request",
}


def _count(value):
    return value if type(value) is int and 0 <= value < 2**63 else None


def _cache(provider, usage, accounting):
    # Some tariffs supply zero defaults when a counter is omitted. Keep those
    # assumptions out of the observed cache split.
    units = accounting.get("counts") or {}
    details = obj(usage.get("input_tokens_details"))
    if provider == "anthropic":
        cached = usage.get("cache_read_input_tokens")
        written = usage.get("cache_creation_input_tokens")
    elif provider == "gemini":
        cached, written = usage.get("cachedContentTokenCount"), None
    elif provider == "xai":
        cached, written = usage.get("cached_prompt_text_tokens"), None
    elif provider == "mistral":
        cached = obj(usage.get("prompt_tokens_details")).get("cached_tokens")
        billing = accounting.get("mistral_billing_evidence") or {}
        cached = obj(billing.get("cached_input_tokens")).get("value", cached)
        written = None
    else:
        cached, written = details.get("cached_tokens"), details.get("cache_write_tokens")
    split = units if _count(written) is not None else {}
    return dict(cached_input=_count(cached), cache_write=_count(written),
                write_short=split.get("write_short"), write_long=split.get("write_long"))


def _tokens(provider, usage, accounting, outcome):
    # counts is the tariff split. token_counts.input includes cached and written
    # tokens. A missing receipt must not inherit the tariff's zero defaults.
    units = accounting.get("counts") or {}
    totals = accounting.get("token_counts") or {}
    inputs, output = totals.get("input"), totals.get("output")
    reported = reported_tokens(provider, usage)
    reasoning = reported
    conflict = bool((outcome.get("reasoning") or {}).get("conflicting_evidence"))
    if provider == "xai" and reported is not None:
        # Completion can include reasoning, or be the visible part alone.
        total = _count(usage.get("total_tokens"))
        if total is None or inputs is None or output is None or total != inputs + output:
            reasoning = None
    if output is None or conflict or (reasoning is not None and reasoning > output):
        reasoning = None
    non_reasoning = output - reasoning if reasoning is not None else None
    gemini = usage if provider == "gemini" else {}
    return dict(
        input=inputs, billable_input=units.get("input"), **_cache(provider, usage, accounting),
        output=output, reasoning=reasoning, non_reasoning_output=non_reasoning,
        reported_total=totals.get("reported_total"), reported_reasoning=reported,
        prompt=_count(gemini.get("promptTokenCount")), tool_prompt=_count(gemini.get("toolUsePromptTokenCount")),
        candidates=_count(gemini.get("candidatesTokenCount")), thoughts=_count(gemini.get("thoughtsTokenCount")),
        completion=_count(usage.get("completion_tokens")) if provider == "xai" else None,
        connector=_count(usage.get("connector_tokens")) if provider == "mistral" else None,
    )


def _openai_actions(body, evidence, result):
    calls = [s for s in evidence["signals"] if s["type"] == "web_search_call"]
    actions = [s for s in calls if obj(s["raw"].get("action")).get("type") == "search"]
    identified = [s for s in actions if isinstance(s["raw"].get("id"), str) and s["raw"]["id"].strip()]
    result["paths"] = [s["path"] for s in identified]
    # Require a complete output even for an unexpected action in a search-off
    # receipt. A page visit or a citation alone cannot establish a search count.
    eligible = evidence
    if len(identified) != len(actions):
        eligible = {"signals": identified}
    count, issue = search_usage("openai", True, body, {}, eligible, tool_sent=True)
    if issue or len(identified) != len(actions) or (calls and not actions):
        if count:
            result.update(basis="partial", partial_count=count)
    elif count:
        result.update(basis="actions", count=count)
    elif evidence["observed"] == "not_used":
        result.update(basis="non_use", count=0)


def _gateway(body, signals, usage, result):
    error_usage = obj(obj(obj(body.get("error")).get("metadata")).get("usage"))
    other = obj(error_usage.get("server_tool_use_details"))
    if (isinstance(body.get("usage"), dict) and "web_search_requests" in other
            and other["web_search_requests"] != result["reported_count"]):
        result.update(basis="conflict", count=None)
        result["paths"].append("$.error.metadata.usage.server_tool_use_details.web_search_requests")
    engines = {s["raw"] for s in signals if s["type"] == "executed_search_engine"
               or (s["type"] == "returned_search_engine" and s["state"] == "used")}
    if len(engines) == 1 and engines <= {"native", "exa"}:
        result["engine"] = engines.pop()
        if result["engine"] == "exa":
            result["exa_invocations"] = result["count"]
        else:
            result["native_units"] = result["count"]
    elif len(engines) > 1:
        result.update(basis="conflict", count=None)
    # A total charge, the requested limit and the number of returned sources
    # do not itemize billable extra results.
    result["tool_charge_usd"] = usd(money(obj(usage.get("cost_details")).get("server_tool_cost")))


def _search(provider, body, usage, evidence, accounting):
    signals, observed = evidence["signals"], evidence["observed"]
    result = dict(observed=observed, unit=SEARCH_UNITS[provider], basis="unknown", paths=[],
                  count=None, reported_count=None, partial_count=None, proxy_count=None,
                  engine=None, exa_invocations=None, native_units=None, billed_extra_results=None,
                  tool_charge_usd=None)
    if provider == "openai":
        _openai_actions(body, evidence, result)
    elif provider == "gemini":
        queries = [s for s in signals if s["type"] == "webSearchQuery"
                   and isinstance(s["raw"], str) and s["raw"].strip()]
        if queries:
            result.update(basis="proxy", proxy_count=len({s["raw"] for s in queries}),
                          paths=[s["path"] for s in queries])
    else:
        counter = next((s for s in signals if s["type"] == _COUNTERS[provider]), None)
        if counter:
            count = _count(counter["raw"])
            result.update(paths=[counter["path"]], reported_count=count)
            if provider == "xai" and not all(isinstance(v, str) and v for v in usage["server_side_tools_used"]):
                result.update(reported_count=None, observed="unknown")
            elif count == 0 and (observed == "used" or (observed == "failed" and provider != "anthropic")):
                result["basis"] = "conflict"
            elif count is not None:
                result.update(basis="reported", count=count)
        elif provider == "anthropic" and observed == "not_used":
            result.update(basis="non_use", count=0)
        if provider == "openrouter":
            _gateway(body, signals, usage, result)
        elif provider == "mistral":
            billing = accounting.get("mistral_billing_evidence") or {}
            result["tool_charge_usd"] = obj(billing.get("connector_charge_usd")).get("value")
    return result


def measurements(request, observed, outcome, accounting):
    """Keep counts and typed paths only. Signals themselves can contain queries and answers."""
    provider = request["provider"]
    body = obj(observed.get("body")) if observed["delivery"] == "received" else {}
    usage = obj(body.get("usageMetadata" if provider == "gemini" else "usage"))
    if provider == "openrouter":
        usage = gateway_usage(body)
    evidence = outcome.get("search_evidence")
    if not evidence or provider == "openrouter":
        # Older gateway observations can predate executed-engine signals.
        evidence = search_evidence(provider, body, request["web_search"])
    return _tokens(provider, usage, accounting, outcome), _search(provider, body, usage, evidence, accounting)
