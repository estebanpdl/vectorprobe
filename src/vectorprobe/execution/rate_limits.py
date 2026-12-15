"""Evidence and durable queue limits for a received rate or capacity rejection."""

import json

from .journal import encode
from ..accounting.pricing import quote, usd
from ..evidence.route_evidence import gateway_attempts, gateway_credits, gateway_mismatches, gateway_route, gateway_usage, obj
from ..configuration.settings import ENDPOINTS


TRIP_COUNT = 3
PAUSE_SECONDS = 300
MAX_WAIT_SECONDS = 300
RATE_REASONS = {"rate_limit_error", "rate_limit_exceeded", "rate_limit_reached", "slow_down",
                "too_many_requests", "upstream_provider_shared_pool"}
BUSY_REASONS = {"overloaded_error", "server_is_overloaded", "provider_busy", "upstream_provider_busy"}


def error_tags(error):
    metadata = obj(error.get("metadata"))
    tags = (error.get("code"), error.get("type"), error.get("status"), metadata.get("provider_error_code"),
            metadata.get("limit_source"), metadata.get("reason"), metadata.get("quota_period"),
            metadata.get("quota_type"), error.get("reason"))
    details = error.get("details")
    if isinstance(details, list):
        tags += tuple(obj(detail).get("reason") for detail in details)
    return [tag.casefold() for tag in tags if isinstance(tag, str)]


def pressure_reason(status, grpc, tags):
    if status == 429 or grpc == "RESOURCE_EXHAUSTED":
        return next((tag for tag in tags if tag in RATE_REASONS | BUSY_REASONS), None)
    if status in (503, 529) or grpc == "UNAVAILABLE":
        return next((tag for tag in tags if tag in BUSY_REASONS), None)
    return None


def _has_measurement(node):
    if isinstance(node, dict):
        return any(_has_measurement(v) for k, v in node.items() if k != "is_byok")
    if isinstance(node, list):
        return any(_has_measurement(v) for v in node)
    return node is not None and node != ""


def receipt_conflict(body):
    nodes = [body]
    while nodes:
        node = nodes.pop()
        for key, val in node.items():
            if key == "raw" and isinstance(val, str) and val.lstrip().startswith("{"):
                try:
                    nested = json.loads(val)
                except (ValueError, RecursionError):
                    return "unreadable upstream error envelope"
                if isinstance(nested, dict):
                    nodes.append(nested)
            if key in ("usage", "usageMetadata", "usage_metadata", "cost", "cost_details", "reported_charge"):
                if _has_measurement(val):
                    return "reported charge or usage"
            if key.endswith(("_tokens", "TokenCount")) and val is not None:
                return "reported charge or usage"
            if key in ("output", "outputs", "output_text", "answer", "reasoning_text", "reasoning_content",
                       "content", "choices", "candidates", "delta", "events", "tool_calls",
                       "stream_started", "content_started", "first_content_at") and val:
                return "response content or stream events"
            if isinstance(val, dict):
                nodes.append(val)
            elif isinstance(val, list):
                nodes.extend(v for v in val if isinstance(v, dict))
    return None


def assess_rejection(request, observed):
    """Disqualifiers also take precedence over a stale documented-unbilled hint."""
    body = obj(observed.get("body"))
    provider = request["provider"]
    if request.get("region") or (request["endpoint"], request["api_version"]) != ENDPOINTS[provider]:
        return "unverified provider endpoint"
    if provider == "openrouter":
        upstream = obj(observed.get("sdk_receipt")).get("returned_upstream")
        code = obj(body.get("error")).get("code")
        if type(code) is int and code != observed["http_status"]:
            return "conflicting gateway status"
        route = gateway_route(request, body, upstream)
        policy = obj(obj(request.get("wire")).get("provider"))
        fallback = "gateway_pool" in request
        allowed = [e["tag"] for e in request["gateway_pool"]] if fallback else [request.get("route")]
        identified = route["reported_provider"] or route["reported_endpoint"]
        if fallback and not identified:
            identified = any(any(hop.get(k) for k in ("provider", "provider_name", "tag", "endpoint_tag"))
                             for hop in gateway_attempts(body, upstream, failed=True))
        if (not request.get("route") or policy.get("only") != allowed
                or route["allow_fallbacks"] is not fallback
                or not identified
                or gateway_mismatches(request, body, upstream)):
            return "unverified or mismatched route"
    else:
        reported = (body.get("provider"), obj(observed.get("sdk_receipt")).get("returned_upstream"))
        if request.get("route") or any(isinstance(v, str) and v.casefold() != provider for v in reported):
            return "unverified provider route"
    if observed.get("reported_charge"):
        return "reported charge or usage"
    raw_request = obj(obj(observed.get("sdk_receipt")).get("raw_request"))
    if obj(request.get("wire")).get("stream") or raw_request.get("stream"):
        return "no verified pre-content stream boundary"
    return receipt_conflict(body)


def bounded_retry(request, prices, observed, result, accounting, exposure, reason):
    # A finite price limits the risk of a normal overload. It cannot resolve contradictory rejection evidence.
    if reason is None and result.get("terminal_signal") and not (result["safe_to_retry"] and exposure == "uncharged"):
        reason = "terminal signal requires unbilled evidence"
    if reason is None and exposure not in ("uncharged", "unresolved"):
        reason = "exposure is not qualified"
    if reason is None and exposure == "unresolved":
        body = obj(observed.get("body"))
        credits = request["provider"] == "openrouter" and gateway_credits(body, gateway_usage(body))
        bound = quote(request, prices, gateway_credits_confirmed=credits).bound if prices.get("entry") else None
        if bound is None or accounting.get("unbounded_exposure"):
            reason = "unbounded prior exposure"
        else:
            accounting["retry_exposure_upper_usd"] = usd(bound)
    result["safe_to_retry"] = reason is None
    return reason or ("bounded open exposure" if exposure == "unresolved" else "confirmed uncharged")


def route_key(request):
    if "gateway_pool" in request:
        return encode([request["provider"], request["endpoint"], request.get("region"), request["model"],
                       [e["tag"] for e in request["gateway_pool"]]])
    return encode([request["provider"], request["endpoint"], request.get("region"),
                   request.get("route") or request["model"]])


def record_route(db, request, result, now, retry_at):
    key = route_key(request)
    policy = result.get("retry_policy") or {}
    if policy.get("decision") in ("unverified or mismatched route", "unverified provider route",
                                  "unverified provider endpoint", "conflicting gateway status"):
        return
    row = db.execute("SELECT * FROM route_limits WHERE route=?", (key,)).fetchone()
    if not result.get("pressure_reason"):
        if row and result.get("status") not in ("unsent", "outcome_unknown"):
            db.execute("UPDATE route_limits SET consecutive=0 WHERE route=?", (key,))
        return
    consecutive = row["consecutive"] if row and (not row["paused_until"] or now < row["paused_until"]) else 0
    count = min(consecutive + 1, TRIP_COUNT)
    paused = row["paused_until"] if row and row["paused_until"] > now else 0
    if count >= TRIP_COUNT:
        paused = max(paused, now + PAUSE_SECONDS, retry_at)
    until = max(retry_at, row["retry_at"] if row else 0)
    db.execute("""INSERT INTO route_limits(route,consecutive,retry_at,paused_until) VALUES(?,?,?,?)
                  ON CONFLICT(route) DO UPDATE SET consecutive=excluded.consecutive,
                  retry_at=excluded.retry_at, paused_until=excluded.paused_until""", (key, count, until, paused))
    result["retry_policy"].update(consecutive=count, route_paused_until=paused or None)
