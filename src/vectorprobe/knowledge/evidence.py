"""Rebuild capability evidence and token distributions without changing a saved campaign."""

from collections import defaultdict
from datetime import datetime, timezone
from math import ceil
import re
from statistics import median

from . import ledger
from .observations import canonical, scope
from ..model_metadata.rules import catalog, for_request


_SCOPE = ("provider", "model", "route", "endpoint", "api_version", "adapter", "condition")


def _instant(row):
    return datetime.fromisoformat(row["observed_at"]).astimezone(timezone.utc)


def _distribution(values):
    ordered = sorted(v for v in values if v is not None)
    if not ordered:
        return None
    return {"count": len(ordered), "median": median(ordered), "p90": ordered[ceil(len(ordered) * 0.9) - 1]}


def _group(rows):
    rows.sort(key=_instant)
    first, last = rows[0], rows[-1]
    result = {key: last[key] for key in _SCOPE}
    accepted = [r for r in rows if r["outcome"] == "accepted"]
    rejected = [r for r in rows if r["outcome"] == "rejected"]
    # An overload, a policy refusal or a generic error says nothing about parameter support.
    decisive = next((r for r in reversed(rows) if r["outcome"] == "accepted" or r["control"]), None)
    result.update(first_seen=first["observed_at"], last_seen=last["observed_at"], count=len(rows),
                  accepted=len(accepted), rejected=len(rejected), imported=sum(bool(r["imports"]) for r in rows),
                  latest=None, tokens=None)
    if decisive:
        result["latest"] = {k: decisive[k] for k in ("observed_at", "study_id", "campaign", "receipt",
                                                    "outcome", "control", "error")}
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


def apply_evidence(request, capability, history):
    if (not history or not request.get("wire") or request.get("model_rules")
            or request.get("capability_source", {}).get("source_kind") == "study TOML"):
        return request, capability
    facts = lookup(history, request)
    if not facts or not (event := facts["latest"]):
        return request, capability
    accepted = event["outcome"] == "accepted"
    count = facts["accepted"] if accepted else facts["rejected"]
    label = "answer" if accepted else "rejection"
    source = dict(source_kind="learned", date=event["observed_at"][:10],
                  source=f"{event['study_id']} / {event['campaign'][:8]}, {count} {label}{'' if count == 1 else 's'}",
                  campaign=event["campaign"], study_id=event["study_id"], receipt=event["receipt"],
                  evidence_count=count, outcome=event["outcome"])
    reason = ("Matching request accepted" if accepted else
              f"Provider previously rejected {event['control']}. Will attempt this condition")
    return request | {"capability_source": source, "capability_reason": reason}, "supported" if accepted else "unverified"


def prediction_source(request):
    source = request.get("capability_source")
    if source:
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
