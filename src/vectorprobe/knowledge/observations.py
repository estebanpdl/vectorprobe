"""Build a small, text-free projection of received provider and manual evidence."""

from datetime import datetime, timezone
import json

from ..configuration.settings import GENERATION_KEYS, SEARCH_KEYS
from ..configuration.search_locations import FIELDS
from ..evidence.provider_errors import reported_error_fields
from ..evidence.route_evidence import serving_evidence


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


def _errors(request, body, sdk, outcome):
    fields = reported_error_fields(request["provider"], body, sdk)
    values = {k: fields[f"provider_error_{k}"] for k in ("code", "type", "message")}
    # Some services echo submitted content in an error. Leave such values in the local journal only.
    texts = [request.get(key) for key in ("prompt", "system_prompt")] + [outcome.get("answer")]
    for key, value in values.items():
        if isinstance(value, str) and _echoed(value, texts):
            values[key] = None
    return values


def received(study_id, job, attempt, observed, outcome, accounting, cost):
    from ..execution.rejections import rejected_control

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
    # Keep other errors distinct from older rejections with a missing control.
    # The projection omits the transport status and error.param needed to rule those out again.
    result = "accepted" if status == "answered" else "rejected" if control else status
    return dict(
        version=1, kind="api", **metadata, study_id=study_id, campaign=job.cell.admission.run_id,
        receipt=attempt["attempt_id"], observed_at=timestamp(attempt["observed_at"]),
        served_route=served, served_provider=upstream, imports=[],
        outcome=result, control=control,
        error=_errors(request, body, sdk, outcome) if is_error else None,
        usage={key: counts.get(key) for key in ("input", "output", "reasoning")},
        cost_usd=cost, cost_kind=accounting.get("kind"),
    )


def surface(study_id, run_id, revision):
    row = revision.record
    return dict(version=1, kind="surface", study_id=study_id, campaign=run_id,
                receipt=revision.revision_id, observed_at=row["observed_at"],
                provider=None, model=row.get("model_label") or None, surface=row["surface"],
                outcome=row["observer_outcome"], supersedes=row.get("supersedes") or None,
                condition={key: row.get(key) for key in ("ui_reasoning_shown", "ui_search_shown")}, imports=[])
