"""Build the offline comparison, pricing assumptions and exposure for a CLI invocation."""

from collections import Counter, defaultdict
from decimal import Decimal

from .execution.journal import encode
from .accounting.pricing import money, quote, snapshot, total_usd, usd
from .planning.conditions import UNAVAILABLE, describe_condition
from .knowledge.evidence import capability_groups, lookup, prediction_source
from .knowledge.observations import condition


def balance_record(current):
    return dict(settled_usd=usd(current.settled), known_subtotal_usd=usd(current.known_subtotal),
                outstanding_bounded_usd=usd(current.reserved), outstanding_unbounded=current.unknown)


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


def _sum_known(values):
    values = list(values)
    return None if None in values else sum(values)


def _amount(values):
    values = list(values)
    return None if None in values else usd(total_usd(values))


def _group(key, quotes):
    reason, provider, model, route, search, reasoning, profile = key
    return dict(
        reason=reason, provider=provider, model=model, route=route, web_search=search,
        reasoning=reasoning, location=profile, calls=len(quotes),
        expected_input=sum(q.expected_input for q in quotes),
        expected_output=sum(q.expected_output for q in quotes),
        max_outputs=sorted({q.max_output for q in quotes if q.max_output is not None}),
        expected_searches=sum(q.expected_searches for q in quotes),
        expected_tool_usd=_amount(q.expected_tool_usd for q in quotes),
        search_engines=sorted({q.assumed_search_engine for q in quotes if q.assumed_search_engine}),
        search_assumptions=list(dict.fromkeys(q.search_basis for q in quotes if q.search_basis)),
        expected_non_reasoning=_sum_known(q.expected_non_reasoning for q in quotes),
        expected_reasoning=_sum_known(q.expected_reasoning for q in quotes),
        non_reasoning_usd=_amount(q.non_reasoning_usd for q in quotes),
        reasoning_usd=_amount(q.reasoning_usd for q in quotes),
        output_assumptions=list(dict.fromkeys(q.output_basis for q in quotes)),
        learned_tokens=list({encode(q.learned_tokens): q.learned_tokens for q in quotes if q.learned_tokens}.values()),
        known_subtotal_usd=_amount(q.subtotal for q in quotes),
        upper_usd=_amount(q.bound for q in quotes),
        missing=sorted({msg for q in quotes for msg in q.missing}),
        limits=sorted({msg for q in quotes for msg in q.limits}),
    )


def _costs(items, mode, budget, balance, history=None):
    groups = defaultdict(list)
    quotes, additional = [], []
    for reason, request, prices in items:
        profile = (request.get("search_location") or {}).get("profile")
        key = (reason, request["provider"], request["model"], request.get("route"), request["web_search"],
               request.get("reasoning", {}).get("requested", "provider_default"), profile)
        learned = lookup(history, request)
        estimate = quote(request, prices, learned_tokens=learned["tokens"] if learned else None)
        groups[key].append(estimate)
        quotes.append(estimate)
        if not reason.startswith("prepared "):
            additional.append(estimate.bound)

    incomplete = sum(bool(q.missing) for q in quotes)
    subtotal = _amount(q.subtotal for q in quotes)
    blocked = None
    cap = budget.get("max_usd")
    if mode == "direct" and cap is not None:
        available = total_usd((Decimal(cap), balance.settled.copy_negate(), balance.reserved.copy_negate()))
        # A prepared attempt already holds a reservation. Do not count it twice.
        blocked = sum(bool(balance.unknown) or upper is None or upper > available for upper in additional)
    return dict(calls=len(quotes), estimated_usd=None if incomplete else subtotal, known_subtotal_usd=subtotal,
                incomplete_calls=incomplete, unbounded_calls=sum(q.bound is None for q in quotes),
                upper_usd=_amount(q.bound for q in quotes),
                bounded_usd=_amount(q.bound for q in quotes if q.bound is not None),
                prepared_calls=len(quotes) - len(additional), additional_upper_usd=_amount(additional),
                individually_blocked=blocked, groups=[_group(key, group) for key, group in groups.items()])


def _pricing(data, budget, balance, items, rates, *, upgrades=(), history=None):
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
                selected=_costs(items, data["transport"], budget, balance, history),
                later_resume=_costs(upgrades, data["transport"], budget, balance, history) if upgrades else None)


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
    """Show the same learned estimates as estimate without changing the saved run report."""
    preview = data | {"capability_groups": _past_runs(plan, _proposed(plan, view))}
    if plan.history:
        items = (("new", c.request, snapshot(view.budget["catalog"], c.request))
                 for c in view.additions if view.dispatchable(c))
        selected = _costs(items, view.transport, view.budget, view.balance, plan.history)
        preview["pricing"] = data["pricing"] | {"selected": selected}
    return preview


def proposal_report(command, plan, view):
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
        def priced(cells):
            for cell in cells:
                if view.dispatchable(cell):
                    yield cell.request, snapshot(view.budget["catalog"], cell.request)

        items = [("new", *pair) for pair in priced(view.additions)]
        upgrades = [("upgrade", *pair) for pair in priced(view.upgrades)]
        data["pricing"] = _pricing(data, view.budget, view.balance, items, priced(view.cells), upgrades=upgrades,
                                   history=plan.history if command == "estimate" else None)
        data["pricing"]["previous_cap_usd"] = view.previous_cap
    return data


def resume_report(campaign, counts, resend, outstanding, items, budget, balance):
    manifest = campaign.manifest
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
    data["pricing"] = _pricing(data, budget, balance, items, ((req, prices) for _, req, prices in items))
    return data
