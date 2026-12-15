"""Provider-specific response fields for chat sampling, Conversations and gateway routing."""

from decimal import Decimal

from ..execution.adapter import Outcome
from ..accounting.pricing import money, usd
from ..providers.openrouter.catalog import PRECISIONS, endpoint_alias, listed_precision
from ..providers.capabilities import sent_tool


def obj(value):
    return value if isinstance(value, dict) else {}


def objects(value):
    return [v for v in value if isinstance(v, dict)] if isinstance(value, list) else []


def gateway_usage(body):
    usage = body.get("usage")
    if isinstance(usage, dict):
        return usage
    return obj(obj(obj(body.get("error")).get("metadata")).get("usage"))


def executed_engines(body):
    pipeline = obj(body.get("openrouter_metadata")).get("pipeline")
    for stage_index, stage in enumerate(pipeline if isinstance(pipeline, list) else ()):
        data = obj(obj(stage).get("data"))
        engines = obj(data.get("executed_engines")).get("openrouter:web_search")
        if isinstance(engines, list):
            for index, engine in enumerate(engines):
                if isinstance(engine, str) and engine.strip():
                    path = f'$.openrouter_metadata.pipeline[{stage_index}].data.executed_engines["openrouter:web_search"][{index}]'
                    yield {"path": path, "type": "executed_search_engine", "raw": engine, "state": "used"}


def gateway_credits(body, usage):
    error_metadata = obj(obj(body.get("error")).get("metadata"))
    flags = (usage.get("is_byok"), obj(body.get("usage")).get("is_byok"),
             obj(error_metadata.get("usage")).get("is_byok"), error_metadata.get("is_byok"),
             obj(body.get("openrouter_metadata")).get("is_byok"))
    return any(v is False for v in flags) and not any(v is True for v in flags)


def reported_charge(provider, body, *, failed=False, search=False):
    body = obj(body)
    if provider == "xai":
        ticks = obj(body.get("usage")).get("cost_in_usd_ticks")
        if type(ticks) is int or (isinstance(ticks, str) and len(ticks) <= 19 and ticks.isascii() and ticks.isdecimal()):
            if 0 <= int(ticks) <= 2**63 - 1:
                return {"amount": usd(Decimal(int(ticks)).scaleb(-10)), "currency": "USD",
                        "source": "xai_api.SamplingUsage.cost_in_usd_ticks"}
    if provider == "openrouter":
        usage = gateway_usage(body)
        amount = money(usage.get("cost"))
        error_usage = obj(obj(obj(body.get("error")).get("metadata")).get("usage"))
        if "cost" in error_usage and money(error_usage["cost"]) != amount:
            return None
        details = obj(usage.get("cost_details"))
        tool = money(details.get("server_tool_cost"))
        if details.get("server_tool_cost") is not None and tool is None:
            return None
        count = obj(usage.get("server_tool_use_details")).get("web_search_requests")
        if failed and search and tool is None:
            return None
        if type(count) is int and count > 0 and amount == 0 and tool is None:
            return None
        if tool is not None and amount is not None and amount < tool:
            return None
        if amount is not None and gateway_credits(body, usage):
            return {"amount": usd(amount), "currency": "USD", "source": "OpenRouter usage.cost (gateway credits)"}
    return None


def fallback_charge(body, observed, *, failed, search):
    hops = objects(obj(obj(body).get("openrouter_metadata")).get("attempts"))
    if any(hop.get("is_byok") is True or obj(hop.get("usage")).get("is_byok") is True for hop in hops):
        return None
    charge = reported_charge("openrouter", body, failed=failed, search=search)
    if observed is not None and (not charge or obj(observed).get("currency") != "USD"
                                 or money(obj(observed).get("amount")) != money(charge["amount"])):
        return None
    return charge


def gateway_endpoints(body):
    metadata = obj(body.get("openrouter_metadata"))
    endpoints = objects(obj(metadata.get("endpoints")).get("available"))
    return [e for e in endpoints if e.get("selected") is True]


def gateway_route(request, body, upstream=None):
    policy = obj(obj(request.get("wire")).get("provider"))
    metadata = obj(body.get("openrouter_metadata"))
    selected = next(iter(gateway_endpoints(body)), {})
    error_metadata = obj(obj(body.get("error")).get("metadata"))
    error_provider = error_metadata.get("provider_name")
    providers = [selected.get("provider"), body.get("provider"), upstream, error_provider]
    tag = (selected.get("tag") or selected.get("endpoint_tag")
           or error_metadata.get("endpoint_tag") or body.get("endpoint_tag"))
    if not isinstance(tag, str):
        tag = next((p for p in providers if isinstance(p, str) and "/" in p), None)
    provider = next((p for p in providers if isinstance(p, str) and "/" not in p), None)
    zdr = selected.get("zdr", metadata.get("zdr"))
    return {"requested_endpoint": request.get("route"), "reported_provider": provider,
            "reported_endpoint": tag, "endpoint_model": selected.get("model"),
            "allow_fallbacks": policy.get("allow_fallbacks"), "zdr_required": policy.get("zdr") is True,
            "zdr_reported": zdr if type(zdr) is bool else None}


def _provider_matches(value, endpoint):
    return value.casefold() in {endpoint.get("provider", "").casefold(), endpoint["tag"].split("/")[0].casefold()}


def _one(signals):
    values = {value.casefold() for value, _ in signals}
    return signals[0] if len(values) == 1 else (None, None)


def _selected_rows(body):
    metadata = obj(body.get("openrouter_metadata"))
    available = obj(metadata.get("endpoints")).get("available")
    return [(row, f"$.openrouter_metadata.endpoints.available[{i}]")
            for i, row in enumerate(available if isinstance(available, list) else [])
            if isinstance(row, dict) and row.get("selected") is True]


def gateway_attempts(body, upstream=None, *, failed=False):
    metadata = obj(body.get("openrouter_metadata"))
    attempts = metadata.get("attempts")
    rows = [(row, f"$.openrouter_metadata.attempts[{i}]") for i, row in
            enumerate(attempts if isinstance(attempts, list) else []) if isinstance(row, dict)]
    if failed or body.get("error") is not None or body.get("status") == "failed":
        rows.extend([(obj(obj(body.get("error")).get("metadata")), "$.error.metadata"), (body, "$"), *_selected_rows(body)])
        if upstream:
            rows.append(({"provider": upstream}, "sdk_receipt.returned_upstream"))
    hops = []
    for row, source in rows:
        hop = {k: row[k] for k in ("provider", "provider_name", "endpoint_tag", "tag", "model", "status", "zdr") if k in row}
        if hop:
            hops.append({"source": source, **hop})
    return hops


def _serving_signals(body, upstream, upstream_source):
    rows = [*_selected_rows(body), (body, "$")]
    if upstream:
        rows.append(({"provider": upstream}, upstream_source))
    tags, providers, precisions = [], [], []
    for row, path in rows:
        for key in ("tag", "endpoint_tag", "provider", "quantization", "precision"):
            value = row.get(key)
            if not isinstance(value, str) or not value.strip():
                continue
            source = f"{path}.{key}" if path.startswith("$") else path
            if key in ("quantization", "precision"):
                if value.casefold() in PRECISIONS:
                    precisions.append((value.casefold(), source))
            elif key == "provider" and "/" not in value:
                providers.append((value, source))
            else:
                tags.append((value, source))
    return tags, providers, precisions


def serving_evidence(request, body, upstream=None, *, failed=False, upstream_source="header.x-openrouter-provider"):
    """Resolve final serving assertions independently of attempted and available routes."""
    preferred = request.get("gateway_endpoint") or {}
    pool = request.get("gateway_pool", [preferred] if preferred else [])
    policy = obj(obj(request.get("wire")).get("provider"))
    tag = request.get("route")
    only = policy.get("only", [e["tag"] for e in pool])
    metadata = obj(body.get("openrouter_metadata"))
    failed = failed or body.get("error") is not None or body.get("status") == "failed"
    tags, providers, precisions = ([], [], []) if failed else _serving_signals(body, upstream, upstream_source)
    served, tag_source = _one(tags)
    listed = next((e for e in pool if served and served.casefold() == e["tag"].casefold()), {})
    provider, provider_source = _one(providers)
    possible = [listed] if listed else pool
    if providers and any(all(_provider_matches(value, e) for value, _ in providers) for e in possible):
        provider, provider_source = providers[0]
    conflict = bool(tags and not served) or bool(providers and
                                                 (not provider or (listed and not _provider_matches(provider, listed))))
    differs = None
    precision, precision_source = _one(precisions)
    if conflict:
        granularity = "conflicting"
        served = tag_source = provider = provider_source = precision = precision_source = None
    elif served:
        granularity = "exact_endpoint"
        if tag:
            differs = served.casefold() != tag.casefold()
        if not provider and listed:
            provider, provider_source = listed["provider"], "snapshot.provider"
        if not precisions:
            precision, precision_source = listed_precision(listed)
    elif provider:
        granularity = "provider_only"
        if preferred:
            if not _provider_matches(provider, preferred):
                differs = True
            elif [e["tag"] for e in pool if _provider_matches(provider, e)] == [tag]:
                differs = False
    else:
        granularity = "unreported"
    selected = [] if failed else gateway_endpoints(body)
    models = {e["model"] for e in selected if isinstance(e.get("model"), str)}
    zdr = [r["zdr"] for r in [*selected, metadata] if type(r.get("zdr")) is bool]
    preferred_precision, preferred_source = listed_precision(preferred)
    reported = gateway_route(request, body, upstream)
    return {"requested_endpoint": tag, "requested_source": "admission.route" if tag else None,
            "allowed_tags": only, "pool_source": "admission.wire.provider.only" if "only" in policy else None,
            "allow_fallbacks": policy.get("allow_fallbacks", "gateway_pool" in request),
            "gateway_attempt": metadata.get("attempt"), "gateway_strategy": metadata.get("strategy"),
            "attempt_evidence": gateway_attempts(body, upstream, failed=failed),
            "reported_provider": reported["reported_provider"], "reported_endpoint": reported["reported_endpoint"],
            "served_provider": provider, "served_tag": served,
            "endpoint_model": next(iter(models)) if len(models) == 1 else None,
            "zdr_required": bool(request.get("gateway_zdr") or policy.get("zdr")), "zdr_reported": all(zdr) if zdr else None,
            "granularity": granularity, "provider_source": provider_source, "tag_source": tag_source,
            "listed_route_precision": preferred_precision, "listed_precision_source": preferred_source,
            "served_route_precision": precision, "served_precision_source": precision_source,
            "served_differs_from_requested": differs}


def _pool_mismatches(request, body, header_upstream):
    evidence = serving_evidence(request, body, header_upstream)
    tag, provider = evidence["served_tag"], evidence["served_provider"]
    pool = request["gateway_pool"]
    candidates = pool
    issues = []
    if evidence["granularity"] == "conflicting":
        issues.append("contradictory serving evidence")
    if tag:
        candidates = [e for e in candidates if e["tag"].casefold() == tag.casefold()]
        if not candidates:
            issues.append("returned endpoint " + tag)
    if provider:
        candidates = [e for e in candidates if _provider_matches(provider, e)]
        if not candidates:
            issues.append("returned upstream " + provider)
    models = [r.get("model") for r in [body, *gateway_endpoints(body)]]
    for model in models:
        if isinstance(model, str) and model != request["model"]:
            candidates = [e for e in candidates if endpoint_alias(request["model"], e) == model]
            if not candidates:
                issues.append("returned model " + model)
    if evidence["zdr_required"] and evidence["zdr_reported"] is False:
        issues.append("reported endpoint does not satisfy ZDR")
    for hop in evidence["attempt_evidence"]:
        hop_tag = hop.get("endpoint_tag") or hop.get("tag")
        hop_provider = hop.get("provider") or hop.get("provider_name")
        if isinstance(hop_provider, str) and "/" in hop_provider:
            hop_tag = hop_tag or hop_provider
            hop_provider = None
        candidates = pool
        if isinstance(hop_tag, str):
            candidates = [e for e in candidates if e["tag"].casefold() == hop_tag.casefold()]
        if not candidates and isinstance(hop_tag, str):
            issues.append("attempted endpoint outside the saved pool " + hop_tag)
        if isinstance(hop_provider, str) and not any(_provider_matches(hop_provider, e) for e in candidates):
            issues.append("attempted upstream outside the saved pool " + hop_provider)
        if evidence["zdr_required"] and hop.get("zdr") is False:
            issues.append("reported endpoint does not satisfy ZDR")
    return issues


def gateway_mismatches(request, body, header_upstream=None, *, execution_engines=True):
    if "gateway_pool" in request:
        mismatches = _pool_mismatches(request, body, header_upstream)
    else:
        mismatches = _pinned_mismatches(request, body, header_upstream)
    _, sent_engine = sent_tool(request)
    for signal in executed_engines(body) if execution_engines else ():
        if sent_engine and signal["raw"] != sent_engine:
            mismatches.append("returned search engine " + signal["raw"])
        if "gateway_pool" in request and not request.get("web_search"):
            mismatches.append("returned a search tool outside the requested condition")
    for item in objects(body.get("output")):
        if item.get("type") == "openrouter:web_search":
            engine = item.get("engine") or obj(item.get("action")).get("engine")
            if sent_engine and isinstance(engine, str) and engine != sent_engine:
                mismatches.append("returned search engine " + engine)
            if "gateway_pool" in request and not request.get("web_search"):
                mismatches.append("returned a search tool outside the requested condition")
    return list(dict.fromkeys(mismatches))


def _pinned_mismatches(request, body, header_upstream):
    metadata = obj(body.get("openrouter_metadata"))
    error_metadata = obj(obj(body.get("error")).get("metadata"))
    reported = [body, error_metadata, *gateway_endpoints(body), *objects(metadata.get("attempts")),
                {"provider": error_metadata.get("provider_name")}, {"provider": header_upstream}]
    mismatches = []
    only = obj(obj(request.get("wire")).get("provider")).get("only") or []
    route = (request.get("route") or (only[0] if len(only) == 1 else "")).casefold()
    vendor = (request.get("gateway_endpoint") or {}).get("provider", "").casefold()
    for information in reported:
        model, provider = information.get("model"), information.get("provider")
        if (isinstance(model, str) and model != request["model"]
                and model != endpoint_alias(request["model"], request.get("gateway_endpoint"))):
            mismatches.append("returned model " + model)
        if request.get("gateway_unlisted") and not route:
            continue
        if isinstance(provider, str) and provider.casefold() not in (route, route.split("/", 1)[0], vendor):
            mismatches.append("returned upstream " + provider)
        for tag in (information.get("endpoint_tag"), information.get("tag")):
            if isinstance(tag, str) and tag.casefold() != route:
                mismatches.append("returned endpoint " + tag)
    evidence = gateway_route(request, body, header_upstream)
    tag = evidence["reported_endpoint"]
    if not request.get("gateway_unlisted") and isinstance(tag, str) and tag.casefold() != route:
        mismatches.append("returned endpoint " + tag)
    if evidence["zdr_required"] and evidence["zdr_reported"] is False:
        mismatches.append("reported endpoint does not satisfy ZDR")
    attempt = metadata.get("attempt")
    if not request.get("gateway_defaults") and (len(objects(metadata.get("attempts"))) > 1
            or (type(attempt) is int and attempt > 1) or metadata.get("strategy") == "fallback"):
        mismatches.append("gateway reported fallback or multiple attempts")
    return mismatches


def metadata(provider, body):
    if provider == "xai":
        items = [o for o in objects(body.get("outputs")) if obj(o.get("message")).get("role") == "ROLE_ASSISTANT"]
        return {"response_id": body.get("id"), "finish_reason": items[-1].get("finish_reason") if items else None,
                "returned_model": body.get("model"), "provider_created_at": body.get("created"), "usage": body.get("usage")}
    if provider == "mistral":
        messages = [e for e in objects(body.get("outputs")) if e.get("type") == "message.output"]
        last = messages[-1] if messages else {}
        return {"response_id": body.get("conversation_id"), "finish_reason": last.get("finish_reason"),
                "returned_model": last.get("model"), "provider_created_at": last.get("created_at"), "usage": body.get("usage")}
    router = obj(body.get("openrouter_metadata"))
    selected = gateway_endpoints(body)
    upstream = next((e.get("provider") for e in selected if isinstance(e.get("provider"), str)), None)
    error_upstream = obj(obj(body.get("error")).get("metadata")).get("provider_name")
    return {"response_id": body.get("id"), "finish_reason": body.get("status"), "returned_model": body.get("model"),
            "returned_upstream": upstream or body.get("provider") or error_upstream, "served_region": router.get("region"),
            "provider_created_at": body.get("created_at"), "usage": gateway_usage(body) or None}


def xai_answer(body, observed):
    outputs = objects(body.get("outputs"))
    messages = [o for o in outputs if obj(o.get("message")).get("role") == "ROLE_ASSISTANT"]
    if not messages:
        return Outcome("parse_error", observed, error_message="missing assistant output")
    answers = [o["message"]["content"] for o in messages if isinstance(o["message"].get("content"), str)]
    finish = messages[-1].get("finish_reason")
    status = {"REASON_STOP": "answered", "REASON_MAX_LEN": "truncated", "REASON_MAX_CONTEXT": "truncated",
              "REASON_TOOL_CALLS": "incomplete", "REASON_TIME_LIMIT": "incomplete"}.get(finish, "incomplete")
    return Outcome(status, observed, "".join(answers) or None, finish)


def mistral_answer(body, observed):
    outputs = objects(body.get("outputs"))
    text = []
    finish = None
    for entry in outputs:
        if entry.get("type") != "message.output" or entry.get("role", "assistant") != "assistant":
            continue
        content = entry.get("content")
        finish = entry.get("finish_reason")
        if isinstance(content, str):
            text.append(content)
        else:
            text.extend(p["text"] for p in objects(content) if p.get("type") == "text" and isinstance(p.get("text"), str))
    status = {"length": "truncated", "model_length": "truncated", "content_filter": "filtered"}.get(
        finish, "answered" if text else "incomplete")
    return Outcome(status, observed, "".join(text) if text else None, finish)
