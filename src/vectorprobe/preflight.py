"""Print the assumptions and incremental exposure of an invocation before dispatch."""

from collections import defaultdict
from decimal import Decimal

from .execution.journal import encode
from .accounting.pricing import money, quote, snapshot, total_usd, usd


def _display(amount):
    return "unbounded" if amount is None else usd(amount)


def format_balance(balance):
    return (f"settled USD {usd(balance.settled)} | known subtotal USD {usd(balance.known_subtotal)}"
            f" | outstanding bounded USD {usd(balance.reserved)} | outstanding unbounded {balance.unknown}")


def show_budget(budget, balance):
    cap = budget.get("max_usd")
    print(f"Catalog {budget['catalog']['version']} | cap USD {cap if cap is not None else 'unlimited'}"
          f" | {format_balance(balance)}")


def show_fixture_spend(mode):
    if mode == "fake":
        print("Fixture provider spend USD 0. Each attempt reserves USD 0. The estimates use direct API list prices.")


def show_zero_rates(request_prices):
    zero_rates = defaultdict(set)
    for request, prices in request_prices:
        entry = prices["entry"] or {}
        rates = entry.get("usd_per_million", {}) | {"search": entry.get("usd_per_search")}
        components = [name for name, value in rates.items() if money(value) == 0]
        if components:
            zero_rates[request["provider"], request["model"]].update(components)
    for (provider, model), names in sorted(zero_rates.items()):
        print(f"{provider}/{model} configured zero rate: {', '.join(sorted(names))}")


def show_gateway_pools(requests):
    seen = set()
    for request in requests:
        if "gateway_pool" not in request:
            continue
        model = request["model"]
        reasoning = request["reasoning"]["requested"]
        profile = (request.get("search_location") or {}).get("profile")
        key = (model, request["web_search"], reasoning, profile, request["route"],
               encode(request["gateway_pool"]), encode(request["gateway_candidates"]))
        if key in seen:
            continue
        seen.add(key)
        facts = {e["tag"]: e for e in request["gateway_pool"]}
        listing = request.get("gateway_endpoint") or {}
        label = f" location={profile}" if profile is not None else ""
        print(f"OpenRouter {model} | preferred {request['route']} | search={request['web_search']} reasoning={reasoning}{label}")
        print("  Estimate uses the preferred endpoint. A fallback may cost more."
              " Account data policies, guardrails and availability may narrow this pool.")
        print(f"  Listing {listing.get('source', 'unknown')} | {listing.get('retrieved_at', 'unknown')}")
        for candidate in request["gateway_candidates"]:
            tag = candidate["tag"]
            note = f"precision {candidate['precision'] or 'unknown'} ({candidate['precision_source'] or 'unreported'})"
            if tag in facts:
                endpoint = facts[tag]
                rates = endpoint["prices"]
                costs = ", ".join(f"{name} {rates.get(name) or 'unknown'}"
                                  for name in ("prompt", "completion", "input_cache_read", "input_cache_write"))
                note += f" | USD/million tokens {costs} | USD/request {endpoint.get('per_request') or 'unknown'}"
                if request["web_search"]:
                    note += f" | listed native search USD {endpoint.get('published_prices', {}).get('web_search') or 'unknown'}"
            print(f"  {tag} | {candidate['disposition']} | {note}")


def show_costs(items, *, label):
    groups = defaultdict(list)
    for reason, request, prices in items:
        profile = (request.get("search_location") or {}).get("profile")
        key = (reason, request["provider"], request["model"], request["web_search"],
               request.get("reasoning", {}).get("requested", "provider_default"), profile)
        groups[key].append(quote(request, prices))
    total = Decimal(0)
    bounded = Decimal(0)
    incomplete = unbounded = 0
    print("Input estimate: UTF-8 bytes / 4 rounded up plus the saved model, route and search allowance."
          " Without a measured allowance the estimate uses 16 framing tokens plus applicable tool overhead."
          " Search-on estimates identify the dated model or provider sample when one applies."
          " Aggregate output is 64 tokens unless a dated scenario or a lower output limit applies."
          " Direct reservations use published model limits. Retrieved text and actual output can change costs.")
    if any(provider == "openrouter" and search for _, provider, _, search, _, _ in groups):
        print("Gateway search assumes the standard engine policy on unpinned requests. Workspace overrides can change the fee."
              " Exa assumes the configured result count or the documented default of five.")
    for (reason, provider, model, search, reasoning, profile), quotes in groups.items():
        subtotal = total_usd(q.subtotal for q in quotes)
        caps = [q.bound for q in quotes]
        upper = None if None in caps else total_usd(caps)
        missing = set(msg for q in quotes for msg in q.missing + q.limits)
        limits = {q.max_output for q in quotes}
        out_range = ",".join(str(n) for n in sorted(n for n in limits if n is not None))
        tool_amounts = [q.expected_tool_usd for q in quotes]
        tool_cost = "unpriced" if None in tool_amounts else usd(total_usd(tool_amounts))
        price_note = " | token pricing unpriced" if {"missing input price", "missing output price"} & missing else ""
        print(f"  {reason} {provider}/{model} search={'on' if search else 'off'}: {len(quotes)} | reasoning={reasoning}"
              f" | location={profile or ('historical' if search else 'inapplicable')}"
              f" | expected input/output {sum(q.expected_input for q in quotes)}/{sum(q.expected_output for q in quotes)}"
              f" | maximum output per call {out_range or 'unknown'}"
              f" | assumed tool units {sum(q.expected_searches for q in quotes)}, USD {tool_cost}"
              f" | estimated subtotal USD {usd(subtotal)} | upper USD {_display(upper)}{price_note}")
        if provider == "openrouter" and search:
            engines = sorted({q.assumed_search_engine or "unknown" for q in quotes})
            print("    Estimated search engine: " + ", ".join(engines))
        for assumption in dict.fromkeys(q.search_basis for q in quotes if q.search_basis):
            print(f"    Search assumption: {assumption}")
        for component, tokens, cost in (("non-reasoning output", "expected_non_reasoning", "non_reasoning_usd"),
                                    ("reasoning", "expected_reasoning", "reasoning_usd")):
            counts = [getattr(q, tokens) for q in quotes]
            costs = [getattr(q, cost) for q in quotes]
            print(f"    Estimated {component} tokens {sum(counts) if None not in counts else 'unknown'}"
                  f" | output subcomponent USD {usd(total_usd(costs)) if None not in costs else 'unknown'}"
                  f" | {quotes[0].output_basis}")
        for msg in sorted(missing):
            print(f"    {msg}")
        total = total_usd((total, subtotal))
        bounded = total_usd((bounded, total_usd(c for c in caps if c is not None)))
        incomplete += sum(bool(q.missing) for q in quotes)
        unbounded += sum(c is None for c in caps)
    count = sum(map(len, groups.values()))
    print(f"{label}: {count} {'call' if count == 1 else 'calls'} | estimated known subtotal USD {usd(total)}"
          f" | incomplete estimates {incomplete} | unbounded calls {unbounded}"
          f" | upper USD {_display(None if unbounded else bounded)} | bounded portion USD {usd(bounded)}",
          flush=True)
    return [q.bound for quotes in groups.values() for q in quotes]


def proposal_costs(view):
    budget = view.budget
    show_budget(budget, view.balance)
    show_zero_rates((c.request, snapshot(budget["catalog"], c.request)) for c in view.cells
                    if c.admission.capability == "supported")
    show_fixture_spend(view.transport)
    cap = budget.get("max_usd")
    if cap != view.previous_cap:
        print(f"Cap change USD {view.previous_cap or 'unlimited'} -> {cap or 'unlimited'}")
    for label, reason, cells in (("New work", "new", view.additions), ("Later resume", "upgrade", view.upgrades)):
        if cells or reason == "new":
            items = [(reason, c.request, snapshot(budget["catalog"], c.request))
                     for c in cells if c.admission.capability == "supported"]
            bounds = show_costs(items, label=label)
            if view.transport == "direct" and cap is not None and items:
                available = total_usd((Decimal(cap), view.balance.settled.copy_negate(), view.balance.reserved.copy_negate()))
                blocked = len(bounds) if view.balance.unknown else sum(upper is None or upper > available for upper in bounds)
                print(f"With the current balance, {blocked} of {len(bounds)} calls cannot reserve individually.", flush=True)


def resume_costs(items, budget, balance):
    show_budget(budget, balance)
    show_gateway_pools(request for _, request, _ in items)
    show_zero_rates((request, prices) for _, request, prices in items)
    show_costs(items, label="Selected resume work")
    new = [quote(request, prices).bound for reason, request, prices in items if not reason.startswith("prepared ")]
    print(f"Additional list-price upper USD {_display(None if None in new else total_usd(new))}"
          f" | already prepared {len(items) - len(new)}", flush=True)
