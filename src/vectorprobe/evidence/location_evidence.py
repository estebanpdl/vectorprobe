"""Separate the submitted search hint, provider echoes and tool-scoped reports."""

from ..configuration.search_locations import FIELDS, NEUTRAL
from .route_search import indexed_objects


def _tool_location(provider, wire):
    if not isinstance(wire, dict):
        return None, None
    for tool, path in indexed_objects(wire.get("tools"), "$.tools"):
        kind = tool.get("type")
        if (provider == "openai" and kind == "web_search" or
                provider == "anthropic" and tool.get("name") == "web_search"):
            return path + ".user_location", tool.get("user_location")
        if provider == "mistral" and kind == "web_search":
            return path, None
        if provider == "openrouter" and kind == "openrouter:web_search":
            parameters = tool.get("parameters")
            return path + ".parameters.user_location", parameters.get("user_location") if isinstance(parameters, dict) else None
        if provider == "xai" and isinstance(tool.get("web_search"), dict):
            return path + ".web_search.user_location", tool["web_search"].get("user_location")
        if provider == "gemini" and "googleSearch" in tool:
            return path + ".googleSearch", None
    return None, None


def _reported(provider, body):
    path, value = _tool_location(provider, body)
    if isinstance(value, dict):
        yield "tool_configuration_echo", path, value
    if provider == "xai":
        path, value = _tool_location(provider, body.get("settings"))
        if isinstance(value, dict):
            yield "tool_configuration_echo", "$.settings" + path[1:], value
    if provider in {"openrouter", "openai"}:
        for item, path in indexed_objects(body.get("output"), "$.output"):
            if item.get("type") not in {"web_search_call", "openrouter:web_search"}:
                continue
            action = item.get("action")
            if isinstance(action, dict) and isinstance(action.get("user_location"), dict):
                yield "search_action", path + ".action.user_location", action["user_location"]
    if provider == "anthropic":
        for block, path in indexed_objects(body.get("content"), "$.content"):
            data = block.get("input")
            if (block.get("type") == "server_tool_use" and block.get("name") == "web_search"
                    and isinstance(data, dict) and isinstance(data.get("user_location"), dict)):
                yield "tool_input", path + ".input.user_location", data["user_location"]


def location_record(request, raw_request, body, delivery, search, *, dispatch_marked=False, legacy_campaign=False):
    if not request["web_search"]:
        return {}
    provider = request["provider"]
    location = request.get("search_location") or {}
    profile, fields = location.get("profile"), location.get("fields")
    planned_path, _ = _tool_location(provider, request.get("wire"))
    historical = None
    if not location and provider == "openai":
        if planned_path is not None:
            historical = "historical_us_default"
        elif legacy_campaign:
            historical = "historical_unverified"
    basis = location.get("basis")
    if not location:
        description, source = NEUTRAL[provider]
        if historical == "historical_us_default":
            description = "The historical Responses tool omitted user_location. The documented default was US."
        elif historical == "historical_unverified":
            description = "The saved admission contains no OpenAI search tool establishing a location."
        basis = {"source": source, "description": description, "checked": "2026-11-29"}
    raw_path, sent = _tool_location(provider, raw_request)
    if raw_path and delivery not in (None, "unsent"):
        wire_state = "object" if sent is not None else "omitted"
    else:
        wire_state = "not_sent" if delivery == "unsent" or (delivery is None and not dispatch_marked) else "unknown"
        sent = None
    reports = []
    for scope, path, value in _reported(provider, body if isinstance(body, dict) else {}):
        reports.append({"scope": scope, "path": path, "value": value,
                        "unreported_fields": sorted(set(fields or {}) - value.keys())})
    disagreement = None
    compared = set()
    conflict = False
    for item in reports:
        value = item["value"]
        for key in FIELDS.intersection(value, fields or {}):
            compared.add(key)
            actual = value[key]
            if key == "country" and isinstance(actual, str):
                actual = actual.upper()
            conflict |= actual != fields[key]
    if conflict or (compared and compared == set(fields or {})):
        disagreement = conflict
    signals = [s for s in search.get("signals") or []
               if s["type"] in {"executed_search_engine", "returned_search_engine"}]
    engines = {s["raw"].strip().lower() for s in signals if s.get("state") == "used"}
    observed = "unknown" if dispatch_marked and delivery is None else search["observed"]
    native_comparison = provider == "openrouter" and bool(fields or location.get("paired_profiles"))
    if native_comparison and engines & {"exa", "firecrawl", "parallel", "perplexity"}:
        disposition = "excluded_non_native"
    elif not fields and not native_comparison:
        disposition = historical or "neutral"
    elif observed == "not_applicable":
        disposition = "not_sent"
    elif observed == "not_used":
        disposition = "no_search"
    elif observed != "used":
        disposition = "search_use_uncertain"
    elif native_comparison and engines != {"native"}:
        disposition = "engine_uncertain"
    elif disagreement:
        disposition = "reported_conflict"
    else:
        disposition = "localized_request" if fields else "neutral"
    return {"search_location_profile": profile if location else (None if historical else "none"),
            "search_location_requested": fields, "search_location_reported": reports or None,
            "search_location_evidence": {"scope": search["scope"], "basis": basis, "delivery": delivery, "wire_state": wire_state,
                                         "tool_path": raw_path or planned_path, "sent": sent,
                                         "search_observed": observed, "engine_signals": signals or None,
                                         "native_comparison": native_comparison if provider == "openrouter" else None,
                                         "disagreement": disagreement, "disposition": disposition}}
