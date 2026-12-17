"""Estimate one dispatch per selected item and aggregate the same quotes for preflight."""

from collections import defaultdict
from decimal import Decimal

from .pricing import quote, total_usd, usd
from ..execution.journal import encode
from ..knowledge.evidence import lookup


def balance_record(current):
    return dict(settled_usd=usd(current.settled), known_subtotal_usd=usd(current.known_subtotal),
                outstanding_bounded_usd=usd(current.reserved), outstanding_unbounded=current.unknown)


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


def price_selection(items, mode, budget, balance, history=None):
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
                individually_blocked=blocked, groups=[_group(key, group) for key, group in groups.items()]), quotes
