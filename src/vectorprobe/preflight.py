"""Build the offline comparison, pricing assumptions and exposure for a CLI invocation."""

from collections import Counter, defaultdict
from datetime import datetime, timezone

from .execution.duration import predict
from .execution.forecasts import estimates
from .execution.journal import encode
from .accounting.estimates import balance_record, price_selection
from .accounting.pricing import money, snapshot
from .planning.conditions import UNAVAILABLE, describe_condition
from .knowledge.accuracy import previous_scores
from .knowledge.evidence import capability_groups, prediction_source
from .knowledge.observations import condition


def _zero_rates(request_prices):
    zero_rates = defaultdict(set)
    for request, prices in request_prices:
        entry = prices["entry"] or {}
        rates = entry.get("usd_per_million", {}) | {"search": entry.get("usd_per_search")}
        components = [name for name, value in rates.items() if money(value) == 0]
        if components:
            zero_rates[request["provider"], request["model"]].update(components)
    return [dict(provider=provider, model=model, components=sorted(names))
            for (provider, model), names in sorted(zero_rates.items())]


def _gateway_pools(requests):
    pools = {}
    for request in requests:
        if "gateway_pool" not in request:
            continue
        listing = request.get("gateway_endpoint") or {}
        pool = dict(model=request["model"], web_search=request["web_search"],
                    reasoning=request["reasoning"]["requested"],
                    location=(request.get("search_location") or {}).get("profile"),
                    preferred=request["route"], source=listing.get("source"), retrieved_at=listing.get("retrieved_at"),
                    candidates=request["gateway_candidates"], endpoints=request["gateway_pool"])
        pools.setdefault(encode(pool), pool)
    return list(pools.values())


def _pricing(data, budget, balance, items, rates, selected, *, upgrades=(), history=None):
    assumptions = [
        "Input uses UTF-8 bytes divided by four, rounded up, plus the model, route and search allowance. "
        "Without a measured allowance it adds 16 framing tokens and applicable tool overhead.",
        "Estimates use median output from matching answers when available. Otherwise output uses 64 tokens "
        "unless a dated scenario or lower output limit applies. Direct reservations "
        "use published model limits. Retrieved text and actual output can change costs.",
    ]
    if any(req["provider"] == "openrouter" and req["web_search"] for _, req, _ in items):
        assumptions.append("Gateway search assumes the standard engine policy on unpinned requests. "
                           "Overrides can change the fee. Exa assumes the configured result count or five by default.")
    return dict(catalog=budget["catalog"]["version"], cap_usd=budget.get("max_usd"),
                balance=balance_record(balance), zero_rates=_zero_rates(rates), assumptions=assumptions,
                selected=selected,
                later_resume=price_selection(upgrades, data["transport"], budget, balance, history)[0] if upgrades else None)


def _base(command, study_id, run_id, transport, requests):
    pools = _gateway_pools(requests)
    warnings = []
    if pools:
        warnings.append("OpenRouter estimates use preferred endpoints. A fallback may cost more. "
                        "Account data policies, guardrails and availability may narrow the pool.")
    return dict(version=1, command=command, study_id=study_id, run_id=run_id, transport=transport,
                gateway_pools=pools, warnings=warnings)


def group_issue(groups, request, language, status, reason, *, code=None, parameter=None, terminal=False,
                report_reason=None):
    """Use the same grouping for the proposed matrix and the campaign's saved outcomes."""
    item = dict(provider=request["provider"], model=request["model"], status=status, reason=report_reason or reason)
    if status in UNAVAILABLE or status in {"refused", "filtered", "received_error"}:
        condition, axes = describe_condition(request, language, status, reason, code=code, parameter=parameter)
        if status != "received_error" or terminal or axes:
            item.update(condition=condition, cause_axis=axes)
        if status in UNAVAILABLE:
            item["location"] = condition["location"]
        if status == "unverified" and (origin := request.get("capability_source")):
            item.update(origin)
    key = encode(item)
    group = groups.setdefault(key, item)
    group["count"] = group.get("count", 0) + 1
    return group


def groups_by_cause(unavailable):
    """Roll up skipped cells and keep predictions from different sources distinct."""
    groups = {}
    for item in unavailable:
        cause = {axis: item["condition"][axis] for axis in item["cause_axis"]}
        identity = dict(provider=item["provider"], model=item["model"], status=item["status"], cause=cause)
        if "source_kind" in item:
            identity.update(source_kind=item["source_kind"], source=item["source"], date=item["date"])
        # Without an identified setting, only identical diagnostics establish a match.
        key = encode(identity), None if cause else item["reason"]
        group = groups.setdefault(key, dict(**identity, reasons=[], count=0))
        group["count"] += item["count"]
        if item["reason"] not in group["reasons"]:
            group["reasons"].append(item["reason"])
    # Keep study order for equally large groups within each status.
    return sorted(groups.values(), key=lambda g: (g["status"] == "unverified", -g["count"]))


def _proposed(plan, view):
    coordinates = {c.admission.coordinate for c in plan.cells}
    return [c for c in view.cells if c.admission.coordinate in coordinates]


def _past_runs(plan, proposed):
    if plan.knowledge_warning:
        return None
    return capability_groups((c.request for c in proposed if c.dispatchable), plan.history)


def run_preview(data, plan, view):
    """Add capability labels for the terminal without repricing the invocation."""
    return data | {"capability_groups": _past_runs(plan, _proposed(plan, view))}


def _preview(data, preview, cutoff):
    data["history_preview"] = preview
    data.update(previous_scores(data, cutoff))
    if not preview["history_available"] and not any(
            warning.startswith("Shared observations") for warning in data["warnings"]):
        data["warnings"].append("Shared observations could not be read. Forecasting without learned evidence.")


def _proposal_prices(data, plan, view, forecast):
    def priced(cells):
        for cell in cells:
            if view.dispatchable(cell):
                yield cell.request, snapshot(view.budget["catalog"], cell.request)

    if forecast:
        items, selected, preview = forecast.items, forecast.selected, forecast.history_preview
        cutoff = forecast.cutoff
        duration = forecast.duration
    else:
        cells = [cell for cell in view.additions if view.dispatchable(cell)]
        items = [("new", c.request, snapshot(view.budget["catalog"], c.request)) for c in cells]
        identities = [(c.admission.job_id, c.admission.language) for c in cells]
        cutoff = datetime.now(timezone.utc)
        selected, quotes, _, preview, rows = estimates(items, identities, data["transport"],
                                                       view.budget, view.balance, cutoff)
        duration = predict(items, identities, quotes, rows, cutoff.timestamp(), view.balance,
                           proposal=(plan.study, view))
    data["duration_estimate"] = duration.report

    upgrades = [("upgrade", *pair) for pair in priced(view.upgrades)]
    data["pricing"] = _pricing(data, view.budget, view.balance, items, priced(view.cells), selected,
                               upgrades=upgrades, history=plan.history)
    data["pricing"]["previous_cap_usd"] = view.previous_cap
    _preview(data, preview, cutoff)


def proposal_report(command, plan, view, *, forecast=None):
    study = plan.study
    proposed = _proposed(plan, view)
    data = _base(command, study.id, plan.run_id, view.transport, (c.request for c in proposed))
    if plan.knowledge_warning:
        data["warnings"].append(plan.knowledge_warning)
    predictions = {}
    coverage = Counter()
    new_ids = {c.admission.job_id for c in view.additions}
    existing = Counter(c.request["web_search"] for c in view.cells if c.admission.job_id not in new_ids)
    locations, unavailable, unconfirmed = Counter(), {}, {}
    for cell in proposed:
        rejection = view.rejections.reason(cell)
        status = "unsupported" if rejection else cell.admission.capability
        coverage[status] += 1
        if not rejection and cell.dispatchable:
            request = cell.request
            item = dict(provider=request["provider"], model=request["model"], route=request.get("route"),
                        condition=condition(request), status=status, **prediction_source(request))
            group = predictions.setdefault(encode(item), item)
            group["count"] = group.get("count", 0) + 1
        profile = (cell.request.get("search_location") or {}).get("profile")
        if study.search_location is not None:
            locations[(profile or "none") if cell.request["web_search"] else None, status] += 1
        if status != "supported":
            reason = rejection or cell.request.get("capability_reason") or "No offline mapping"
            groups = unconfirmed if status == "unverified" and cell.dispatchable else unavailable
            group_issue(groups, cell.request, cell.admission.language, status, reason)
    data.update(
        matrix=dict(cells=len(plan.cells), queries=len(study.queries), models=len(study.targets),
                    search_conditions=len(study.search), repetitions=study.repetitions,
                    reasoning_conditions=len(study.reasoning)),
        comparison=dict(matched=view.comparison.matched, kept=view.comparison.kept, new=len(view.additions),
                        upgrades=len(view.upgrades), existing_search_off=existing[False], existing_search_on=existing[True]),
        capabilities={s: coverage[s] for s in ("supported", "unsupported", "unverified", "skipped")
                      if s != "skipped" or coverage[s]},
        locations=[dict(profile=p, status=s, count=n) for (p, s), n in locations.items()],
        predictions=list(predictions.values()), unavailable=list(unavailable.values()),
        unconfirmed=list(unconfirmed.values()),
        groups_by_cause=groups_by_cause(unavailable.values()),
        eligible_calls=sum(view.dispatchable(c) for c in view.additions),
        unverified_calls=sum(c.admission.capability == "unverified" and view.dispatchable(c) for c in view.additions),
    )
    if command in ("validate", "estimate"):
        data["capability_groups"] = _past_runs(plan, proposed)
    if command != "validate":
        _proposal_prices(data, plan, view, forecast)
    elif data["eligible_calls"]:
        try:
            _proposal_prices(data, plan, view, forecast)
        except (ArithmeticError, LookupError, OSError, RuntimeError, TypeError, ValueError):
            data["warnings"].append("Offline pricing unavailable. The study passed validation.")
    return data


def resume_report(campaign, counts, resend, outstanding, forecast):
    manifest = campaign.manifest
    items = forecast.items
    data = _base("resume", manifest["study_id"], manifest["run_id"], manifest["transport_mode"],
                 (req for _, req, _ in items))
    selected = (counts["resend_outcome_unknown"] + counts["resend_received_error"] if resend else 0)
    selected += counts["retry_unsupported"]
    if counts["retry_unsupported"]:
        data["retry_unsupported"] = counts["retry_unsupported"]
    data.update(revision=campaign.revision, eligible_calls=len(items), outstanding=outstanding,
                replacements=dict(outcome_unknown=counts["resend_outcome_unknown"],
                                  transient_received_error=counts["resend_received_error"], selected=selected))
    if selected:
        data["warnings"].append("A replacement can duplicate an earlier dispatch. Both attempts remain in attempts.jsonl.")
    data["pricing"] = _pricing(data, manifest["policy"]["budget"], forecast.balance, items,
                               ((req, prices) for _, req, prices in items), forecast.selected)
    data["duration_estimate"] = forecast.duration.report
    _preview(data, forecast.history_preview, forecast.cutoff)
    return data
