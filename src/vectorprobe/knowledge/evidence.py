"""Rebuild capability evidence and token distributions without changing a saved campaign."""

from collections import defaultdict
from datetime import datetime, timezone
from hashlib import sha256
from math import ceil
import re
from statistics import median

from . import ledger
from .observations import canonical, group_scope, recorded_scope, scope, setup_scope, single_fallback
from ..execution.rejections import rejection_diagnostic
from ..model_metadata.rules import catalog, for_request


def _request_key(request):
    return canonical(setup_scope(scope(request)))


def _instant(row):
    return datetime.fromisoformat(row["observed_at"]).astimezone(timezone.utc)


def _distribution(values):
    ordered = sorted(v for v in values if v is not None)
    if not ordered:
        return None
    return {"count": len(ordered), "median": median(ordered), "p90": ordered[ceil(len(ordered) * 0.9) - 1]}


def _group(rows):
    first, last = rows[0], rows[-1]
    result = group_scope(rows)
    result.update(_attribution(last))
    accepted = [r for r in rows if r["outcome"] == "accepted"]
    # Legacy errors without a field lack transport and parameter evidence.
    # Only a matching campaign receipt can supply that decision.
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


def _attribution(row):
    if row["provider"] == "openrouter" and row["outcome"] == "accepted":
        # Do not credit an alternate's answer to the preferred upstream.
        if row["served_route"]:
            return {"route": row["served_route"]}
        condition = row["condition"]
        if row["route"] and (condition["allow_fallbacks"] or len(condition["allowed_routes"]) > 1):
            # An untagged pool answer cannot prove a route, even in a one-member snapshot.
            return {"route": None, "preferred_route": row["route"]}
    return {}


def _observed_scope(row):
    return setup_scope(row) | _attribution(row)


def _restricted_endpoint(row):
    if row["control"] and single_fallback(row) and not row["error"].get("gateway_wide"):
        return row["condition"]["allowed_routes"][0]
    return None


def _pool_views(rows):
    """Filter before choosing the last decision, preserving ledger order for equal timestamps."""
    scoped = [(row, _restricted_endpoint(row)) for row in rows]
    endpoints = {tag for _, tag in scoped if tag is not None}
    if not endpoints:
        return None
    shared = [row for row, tag in scoped if tag is None]
    singles = {tag: _group([row for row, limit in scoped if limit is None or limit == tag])
               for tag in endpoints}
    return dict(shared=_group(shared) if shared else None, singles=singles)


def _pool_view(views, routes):
    if len(routes) == 1 and routes[0] in views["singles"]:
        return views["singles"][routes[0]]
    return views["shared"]


def rebuild(rows, *, for_display=False):
    """Summarize each setup once. Planning also needs decisions for other allowed pools."""
    groups = defaultdict(list)
    for row in rows:
        if row["kind"] != "api" or row["outcome"] is None:
            continue
        groups[canonical(_observed_scope(row))].append(row)
    history = {}
    for key, group in groups.items():
        group.sort(key=_instant)
        facts = _group(group)
        if facts["provider"] == "openrouter" and facts["rejected"] and (views := _pool_views(group)):
            # The overview counts every receipt but reports support for the latest recorded pool.
            facts["latest"] = _pool_view(views, facts["condition"]["allowed_routes"])["latest"]
            if not for_display:
                facts["pool_views"] = views
        history[key] = facts
    return history


def load_history():
    try:
        return rebuild(ledger.read()), None
    except (ValueError, OSError, KeyError, TypeError, OverflowError):
        return {}, "Shared observations could not be read. Planning without learned evidence."


def forecast_history(requests, cutoff):
    """Use one immutable evidence cutoff for cost, usage and duration."""
    try:
        keys = {_request_key(request) for request in requests}
        local = [row for row in (ledger.read_local() if keys else ())
                 if row["kind"] == "api" and _instant(row) <= cutoff]
        answers = [row for row in local if row["outcome"] == "accepted"]
        rows = [row for row in answers if row["usage"]["output"] is not None
                and canonical(_observed_scope(row)) in keys]
        history = rebuild(rows)
        # Fingerprint the original routing evidence even when different pools match.
        samples = sorted(canonical([recorded_scope(row) | _attribution(row), row["campaign"], row["receipt"],
                                    row["observed_at"], row["usage"]]) for row in rows)
        digest = sha256(canonical(samples).encode("utf-8")).hexdigest()
    except (ValueError, OSError, KeyError, TypeError, OverflowError):
        return {}, dict(count=0, digest=None, available=False), []
    return history, dict(count=len(rows), digest=digest, available=True), [r for r in local if r["version"] == 2]


def lookup(history, request):
    facts = history.get(_request_key(request)) if history else None
    if facts and "pool_views" in facts:
        return _pool_view(facts["pool_views"], scope(request)["condition"]["allowed_routes"])
    return facts


def capability_groups(requests, history):
    """Report what past runs established independently of rules and dispatch decisions."""
    observed = {(g["provider"], g["model"]) for g in history.values()}
    models = {}
    for request in requests:
        key = request["provider"], request["model"]
        model = models.setdefault(key, dict(provider=key[0], model=key[1], cells=0, answered_cells=0,
                                            rejected_cells=0, rejections={}))
        model["cells"] += 1
        facts = lookup(history, request)
        if not facts or not (event := facts["latest"]):
            continue
        if event["outcome"] == "accepted":
            model["answered_cells"] += 1
        else:
            model["rejected_cells"] += 1
            condition_key = _request_key(request), event["receipt"]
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


def prediction_source(request):
    source = request.get("capability_source")
    if source:
        if source.get("outcome") == "rejected" and source.get("control"):
            return source | dict(diagnostic=rejection_diagnostic(request, source["control"]))
        return source
    if override := request.get("model_rules"):
        return dict(source_kind="study TOML", source=override.get("source"), date=override.get("date"))
    if endpoint := request.get("gateway_endpoint"):
        return dict(source_kind="OpenRouter snapshot", source=endpoint["source"], date=endpoint["retrieved_at"][:10])
    rules = catalog()["providers"].get(request["provider"], {})
    if any(re.match(row["pattern"], request["model"]) for row in rules.get("models", [])):
        # A later rule can apply to just one arm. Prefer the source frozen for this request.
        advice = request.get("reasoning") or {}
        if not advice.get("source"):
            advice = for_request(request)
        return dict(source_kind="rules", source=advice["source"], date=advice["date"])
    return dict(source_kind="no evidence", source=None, date=None)


def token_label(tokens):
    n = tokens["output"]["count"]
    date = _instant(tokens).strftime("%d %b").lstrip("0")
    return f"based on {n} past {'answer' if n == 1 else 'answers'}, {date}"
