"""Provider-specific response fields for chat sampling, Conversations and gateway routing."""

from decimal import Decimal

from ..adapter import Outcome
from ..pricing import money, usd
from ..gateway_catalog import SEARCH_ENGINE, endpoint_alias
from .capabilities import sent_tool


def obj(value):
    return value if isinstance(value, dict) else {}


def objects(value):
    return [v for v in value if isinstance(v, dict)] if isinstance(value, list) else []


def gateway_usage(body):
    usage = body.get("usage")
    if isinstance(usage, dict):
        return usage
    return obj(obj(obj(body.get("error")).get("metadata")).get("usage"))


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
        tool = money(obj(usage.get("cost_details")).get("server_tool_cost"))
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


def gateway_mismatches(request, body, header_upstream=None):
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
        if isinstance(provider, str) and provider.casefold() not in (route, route.split("/", 1)[0], vendor):
            mismatches.append("returned upstream " + provider)
        tag = information.get("endpoint_tag") or information.get("tag")
        if isinstance(tag, str) and tag.casefold() != route:
            mismatches.append("returned endpoint " + tag)
    evidence = gateway_route(request, body, header_upstream)
    tag = evidence["reported_endpoint"]
    if isinstance(tag, str) and tag.casefold() != route:
        mismatches.append("returned endpoint " + tag)
    if evidence["zdr_required"] and evidence["zdr_reported"] is False:
        mismatches.append("reported endpoint does not satisfy ZDR")
    attempt = metadata.get("attempt")
    if (len(objects(metadata.get("attempts"))) > 1 or (type(attempt) is int and attempt > 1)
            or metadata.get("strategy") == "fallback"):
        mismatches.append("gateway reported fallback or multiple attempts")
    _, sent_engine = sent_tool(request)
    expected_engine = sent_engine or SEARCH_ENGINE
    for item in objects(body.get("output")):
        if item.get("type") == "openrouter:web_search":
            engine = item.get("engine") or obj(item.get("action")).get("engine")
            if isinstance(engine, str) and engine != expected_engine:
                mismatches.append("returned search engine " + engine)
    return list(dict.fromkeys(mismatches))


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
