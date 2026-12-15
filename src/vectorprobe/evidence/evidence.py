"""Interpret direct-provider JSON while retaining the original receipt."""

from ..execution.adapter import Outcome, extract
from ..execution.rate_limits import error_tags, pressure_reason, receipt_conflict
from . import route_evidence
from .provider_errors import POLICY_CODES, embedded_policy_rejection
from .search_evidence import search_evidence

GEMINI_BILLING = "https://aistudio.google.com/docs/billing#am-i-charged-for-failed-requests"
ANTHROPIC_BILLING = "https://support.claude.com/en/articles/8977456-how-do-i-pay-for-my-claude-api-usage"


def transport_error_fields(sdk_error, issue):
    if not sdk_error:
        return {"error_message": issue}
    cause = sdk_error.get("cause", sdk_error)
    return {"error_code": cause["type"], "error_message": cause["message"] or issue}


def is_error_response(status, body, grpc_status=None):
    return (grpc_status not in (None, "OK") or (status is not None and not 200 <= status < 300) or
            (isinstance(body, dict) and (body.get("error") is not None or body.get("status") == "failed"
                                        or body.get("type") == "error")))


def transient_status(status, grpc_status):
    return status in (408, 409, 425, 500, 502, 503, 504, 529) or grpc_status in (
        "UNAVAILABLE", "DEADLINE_EXCEEDED", "ABORTED", "INTERNAL",
    )


def received_error(provider, status, body, *, search_requested=False, grpc_status=None):
    detail = body.get("error") if isinstance(body, dict) else None
    error = detail if isinstance(detail, dict) else {}
    code = error.get("status") if provider == "gemini" else error.get("code") or error.get("type")
    if not isinstance(code, str):
        code = None
    message = error.get("message") if isinstance(error.get("message"), str) else None
    if provider == "xai" and grpc_status:
        code, message = grpc_status, route_evidence.obj(body).get("message")
    elif provider == "mistral" and isinstance(body, dict) and not error:
        code = str(body["code"]) if isinstance(body.get("code"), (int, str)) else None
        message = body.get("message") if isinstance(body.get("message"), str) else None
    elif provider == "openrouter" and type(error.get("code")) is int:
        code = str(error["code"])
    classification = "unclassified"
    tags = error_tags(error if error else route_evidence.obj(body))
    upstream_detail = route_evidence.obj(error.get("metadata")).get("raw")
    labels = " ".join([code or "", message or "", *tags,
                       upstream_detail if isinstance(upstream_detail, str) else ""]).lower()
    hard_quota = bool({"day", "1d", "24h", "month"}.intersection(tags)) or any(term in labels for term in (
        "insufficient_quota", "billing_hard_limit", "billing_not_active", "billing disabled",
        "billing is disabled", "credit balance", "spend limit", "spending limit",
        "daily", "perday", "per_day", "per-day", "per day", "monthly", "hard limit",
        "hard_quota", "hard quota", "hard-quota", "quota_exceeded", "insufficient_credits", "insufficient credits",
        "credits_exhausted", "out of credits", "billing limit",
    ))
    rate_window = any(term in labels for term in ("rate limit", "per minute", "per second"))
    if provider == "gemini" and isinstance(error.get("details"), list):
        # QuotaFailure can identify daily or zero allocation in structured details.
        for detail in error["details"]:
            if not isinstance(detail, dict) or not isinstance(detail.get("violations"), list):
                continue
            for violation in detail["violations"]:
                if isinstance(violation, dict):
                    metric = str(violation.get("quotaId", "")).lower()
                    hard_quota |= "perday" in metric or str(violation.get("quotaValue")) == "0"
                    rate_window |= "perminute" in metric or "persecond" in metric
    pressure = pressure_reason(status, grpc_status, tags)
    if not pressure and (error or code) and (status == 429 or grpc_status == "RESOURCE_EXHAUSTED") and rate_window:
        pressure = "rate limit or short quota window"
    if (not pressure and (status in (503, 529) or grpc_status == "UNAVAILABLE") and (error or code)
            and any(term in labels for term in ("temporarily overloaded", "model is overloaded", "provider is busy"))):
        pressure = "provider reported overload"
    terminal_codes = {
        "authentication_error", "permission_error", "invalid_request_error", "model_not_found",
        "invalid_api_key", "invalid_argument", "permission_denied", "not_found", "unauthenticated",
        "failed_precondition", "out_of_range", "unimplemented",
    }
    retryable = transient_status(status, grpc_status)
    if retryable:
        # A policy error can conflict with a transport failure even outside a successful HTTP envelope.
        terminal_codes.update(POLICY_CODES)
        envelope_type = route_evidence.obj(body).get("error_type")
        if isinstance(envelope_type, str):
            tags.append(envelope_type.casefold())
    terminal = (hard_quota or embedded_policy_rejection(status, body) or status in (400, 401, 402, 403, 404, 405, 413, 422)
                or not terminal_codes.isdisjoint(tags + [(code or "").casefold()]))
    conflict = retryable and terminal
    if retryable:
        classification = "transient"
    elif terminal:
        classification = "terminal"
    elif pressure or code in (
        "slow_down", "server_is_overloaded", "timeout_error", "overloaded_error", "UNAVAILABLE", "DEADLINE_EXCEEDED", "ABORTED",
    ):
        classification = "transient"
    elif (status == 429 or code == "RESOURCE_EXHAUSTED") and (code in ("rate_limit_error", "rate_limit_exceeded", "slow_down") or rate_window):
        classification = "transient"

    billing = None
    # A gateway HTML/JSON failure alone does not establish a Gemini API error.
    google_statuses = {400: ("INVALID_ARGUMENT", "FAILED_PRECONDITION", "OUT_OF_RANGE"),
                       500: ("INTERNAL", "UNKNOWN", "DATA_LOSS")}
    if provider == "gemini" and error.get("code") == status and code in google_statuses.get(status, ()):
        billing = {"kind": "documented_unbilled", "scope": "search-off token charges",
                   "date": "2026-11-24", "source": GEMINI_BILLING}
    if provider == "anthropic" and isinstance(body, dict) and body.get("type") == "error":
        credit_rejection = status == 400 and code == "invalid_request_error" and "credit balance is too low" in labels
        if credit_rejection or (status == 429 and code == "rate_limit_error"):
            billing = {"kind": "documented_unbilled", "scope": "confirmed direct API rejection",
                       "date": "2026-11-24", "source": ANTHROPIC_BILLING}
    if search_requested or ((pressure or conflict) and receipt_conflict(route_evidence.obj(body))):
        billing = None
    return {"status": "received_error", "error_code": code, "error_message": message,
            "error_class": classification, "billing_evidence": billing,
            **({"terminal_signal": True} if conflict else {}),
            **({"pressure_reason": pressure} if pressure and classification == "transient" else {}),
            "safe_to_retry": classification == "transient" and billing is not None}


def _parts_text(parts, *, anthropic=False):
    if not isinstance(parts, list) or any(not isinstance(part, dict) for part in parts):
        raise ValueError("invalid content array")
    parts = [p for p in parts if p.get("type") == "text"] if anthropic else [p for p in parts if not p.get("thought")]
    return "".join(p["text"] for p in parts if isinstance(p.get("text"), str)) or None


def response_metadata(provider, body):
    """Extract identifiers and usage independently of whether answer parsing succeeds."""
    body = body if isinstance(body, dict) else {}
    if provider in ("xai", "mistral", "openrouter"):
        return route_evidence.metadata(provider, body)
    candidates = body.get("candidates")
    first = candidates[0] if isinstance(candidates, list) and candidates and isinstance(candidates[0], dict) else {}
    feedback = body.get("promptFeedback")
    gemini_finish = first.get("finishReason") or (feedback.get("blockReason") if isinstance(feedback, dict) else None)
    finish = {"openai": body.get("status"), "anthropic": body.get("stop_reason"), "gemini": gemini_finish}[provider]
    usage = body.get("usageMetadata" if provider == "gemini" else "usage")
    extra = {}
    if provider == "openai" and isinstance(usage, dict):
        inputs, outputs = usage.get("input_tokens"), usage.get("output_tokens")
        total = usage.get("total_tokens")
        if total is None and type(inputs) is int and type(outputs) is int:
            total = inputs + outputs
        incoming = usage.get("input_tokens_details")
        outgoing = usage.get("output_tokens_details")
        extra["token_counts"] = {
            "input": inputs, "output": outputs, "total": total,
            "reasoning": outgoing.get("reasoning_tokens") if isinstance(outgoing, dict) else None,
            "cached_input": incoming.get("cached_tokens") if isinstance(incoming, dict) else None,
            "cache_write": incoming.get("cache_write_tokens") if isinstance(incoming, dict) else None,
        }
    return {**extra, "response_id": body.get("responseId" if provider == "gemini" else "id"),
            "finish_reason": finish, "returned_model": body.get("model"),
            "returned_model_version": body.get("modelVersion", body.get("model_version")),
            "provider_created_at": body.get("createTime", body.get("created_at")),
            "usage": usage}


def _answer(provider, body, search_requested, observed):
    if not isinstance(body, dict):
        return Outcome("parse_error", observed, error_message="expected a response object")
    if provider in ("openai", "openrouter"):
        return extract(body, search_requested, observed=observed)
    if provider == "xai":
        return route_evidence.xai_answer(body, observed)
    if provider == "mistral":
        return route_evidence.mistral_answer(body, observed)
    elif provider == "anthropic":
        finish = body.get("stop_reason")
        text = _parts_text(body.get("content", []), anthropic=True)
        status = {"end_turn": "answered", "stop_sequence": "answered", "max_tokens": "truncated",
                  "model_context_window_exceeded": "truncated", "refusal": "refused"}.get(finish, "incomplete")
        return Outcome(status if finish is not None else "parse_error", observed, text)
    else:
        blocked = (body.get("promptFeedback") or {}).get("blockReason")
        candidates = body.get("candidates") or []
        first = candidates[0] if candidates else {}
        finish = first.get("finishReason") or blocked
        text = _parts_text((first.get("content") or {}).get("parts", []))
        status = {"STOP": "answered", "MAX_TOKENS": "truncated", "SAFETY": "filtered",
                  "RECITATION": "filtered", "BLOCKLIST": "filtered", "PROHIBITED_CONTENT": "filtered",
                  "SPII": "filtered"}.get(finish, "filtered" if blocked else "incomplete")
        return Outcome(status if finish is not None else "parse_error", observed, text)


def successful(provider, body, search_requested=False, *, request=None, upstream=None):
    evidence = search_evidence(provider, body, search_requested) if isinstance(body, dict) else None
    observed = evidence["observed"] if evidence is not None else "unknown"
    try:
        outcome = _answer(provider, body, search_requested, observed)
    except (AttributeError, IndexError, KeyError, TypeError, ValueError):
        outcome = Outcome("parse_error", observed, error_message="invalid provider content")
    status = outcome.status
    if outcome.answer is None:
        if observed == "failed" and status in {"answered", "incomplete", "parse_error"}:
            status = "tool_error"
        elif status == "answered":
            status = "parse_error"
    if provider == "openrouter" and request is not None and isinstance(body, dict):
        mismatch = route_evidence.gateway_mismatches(request, body, upstream)
        if mismatch:
            status, outcome.reason = "route_mismatch", ", ".join(mismatch)
    return {"status": status, "answer": outcome.answer, "reason": outcome.reason,
            "error_code": outcome.error_code, "error_message": outcome.error_message,
            "observed": observed, "search_evidence": evidence}
