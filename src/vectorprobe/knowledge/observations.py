"""Project direct dispatches and expose the received-evidence subset separately."""

from collections import Counter
from datetime import datetime, timezone
import json
import re

from ..configuration.settings import GENERATION_KEYS, SEARCH_KEYS
from ..configuration.search_locations import FIELDS
from ..evidence.evidence import response_metadata
from ..evidence.provider_errors import POLICY_CODES, reported_error_fields
from ..evidence.route_evidence import gateway_endpoints, obj, serving_evidence
from .metering import measurements


def timestamp(epoch=None):
    stamp = datetime.now(timezone.utc) if epoch is None else datetime.fromtimestamp(epoch, timezone.utc)
    return stamp.isoformat(timespec="microseconds").replace("+00:00", "Z")


def canonical(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))


def _subset(source, allowed):
    return {k: v for k, v in source.items() if k in allowed}


def condition(request):
    """Select controls explicitly. Provider bodies can also contain messages and instructions."""
    policy = request.get("reasoning", {})
    location = request.get("search_location") or {}
    routing = (request.get("wire") or {}).get("provider") or {}
    generation = request.get("generation_policy", {}).get("effective", request["generation"])
    return {
        "reasoning": policy.get("requested", "provider_default"),
        "enabled": policy.get("effective_enabled"),
        "effort": generation.get("reasoning_effort"),
        "generation": _subset(generation, GENERATION_KEYS),
        "reasoning_controls": policy.get("controls", {}),
        "capture": policy.get("capture", {}),
        "web_search": request["web_search"],
        "search_options": _subset(request.get("search_options") or {}, SEARCH_KEYS[request["provider"]]),
        "location": location.get("profile", "none"),
        "location_fields": _subset(location.get("fields") or {}, FIELDS),
        "allowed_routes": routing.get("only", []),
        "allow_fallbacks": routing.get("allow_fallbacks", False),
        "zdr": routing.get("zdr", False),
    }


def scope(request):
    provider = request["provider"]
    return dict(provider=provider, model=request["model"], endpoint=request["endpoint"],
                api_version=request["api_version"], adapter=f"{provider}-direct/1",
                route=request.get("route"), condition=condition(request))


def setup_condition(record):
    """Catalog membership is receipt evidence. Only routing policy identifies a setup."""
    controls = record["condition"]
    if record.get("provider") == "openrouter":
        return {k: v for k, v in controls.items() if k != "allowed_routes"}
    return controls


def recorded_scope(record):
    fields = ("provider", "model", "route", "endpoint", "api_version", "adapter", "condition")
    return {k: record[k] for k in fields}


def setup_scope(record):
    """Match a request or a stored observation without changing its wire evidence."""
    return recorded_scope(record) | {"condition": setup_condition(record)}


def single_fallback(record):
    """Whether routing permits fallbacks but only one endpoint was available."""
    controls = record["condition"]
    return (record["provider"] == "openrouter" and controls["allow_fallbacks"]
            and len(controls["allowed_routes"]) == 1)


def group_scope(rows):
    """Keep the latest condition and every distinct routing path in chronological order."""
    last = rows[-1]
    result = recorded_scope(last)
    if last["provider"] == "openrouter":
        result["last_seen"] = last["observed_at"]
        paths = Counter((r["route"], tuple(r["condition"]["allowed_routes"]), r["served_route"]) for r in rows)
        result["routing"] = [
            dict(preferred_route=preferred, allowed_routes=list(pool), served_route=served, count=n)
            for (preferred, pool, served), n in paths.items()
        ]
    return result


def _echoed(value, texts):
    message = " ".join(value.split()).casefold()
    width = 30
    for text in texts:
        if not isinstance(text, str) or not text:
            continue
        original = " ".join(text.split()).casefold()
        if text in value or (original and original in message):
            return True
        shorter, longer = sorted((message, original), key=len)
        if len(shorter) >= width:
            spans = {shorter[i:i + width] for i in range(len(shorter) - width + 1)}
            if any(longer[i:i + width] in spans for i in range(len(longer) - width + 1)):
                return True
    return False


_ERROR_CODES = {*POLICY_CODES, "unsupported_parameter", "unsupported_value", "invalid_request_error",
                "rate_limit_exceeded", "insufficient_quota", "context_length_exceeded"}
_ERROR_TYPES = {*POLICY_CODES, "invalid_request_error", "permission_error", "authentication_error",
                "rate_limit_error", "api_error", "overloaded_error", "INVALID_ARGUMENT", "PERMISSION_DENIED",
                "RESOURCE_EXHAUSTED", "UNAVAILABLE"}


def _error_fields(code, category):
    """Even code and type can contain arbitrary provider text. Keep only recognized identifiers."""
    # gRPC status codes, HTTP errors and the Mistral invalid request code.
    numeric = type(code) is int and (0 <= code <= 16 or 400 <= code <= 599 or code == 3051)
    return dict(code=code if numeric or code in _ERROR_CODES else None,
                type=category if category in _ERROR_TYPES else None)


def without_diagnostics(row):
    """Project legacy errors without mutating the saved receipt."""
    error = row["error"]
    if error is None:
        return row
    fields = _error_fields(error["code"], error["type"])
    if error.get("gateway_wide") is True:
        fields["gateway_wide"] = True
    return row | {"error": fields}


def received(study_id, job, attempt, observed, outcome, accounting, cost):
    from ..execution.rejections import gateway_rejection, rejected_control

    sdk = observed.get("sdk_receipt") or {}
    if observed["delivery"] != "received" or sdk.get("transport_mode") != "direct":
        return None
    request = job.cell.request
    metadata = scope(request)
    metadata["adapter"] = sdk.get("adapter") or attempt["adapter"]
    provider = request["provider"]
    body = observed["body"] if isinstance(observed["body"], dict) else {}
    status = outcome["status"]
    is_error = status == "received_error"
    if provider == "openrouter":
        route = serving_evidence(request, body, sdk.get("returned_upstream"), failed=is_error)
        served, upstream = route["served_tag"], route["served_provider"]
    else:
        served, upstream = sdk.get("endpoint") or request["endpoint"], provider
    counts = accounting.get("token_counts") or {}
    control = rejected_control(request, outcome, body, receipt=observed) if is_error else None
    error = None
    if is_error:
        fields = reported_error_fields(provider, body, sdk)
        error = _error_fields(fields["provider_error_code"], fields["provider_error_type"])
        # With one possible upstream, the control alone proves nothing about a larger pool.
        if control and single_fallback(metadata) and gateway_rejection(body, observed, outcome):
            error["gateway_wide"] = True
    # A received error without a verified control carries no capability decision.
    result = "accepted" if status == "answered" else "rejected" if control else status
    return dict(
        version=1, kind="api", **metadata, study_id=study_id, campaign=job.cell.admission.run_id,
        receipt=attempt["attempt_id"], observed_at=timestamp(attempt["observed_at"]),
        served_route=served, served_provider=upstream, imports=[],
        outcome=result, control=control,
        error=error,
        usage={key: counts.get(key) for key in ("input", "output", "reasoning")},
        cost_usd=cost, cost_kind=accounting.get("kind"),
    )


def received_view(row):
    """Keep private measurements and non-responses out of the v1 API exchange."""
    row = without_diagnostics(row)
    if row["version"] == 1:
        return row
    if row["outcome"] is None:
        return None
    return {key: value for key, value in row.items() if key != "attempt"} | {"version": 1}


def _identifier(value, request, outcome):
    if not isinstance(value, str) or not re.fullmatch(r"[\w./:+@-]+", value):
        return None
    texts = (request.get("prompt"), request.get("system_prompt"), outcome.get("answer"))
    return None if _echoed(value, texts) else value


def _serving_model(request, observed, outcome):
    if observed["delivery"] != "received" or outcome["status"] == "received_error":
        return None, None
    body = obj(observed.get("body"))
    metadata = response_metadata(request["provider"], body)
    model = metadata.get("returned_model")
    if request["provider"] == "openrouter":
        models = {e["model"] for e in gateway_endpoints(body) if isinstance(e.get("model"), str)}
        if models:
            model = models.pop() if len(models) == 1 else None
    return (_identifier(model, request, outcome),
            _identifier(metadata.get("returned_model_version"), request, outcome))


def attempt_observation(study_id, job, attempt, observed, outcome, accounting, cost, *,
                        mode, exposure, pricing_revision):
    """Project a marked attempt from its journal evidence, including recovery without an SDK receipt."""
    from ..planning.planner import digest

    if mode != "direct" or attempt["state"] == "prepared" or attempt["dispatched_at"] is None:
        return None
    sdk = observed.get("sdk_receipt") or {}
    if sdk.get("transport_mode", mode) != "direct" or accounting.get("kind") == "fixture":
        return None
    request, admission = job.cell.request, job.cell.admission
    row = received(study_id, job, attempt, observed, outcome, accounting, cost)
    if row is None:
        # A marker without a confirmed direct response is useful for reliability
        # only. Never present the requested route as the one that served it.
        row = dict(kind="api", **scope(request), study_id=study_id, campaign=admission.run_id,
                   receipt=attempt["attempt_id"], observed_at=timestamp(attempt["dispatched_at"]),
                   served_route=None, served_provider=None, imports=[], outcome=None, control=None,
                   error=None, usage=dict(input=None, output=None, reasoning=None),
                   cost_usd=cost, cost_kind=accounting.get("kind"))
        row["adapter"] = attempt["adapter"]
    model, version = _serving_model(request, observed, outcome)
    prompt, system = request["prompt"], request.get("system_prompt")
    tokens, search = measurements(request, observed, outcome, accounting)
    started = attempt["transport_started_at"]
    ordinal = attempt["ordinal"]
    previous = attempt["resend_of_attempt_id"]
    if ordinal > 1 and attempt["reason"] == "retry":
        previous = digest("attempt", {"job_id": attempt["job_id"], "ordinal": ordinal - 1})
    charge_kind = {"reported": "provider_reported", "calculated": "calculated"}.get(row["cost_kind"], "unpriced")
    details = dict(
        job_id=attempt["job_id"], ordinal=ordinal, reason=attempt["reason"], previous_attempt_id=previous,
        active_revision=attempt["active_revision"], pricing_revision=pricing_revision,
        dispatched_at=timestamp(attempt["dispatched_at"]),
        transport_started_at=timestamp(started) if started is not None else None,
        latency_seconds=attempt["latency_seconds"], wait_seconds=attempt["wait_seconds"],
        delivery=observed["delivery"], outcome=outcome["status"], error_class=outcome.get("error_class"),
        language=admission.language, repetition_index=admission.coordinate.repetition_index,
        query_digest=digest("query-id", admission.coordinate.query_id),
        prompt_bytes=len(prompt.encode("utf-8")), system_bytes=len((system or "").encode("utf-8")),
        prompt_digest=digest("prompt-system", [prompt, system]),
        served_model=model, served_version=version,
        tokens=tokens, search=search, exposure=exposure, charge_kind=charge_kind,
        settled_usd=cost if exposure in ("settled", "uncharged") else None,
        known_subtotal_usd=accounting.get("known_subtotal_usd"),
    )
    return row | {"version": 2, "attempt": details}
