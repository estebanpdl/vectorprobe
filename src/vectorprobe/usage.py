"""Price saved provider usage without treating absent evidence as a charge of zero."""

from decimal import Decimal

from .pricing import money, priced_units, token_rate, total_usd, usd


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
    return total_input, {"input": inputs, "cached": cached, "write_short": short,
                         "write_long": long, "output": outputs}, None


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


def search_usage(provider, requested, body, usage, evidence):
    signals = (evidence or {}).get("signals", [])
    if provider == "anthropic":
        count = _count(_object(usage.get("server_tool_use")), "web_search_requests")
        if count is None and (requested or signals):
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
    complete = (body.get("status") == "completed" and isinstance(body.get("output"), list)
                and bool(body["output"]) and all(isinstance(item, dict) and isinstance(item.get("type"), str)
                                                 for item in body["output"]))
    if uncertain or (requested and not complete):
        return count, "incomplete search action evidence"
    return count, None


def account(request, prices, observation, outcome, *, fixture=False):
    body = _object(observation.get("body"))
    provider = request["provider"]
    usage = _object(body.get("usageMetadata" if provider == "gemini" else "usage"))
    inputs, units, reasoning = {"openai": _openai, "anthropic": _anthropic, "gemini": _gemini}[provider](usage)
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
    if fixture:
        return "uncharged", "0", {"kind": "fixture", "token_counts": token_counts}
    entry = prices.get("entry") or {}
    counts = dict(units)
    costs, missing = {}, []
    for name, count in units.items():
        rate = token_rate(entry, name, inputs or 0)
        if count is None or (count and (rate is None or (inputs is None and entry.get("long_input_threshold")))):
            missing.append(name)
        else:
            costs[name] = usd(Decimal(0) if count == 0 else priced_units(rate, count, per_million=True))
    tool_count, issue = search_usage(provider, request["web_search"], body, usage, outcome.get("search_evidence"))
    counts["search"] = tool_count
    rate = money(entry.get("usd_per_search"))
    if tool_count and rate is None:
        missing.append("search price")
    else:
        costs["search"] = usd(priced_units(rate, tool_count) if tool_count else Decimal(0))
    if issue:
        missing.append(issue)
    if not entry:
        missing.append("missing catalog entry")
    search_evidence = outcome.get("search_evidence") or {}
    outside_request = not request["web_search"] and bool(search_evidence.get("off_condition_evidence"))
    if provider == "anthropic" and request["web_search"]:
        for tool in (request.get("wire") or {}).get("tools", []):
            if tool.get("name") == "web_search" and "max_uses" in tool and tool_count > tool["max_uses"]:
                outside_request = True
    subtotal = total_usd(Decimal(value) for value in costs.values())
    calculated = None if missing else usd(subtotal)
    details = {"catalog_version": prices.get("version"), "counts": counts, "token_counts": token_counts,
               "components_usd": costs, "known_subtotal_usd": usd(subtotal), "missing": missing,
               "unbounded_exposure": outside_request and bool(missing),
               "calculated_usd": calculated, "reported_charge": observation.get("reported_charge")}

    charge = _object(details["reported_charge"])
    reported = money(charge.get("amount"))
    if reported is not None and charge.get("currency") == "USD" and charge.get("source"):
        return "settled", usd(reported), details | {"kind": "reported"}
    unbilled = _object(outcome.get("billing_evidence")).get("kind")
    if unbilled in ("proven_unsent", "documented_unbilled", "measured_unbilled"):
        return "uncharged", "0", details | {"kind": unbilled}
    if calculated is not None and outcome["status"] not in ("outcome_unknown", "received_error"):
        return "settled", calculated, details | {"kind": "calculated"}
    state = "unresolved" if outcome["status"] in ("outcome_unknown", "received_error") else "unpriced"
    return state, None, details | {"kind": "unknown"}
