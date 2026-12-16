"""Rebuild capability evidence and token distributions without changing a saved campaign."""

from collections import defaultdict
from datetime import datetime, timezone
from math import ceil
import re
from statistics import median

from . import ledger
from .observations import canonical, scope
from ..evidence.provider_errors import unsupported_control
from ..model_metadata.rules import catalog, for_request


_SCOPE = ("provider", "model", "route", "endpoint", "api_version", "adapter", "condition")


def _instant(row):
    return datetime.fromisoformat(row["observed_at"]).astimezone(timezone.utc)


def _distribution(values):
    ordered = sorted(v for v in values if v is not None)
    if not ordered:
        return None
    return {"count": len(ordered), "median": median(ordered), "p90": ordered[ceil(len(ordered) * 0.9) - 1]}


def _legacy_control(row):
    """Older observations labelled every received error as rejected, even without a control."""
    provider, error = row["provider"], row["error"]
    # Only these direct validation errors identify a value in the saved reasoning controls.
    # A gateway error needs upstream evidence that the projection does not retain.
    if (provider, error["type"], error["code"]) not in {
        ("anthropic", "invalid_request_error", None),
        ("anthropic", "invalid_request_error", "invalid_request_error"),
        ("mistral", "invalid_request_error", 3051),
        ("xai", None, 3),  # gRPC INVALID_ARGUMENT
    }:
        return None
    return unsupported_control(provider, error["message"], row["condition"]["reasoning_controls"])


def _group(rows):
    rows.sort(key=_instant)
    first, last = rows[0], rows[-1]
    result = {key: last[key] for key in _SCOPE}
    accepted = [r for r in rows if r["outcome"] == "accepted"]
    rejected = [r for r in rows if r["outcome"] == "rejected" and r["control"]]
    # An overload, a policy refusal or a generic error says nothing about parameter support.
    decisive = next((r for r in reversed(rows) if r["outcome"] == "accepted" or r["control"]), None)
    result.update(first_seen=first["observed_at"], last_seen=last["observed_at"], count=len(rows),
                  accepted=len(accepted), rejected=len(rejected), imported=sum(bool(r["imports"]) for r in rows),
                  latest=None, tokens=None)
    if decisive:
        result["latest"] = {k: decisive[k] for k in ("observed_at", "study_id", "campaign", "receipt",
                                                    "outcome", "control", "error")}
        # A citation names one campaign and one control, even when the history spans several.
        result["latest"]["evidence_count"] = sum(
            r["campaign"] == decisive["campaign"] and r["control"] == decisive["control"]
            for r in (rejected if decisive["control"] else accepted))
    sampled = [r for r in accepted if r["usage"]["output"] is not None]
    if sampled:
        result["tokens"] = dict(
            output=_distribution(r["usage"]["output"] for r in sampled),
            reasoning=_distribution(r["usage"]["reasoning"] for r in sampled),
            observed_at=sampled[-1]["observed_at"],
        )
    return result


def rebuild(rows):
    groups = defaultdict(list)
    for row in rows:
        if row["kind"] != "api":
            continue
        if row["outcome"] == "rejected" and not row["control"]:
            row = row | {"control": _legacy_control(row)}
        key = {name: row[name] for name in _SCOPE}
        if row["provider"] == "openrouter" and row["outcome"] == "accepted":
            # Do not credit an alternate's answer to the preferred upstream.
            if row["served_route"]:
                key["route"] = row["served_route"]
            elif len(row["condition"]["allowed_routes"]) > 1:
                key["route"] = None
        groups[canonical(key)].append(row | {"route": key["route"]})
    return {key: _group(group) for key, group in groups.items()}


def load_history():
    try:
        return rebuild(ledger.read()), None
    except (ValueError, OSError, KeyError, TypeError, OverflowError):
        return {}, "Shared observations could not be read. Planning without learned evidence."


def lookup(history, request):
    if history:
        return history.get(canonical(scope(request)))
    return None


def capability_groups(requests, history):
    """Report what past runs established independently of rules and dispatch decisions."""
    observed = {(g["provider"], g["model"]) for g in history.values()}
    models = {}
    for request in requests:
        key = request["provider"], request["model"]
        model = models.setdefault(key, dict(provider=key[0], model=key[1], cells=0, answered_cells=0,
                                            rejected_cells=0, rejections={}))
        model["cells"] += 1
        condition_key = canonical(scope(request)) if history else None
        facts = history.get(condition_key)
        if not facts or not (event := facts["latest"]):
            continue
        if event["outcome"] == "accepted":
            model["answered_cells"] += 1
        else:
            model["rejected_cells"] += 1
            evidence = model["rejections"].setdefault(condition_key, dict(
                route=facts["route"], condition=facts["condition"], control=event["control"],
                receipt=event["receipt"], cells=0))
            evidence["cells"] += 1

    groups = {name: dict(model_count=0, models=[])
              for name in ("answered", "unsupported", "partly_tested", "not_tested")}
    for key, model in models.items():
        model["rejections"] = list(model["rejections"].values())
        if model["rejected_cells"]:
            name = "unsupported"
        elif model["answered_cells"] == model["cells"]:
            name = "answered"
        else:
            name = "partly_tested" if key in observed else "not_tested"
        groups[name]["model_count"] += 1
        groups[name]["models"].append(model)
    groups["unsupported"]["rejected_cells"] = sum(m["rejected_cells"] for m in groups["unsupported"]["models"])
    return groups


def apply_evidence(request, capability, history):
    if (not history or not request.get("wire") or request.get("model_rules")
            or request.get("capability_source", {}).get("source_kind") == "study TOML"):
        return request, capability
    facts = lookup(history, request)
    if not facts or not (event := facts["latest"]):
        return request, capability
    accepted = event["outcome"] == "accepted"
    count = event["evidence_count"]
    label = "answer" if accepted else "rejection"
    source = dict(source_kind="learned", date=event["observed_at"][:10],
                  source=f"{event['study_id']} / {event['campaign'][:8]}, {count} {label}{'' if count == 1 else 's'}",
                  campaign=event["campaign"], study_id=event["study_id"], receipt=event["receipt"],
                  evidence_count=count, outcome=event["outcome"])
    if not accepted:
        source["control"] = event["control"]
    reason = ("Matching request accepted" if accepted else
              f"Provider previously rejected {event['control']}. Will attempt this condition")
    return request | {"capability_source": source, "capability_reason": reason}, "supported" if accepted else "unverified"


def prediction_source(request, history=None):
    source = request.get("capability_source")
    if source:
        # Keep a prior study's error text in the report, outside the new campaign's request.
        if source.get("outcome") == "rejected":
            facts = lookup(history, request)
            event = facts and facts["latest"]
            if event and event["receipt"] == source["receipt"] and event["control"]:
                return source | dict(control=event["control"], provider_message=event["error"]["message"])
        return source
    if override := request.get("model_rules"):
        return dict(source_kind="study TOML", source=override.get("source"), date=override.get("date"))
    if endpoint := request.get("gateway_endpoint"):
        return dict(source_kind="OpenRouter snapshot", source=endpoint["source"], date=endpoint["retrieved_at"][:10])
    rules = catalog()["providers"].get(request["provider"], {})
    if any(re.match(row["pattern"], request["model"]) for row in rules.get("models", [])):
        advice = for_request(request)
        return dict(source_kind="rules", source=advice["source"], date=advice["date"])
    return dict(source_kind="no evidence", source=None, date=None)


def prediction_label(source):
    kind = source["source_kind"]
    if kind == "no evidence":
        return "no evidence: will attempt"
    date = source.get("date")
    when = datetime.fromisoformat(date).strftime("%d %b").lstrip("0") if date else ""
    label = "baseline rules" if kind == "rules" else kind
    if kind == "learned":
        return f"learned {when} ({source['source']})"
    return f"{label} {when}".rstrip()


def token_label(tokens):
    n = tokens["output"]["count"]
    date = _instant(tokens).strftime("%d %b").lstrip("0")
    return f"based on {n} past {'answer' if n == 1 else 'answers'}, {date}"
