"""Price saved provider usage without treating absent evidence as a charge of zero."""

from decimal import Decimal

from .mistral_billing import cache_usage
from ..providers.openrouter.search import saved_options
from .gateway_search_prices import search_price
from .pricing import money, priced_units, token_rate, total_usd, usd
from ..providers.capabilities import sent_tool
from ..evidence.search_evidence import complete_openai_output
from ..evidence.route_evidence import fallback_charge, gateway_credits, gateway_usage
from ..evidence.reasoning_evidence import reported_tokens


def _count(data, key, default=None):
    value = data.get(key, default)
    return value if type(value) is int and value >= 0 else None


def _object(value):
    return value if isinstance(value, dict) else {}


def _subtract(total, *parts):
    if total is None or None in parts or sum(parts) > total:
        return None
    return total - sum(parts)


def _openai(usage):
    inputs, outputs = _count(usage, "input_tokens"), _count(usage, "output_tokens")
    details = _object(usage.get("input_tokens_details"))
    cached = _count(details, "cached_tokens", 0 if inputs is not None and inputs < 1024 else None)
    writes = _count(details, "cache_write_tokens", 0 if inputs is not None and inputs < 1024 else None)
    split = _object(details.get("cache_write_tokens_details"))
    # The qualified mapping omits prompt_cache_options, whose write lifetime defaults to 30 minutes.
    short = _count(split, "ttl_30m_tokens", writes)
    long = _count(split, "ttl_12h_tokens", 0)
    if writes is None or short is None or long is None or short + long != writes:
        short = long = None
    units = {"input": _subtract(inputs, cached, writes), "cached": cached, "write_short": short,
             "write_long": long, "output": outputs}
    reasoning = _count(_object(usage.get("output_tokens_details")), "reasoning_tokens")
    total = _count(usage, "total_tokens")
    if ((total is not None and None not in (inputs, outputs) and inputs + outputs != total)
            or (reasoning is not None and outputs is not None and reasoning > outputs)):
        units["output"] = None
    return inputs, units, reasoning


def _anthropic(usage):
    inputs, outputs = _count(usage, "input_tokens"), _count(usage, "output_tokens")
    cached = _count(usage, "cache_read_input_tokens", 0)
    writes = _count(usage, "cache_creation_input_tokens", 0)
    split = _object(usage.get("cache_creation"))
    long = _count(split, "ephemeral_1h_input_tokens", 0)
    short = _count(split, "ephemeral_5m_input_tokens", _subtract(writes, long))
    if None in (writes, short, long) or short + long != writes:
        short = long = None
    total_input = sum((inputs, cached, writes)) if None not in (inputs, cached, writes) else None
    reasoning = reported_tokens("anthropic", usage)
    if outputs is not None and reasoning is not None and reasoning > outputs:
        outputs = None
    return total_input, {"input": inputs, "cached": cached, "write_short": short,
                         "write_long": long, "output": outputs}, reasoning


def _gemini(usage):
    prompt = _count(usage, "promptTokenCount")
    tool = _count(usage, "toolUsePromptTokenCount", 0)
    cached = _count(usage, "cachedContentTokenCount", 0)
    visible = _count(usage, "candidatesTokenCount")
    thoughts = _count(usage, "thoughtsTokenCount", 0)
    inputs = prompt + tool if None not in (prompt, tool) else None
    outputs = visible + thoughts if None not in (visible, thoughts) else None
    # An unexplained difference can be unreported thinking or intermediate tool usage.
    total = _count(usage, "totalTokenCount")
    if total is not None and None not in (inputs, outputs) and inputs + outputs != total:
        outputs = None
    return inputs, {"input": _subtract(inputs, cached), "cached": cached, "output": outputs}, thoughts


def _xai(usage):
    inputs = _count(usage, "prompt_tokens")
    cached = _count(usage, "cached_prompt_text_tokens", 0)
    visible = _count(usage, "completion_tokens")
    reasoning = _count(usage, "reasoning_tokens", 0)
    total = _count(usage, "total_tokens")
    output = visible
    if total is not None and None not in (inputs, visible, reasoning):
        if total == inputs + visible + reasoning:
            output = visible + reasoning
        elif total != inputs + visible:
            output = None
    elif reasoning:
        output = None
    return inputs, {"input": _subtract(inputs, cached), "cached": cached, "output": output}, reasoning


def _mistral(usage):
    inputs = _count(usage, "prompt_tokens")
    cached = _count(_object(usage.get("prompt_tokens_details")), "cached_tokens")
    outputs = _count(usage, "completion_tokens")
    total = _count(usage, "total_tokens")
    connector = _count(usage, "connector_tokens", 0)
    if None not in (inputs, outputs, total, connector) and total != inputs + outputs + connector:
        outputs = None
    return inputs, {"input": _subtract(inputs, cached), "cached": cached, "output": outputs}, None


def _openrouter(usage):
    inputs, outputs = _count(usage, "input_tokens"), _count(usage, "output_tokens")
    parts = _object(usage.get("input_tokens_details"))
    cached, written = _count(parts, "cached_tokens"), _count(parts, "cache_write_tokens", 0)
    reasoning = _count(_object(usage.get("output_tokens_details")), "reasoning_tokens")
    total = _count(usage, "total_tokens")
    if ((None not in (inputs, outputs, total) and total != inputs + outputs)
            or (reasoning is not None and outputs is not None and reasoning > outputs)):
        outputs = None
    return inputs, {"input": _subtract(inputs, cached, written), "cached": cached,
                    "write_short": written, "output": outputs}, reasoning


def search_usage(provider, requested, body, usage, evidence, *, tool_sent):
    signals = (evidence or {}).get("signals", [])
    counters = {"xai": "server_side_web_search", "mistral": "web_search_connector",
                "openrouter": "gateway_web_search_requests"}
    if provider in counters:
        for signal in signals:
            number = signal["raw"]
            if signal["type"] == counters[provider] and type(number) is int and number >= 0:
                if number == 0 and (evidence or {}).get("observed") in ("used", "failed"):
                    return None, "search counter conflicts with execution evidence"
                return number, None
        if provider in ("xai", "mistral") and not tool_sent:
            issue = "unexpected search evidence without a billed counter" if (evidence or {}).get("off_condition_evidence") else None
            return None, issue
        return None, "missing billed search counter"
    if provider == "anthropic":
        count = _count(_object(usage.get("server_tool_use")), "web_search_requests")
        if count is None and (requested or signals) and (evidence or {}).get("observed") != "not_used":
            return 0, "missing billed web_search_requests"
        return count or 0, None
    if provider == "gemini":
        queries = {s["raw"] for s in signals if s["type"] in ("webSearchQuery", "imageSearchQuery")
                   and isinstance(s["raw"], str) and s["raw"].strip()}
        if requested or queries or (evidence or {}).get("off_condition_evidence"):
            return len(queries), "grounding metadata can omit billed queries"
        return 0, None
    calls = [s["raw"] for s in signals if s["type"] == "web_search_call"]
    count = 0
    seen = set()
    uncertain = False
    for call in calls:
        action = _object(call.get("action")).get("type")
        if action in ("open_page", "find_in_page"):
            continue
        if action != "search" or call.get("status") != "completed":
            uncertain = True
            continue
        call_id = call.get("id")
        if isinstance(call_id, str):
            if call_id in seen:
                continue
            seen.add(call_id)
        count += 1
    citation_without_call = not calls and any(s["state"] == "attributed" for s in signals)
    if uncertain or citation_without_call or (requested and not complete_openai_output(body)):
        return count, "incomplete search action evidence"
    return count, None


def account(request, prices, observation, outcome, *, fixture=False, mistral_billing=None):
    body = _object(observation.get("body"))
    provider = request["provider"]
    usage = _object(body.get("usageMetadata" if provider == "gemini" else "usage"))
    if provider == "openrouter":
        usage = gateway_usage(body)
    if mistral_billing:
        usage = cache_usage(usage, mistral_billing)
    inputs, units, reasoning = {"openai": _openai, "anthropic": _anthropic, "gemini": _gemini,
                               "xai": _xai, "mistral": _mistral, "openrouter": _openrouter}[provider](usage)
    reported_total = _count(usage, "totalTokenCount" if provider == "gemini" else "total_tokens")
    writes = (units.get("write_short"), units.get("write_long"))
    outputs = units["output"]
    total_tokens = reported_total
    if total_tokens is None and inputs is not None and outputs is not None:
        total_tokens = inputs + outputs
    token_counts = {"input": inputs, "output": outputs, "reported_total": reported_total,
                    "total": total_tokens,
                    "cached_input": units.get("cached") if usage else None,
                    "cache_write": sum(writes) if usage and None not in writes else None,
                    "reasoning": reasoning if usage else None}
    if "reasoning" in request:
        reasoning = reported_tokens(provider, usage)
        token_counts.update(reasoning=reasoning, non_reasoning_output=_subtract(outputs, reasoning))
    if fixture:
        return "uncharged", "0", {"kind": "fixture", "token_counts": token_counts}
    entry = prices.get("entry") or {}
    route_mismatch = outcome.get("status") == "route_mismatch"
    external = provider == "openrouter" and not gateway_credits(body, usage)
    fallback = "gateway_pool" in request
    if route_mismatch or external or fallback:
        entry = {}
    counts = dict(units)
    costs, missing = {}, []
    failed_gateway = (provider == "openrouter" and outcome["status"] == "received_error"
                      and type(observation.get("http_status")) is int
                      and _object(body.get("error")).get("code") == observation.get("http_status"))
    if provider == "openrouter" and not failed_gateway and money(entry.get("usd_per_request")):
        costs["request"] = usd(money(entry["usd_per_request"]))
    rate_input = inputs or 0
    if provider == "xai" and request["web_search"] and entry.get("long_input_threshold") and rate_input >= entry["long_input_threshold"]:
        # Aggregated server-side turns may cross a threshold only in aggregate.
        rate_input = 0
        missing.append("input tier of individual server-side turns")
    for name, count in units.items():
        if failed_gateway and not external and not fallback:
            costs[name] = "0"
            continue
        rate = token_rate(entry, name, rate_input)
        if count is None or (count and (rate is None or (inputs is None and entry.get("long_input_threshold")))):
            missing.append(name)
        else:
            costs[name] = usd(Decimal(0) if count == 0 else priced_units(rate, count, per_million=True))
    tool_sent = False
    if provider in ("xai", "mistral") and observation.get("delivery", "received") == "received":
        wire = _object(observation.get("sdk_receipt")).get("raw_request", request.get("wire"))
        tool_sent = sent_tool(request | {"wire": _object(wire)})[0] is not None
    tool_count, issue = search_usage(provider, request["web_search"], body, usage, outcome.get("search_evidence"),
                                     tool_sent=tool_sent)
    counts["search"] = tool_count
    # The gateway bills its server tool even when an external key funds inference.
    tool_entry = (prices.get("entry") or {}) if external and not route_mismatch else entry
    rate = money(tool_entry.get("usd_per_search"))
    tool_charge = money(_object(usage.get("cost_details")).get("server_tool_cost")) if provider == "openrouter" else None
    if provider == "openrouter" and tool_count and tool_charge is None:
        signals = (outcome.get("search_evidence") or {}).get("signals", [])
        engines = {s["raw"] for s in signals if s["type"] in {"returned_search_engine", "executed_search_engine"}
                   and isinstance(s["raw"], str)}
        options = saved_options(request.get("wire")) or {}
        engine = next(iter(engines)) if len(engines) == 1 else options.get("engine")
        tariff = search_price(request, tool_entry, reported_engine=engine)
        rate = money(tariff.base_usd) if engine and len(engines) <= 1 else None
        if rate is not None and tariff.extra_results:
            missing.append("number of billable extra search results")
    connector = (mistral_billing or {}).get("connector_charge_usd")
    if connector is not None:
        costs["connector"] = connector["value"]
        issue = None
    elif tool_charge is not None:
        costs["server_tools"] = usd(tool_charge)
        issue = None
    elif tool_count and rate is None:
        missing.append("search price")
    elif tool_count is not None:
        costs["search"] = usd(priced_units(rate, tool_count) if tool_count else Decimal(0))
    if issue:
        missing.append(issue)
    if not prices.get("entry"):
        missing.append("missing catalog entry")
    if route_mismatch:
        missing.append("reported route differs from the price snapshot")
    if provider == "mistral" and connector is None and _count(usage, "connector_tokens", 0) not in (0,):
        missing.append("connector token billing requires separate evidence")
    if provider == "mistral" and inputs is not None and units["cached"] is None:
        floor = token_rate(entry, "cached", inputs)
        if floor is not None and token_rate(entry, "input", inputs) is not None:
            costs["input_lower_bound"] = usd(priced_units(min(floor, token_rate(entry, "input", inputs)),
                                                        inputs, per_million=True))
    if external:
        missing.append("gateway funding or external upstream charges are unverified")
    charge = observation.get("reported_charge")
    if fallback:
        charge = fallback_charge(body, charge, failed=outcome["status"] == "received_error", search=request["web_search"])
        if charge is None:
            missing.append("gateway total for all endpoint attempts is unverified")
    search_evidence = outcome.get("search_evidence") or {}
    outside_request = not request["web_search"] and bool(search_evidence.get("off_condition_evidence"))
    if connector and not tool_sent and money(connector["value"]):
        outside_request = True
    if provider == "anthropic" and request["web_search"]:
        for tool in (request.get("wire") or {}).get("tools", []):
            if tool.get("name") == "web_search" and "max_uses" in tool and tool_count > tool["max_uses"]:
                outside_request = True
    if provider == "openrouter" and tool_count:
        options = saved_options(request.get("wire")) or {}
        if options.get("engine") == "exa" and "max_uses" in options and tool_count > options["max_uses"]:
            outside_request = True
            missing.append("reported search count exceeds the saved invocation limit")
    subtotal = total_usd(Decimal(value) for value in costs.values())
    calculated = None if missing or fallback else usd(subtotal)
    details = {"catalog_version": prices.get("version"), "counts": counts, "token_counts": token_counts,
               "components_usd": costs, "known_subtotal_usd": usd(subtotal), "missing": missing,
               "unbounded_exposure": (outside_request or route_mismatch or external or fallback) and bool(missing),
               "calculated_usd": calculated, "reported_charge": charge}
    rate = token_rate(entry, "output", rate_input)
    def output_cost(count):
        return usd(priced_units(rate, count, per_million=True)) if count is not None and rate is not None else None
    if "reasoning" in request:
        details["output_breakdown_usd"] = {
            "reasoning": output_cost(reasoning) if outputs is not None else None,
            "non_reasoning": output_cost(token_counts["non_reasoning_output"]),
            "basis": "reported token split at the saved output rate, included in output"}
    if failed_gateway and not fallback:
        details["token_billing_evidence"] = {"kind": "failed_gateway_model_tokens", "date": "2026-11-26",
                                             "source": "https://openrouter.ai/pricing"}
    if mistral_billing:
        details["mistral_billing_evidence"] = mistral_billing

    charge = _object(details["reported_charge"])
    reported = money(charge.get("amount"))
    if reported is not None and charge.get("currency") == "USD" and charge.get("source"):
        if provider == "openrouter":
            details.update(known_subtotal_usd=usd(reported), unbounded_exposure=False)
        return "settled", usd(reported), details | {"kind": "reported"}
    unbilled = _object(outcome.get("billing_evidence")).get("kind")
    if unbilled == "proven_unsent":
        return "uncharged", "0", details | {"kind": unbilled, "known_subtotal_usd": "0", "calculated_usd": "0",
                                           "components_usd": {}, "missing": [], "unbounded_exposure": False}
    if not fallback and unbilled in ("documented_unbilled", "measured_unbilled"):
        return "uncharged", "0", details | {"kind": unbilled}
    if calculated is not None and outcome["status"] not in ("outcome_unknown", "received_error"):
        return "settled", calculated, details | {"kind": "calculated"}
    state = "unresolved" if outcome["status"] in ("outcome_unknown", "received_error") else "unpriced"
    return state, None, details | {"kind": "unknown"}
