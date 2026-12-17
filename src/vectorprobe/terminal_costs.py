"""Summarize selected quotes without rounding the amounts used for totals."""

from collections import Counter, defaultdict
from decimal import Decimal

from rich.text import Text

from .accounting.pricing import total_usd
from .cli_output import one_line
from .terminal_display import amount, count, line, totals_table


def _subtotal(groups):
    return total_usd(Decimal(g["known_subtotal_usd"]) for g in groups)


def _samples(groups):
    return sum(g["calls"] for g in groups if g["learned_tokens"])


def _cells(groups, *, total=None, by_model=False):
    calls = sum(g["calls"] for g in groups)
    missing = sum(g["calls"] for g in groups if g["missing"])
    cost = _subtotal(groups)
    if total is not None:
        calls, missing, cost = total["calls"], total["incomplete_calls"], total["known_subtotal_usd"]
    models = len({(g["provider"], g["model"]) for g in groups})
    counts = [] if by_model else [f"{models:,}"]
    coverage = f"{_samples(groups):,} of {calls:,}"
    return [*counts, f"{calls:,}", amount(cost), coverage, Text(f"{missing:,}", style="yellow" if missing else "")]


def _table(out, costs, by_model, fixture):
    groups = costs["groups"]
    providers = defaultdict(list)
    for group in groups:
        providers[group["provider"]].append(group)
    compact = out.width < 85
    headers = ["model"] if by_model else ["provider", "models"]
    samples = "tokens from past answers" if out.width >= 74 else "tokens from\npast answers"
    headers.extend(["calls", "estimate USD", samples, "unpriced"])
    footer = ["total", *_cells(groups, total=costs, by_model=by_model)]
    table = totals_table(headers, footer, compact=compact)
    for provider, items in providers.items():
        if by_model:
            table.add_row(one_line(provider), style="bold")
            models = defaultdict(list)
            for item in items:
                models[item["model"]].append(item)
            for model in sorted(models, key=lambda name: _subtotal(models[name]), reverse=True):
                table.add_row("  " + one_line(model), *_cells(models[model], by_model=True))
        else:
            table.add_row(one_line(provider), *_cells(items))
    line(out)
    title = " Cost by model" if by_model else " Cost by provider"
    line(out, title + (" (list prices only)" if fixture else ""), style="bold")
    out.print(table)


def _unpriced(groups):
    models = defaultdict(set)
    prices = Counter()
    for group in groups:
        provider, model = group["provider"], group["model"]
        models[provider].add(model)
        for missing in group["missing"]:
            price = "input/cache price" if missing == "incomplete input/cache pricing" else missing.removeprefix("missing ")
            prices[provider, price, model] += group["calls"]
    affected = defaultdict(dict)
    for (provider, price, model), n in prices.items():
        affected[provider, price][model] = n
    labels = []
    for (provider, price), counts in affected.items():
        if counts.keys() == models[provider] and len(counts) > 1:
            labels.append(f"{provider} {price} ({count(sum(counts.values()), 'call')})")
        else:
            labels.extend(f"{model} {price} ({count(n, 'call')})" for model, n in counts.items())
    return ", ".join(labels)


def _limits(groups):
    reasons = {}
    for group in groups:
        for reason in group["limits"]:
            if reason.startswith("search has no"):
                label = "uncapped search"
            elif "gateway" in reason or "upstream key" in reason:
                label = "OpenRouter gateway billing"
            elif "dynamic thinking" in reason:
                label = "Gemini dynamic thinking"
            elif "reasoning tokens" in reason:
                label = "uncapped reasoning tokens"
            elif reason.startswith("missing"):
                label = "missing rates or limits"
            else:
                label = reason
            reasons[label] = None
    return ", ".join(reasons)


def show_history_preview(out, data):
    preview = data.get("history_preview")
    if not preview or not preview["calls"]:
        return
    if data["command"] == "validate":
        selected = data["pricing"]["selected"]
        qualifier = " subtotal (partial)" if selected["incomplete_calls"] else ""
        line(out, " Estimate  USD " + amount(selected["known_subtotal_usd"]) + qualifier)
    if preview["status"] == "unavailable":
        line(out, " History preview unavailable", style="yellow")
        return

    coverage = preview["coverage"]
    if not coverage["history_calls"]:
        line(out, " Preview  not enough history yet", style="dim")
        return
    percent = coverage["history_pct"]
    share = f"{percent:.0f}"
    if 0 < percent < 1:
        share = "<1"
    elif 99 < percent < 100:
        share = ">99"
    cost = "USD " + amount(preview["known_subtotal_usd"])
    if preview["incomplete_calls"]:
        cost += " subtotal (partial)"
    elif interval := preview["range_usd"]:
        cost += f" ({amount(interval['p10'])}–{amount(interval['p90'])})"
    sample = coverage["basis_counts"].get("november_sample", 0)
    source = f" · Nov 2026 sample ×{sample}" if sample else ""
    text = f" Preview (uncalibrated)  {cost} · {share}% from history{source}"
    if len(text) > out.width:
        cost = cost.replace(" subtotal (partial)", " partial")
        source = f" · Nov 2026 ×{sample}" if sample else ""
        text = f" Preview (uncalibrated) {cost} · {share}% from history{source}"
    if len(text) > out.width:
        source = " · Nov 2026" if sample else ""
        text = f" uncalibrated {cost} · {share}% from history{source}"
    line(out, text, style="dim")


def show_costs(out, data, by_model=False):
    pricing = data["pricing"]
    costs = pricing["selected"]
    groups = costs["groups"]
    if groups:
        _table(out, costs, by_model, data["transport"] == "fake")
        line(out)
        if n := costs["unbounded_calls"]:
            line(out, f" Can cost more   {count(n, 'call')} with no fixed ceiling — {_limits(groups)}", style="yellow")
        else:
            line(out, " Upper bound     USD " + amount(costs["upper_usd"]))
        if costs["incomplete_calls"]:
            line(out, " Unpriced        " + _unpriced(groups), style="yellow")
        if (n := costs["calls"] - _samples(groups)) and data["command"] != "resume":
            line(out, f" Rule of thumb   Sample or heuristic output for {count(n, 'call')} without a matching median.")
    if data["transport"] == "fake":
        line(out, " Fixture spend   USD 0.00")


def balance_notes(current):
    notes = []
    if Decimal(current["known_subtotal_usd"]) != Decimal(current["settled_usd"]):
        notes.append(("Known subtotal", "USD " + amount(current["known_subtotal_usd"])))
    reserved, unknown = current["outstanding_bounded_usd"], current["outstanding_unbounded"]
    if Decimal(reserved) or unknown:
        notes.append(("Outstanding", f"USD {amount(reserved)} bounded, {unknown} unbounded"))
    return notes


def cost_notes(data):
    pricing = data["pricing"]
    costs = pricing["selected"]
    notes = balance_notes(pricing["balance"])
    if n := costs["prepared_calls"]:
        upper = costs["additional_upper_usd"]
        notes.append(("Prepared", f"{count(n, 'call')} already reserved"))
        notes.append(("Additional max", f"USD {amount(upper)}" if upper is not None else "Unbounded"))
    cap = pricing["cap_usd"]
    previous = pricing.get("previous_cap_usd", cap)
    if previous != cap:
        notes.append(("Cap change", f"{cap_label(previous)} -> {cap_label(cap)}"))
    if costs["individually_blocked"]:
        additional = costs["calls"] - costs["prepared_calls"]
        notes.append(("Cap", f"Cannot reserve {costs['individually_blocked']} of {count(additional, 'call')} individually."))
    if later := pricing["later_resume"]:
        value = later["estimated_usd"]
        estimate = "partial estimate" if value is None else f"USD {amount(value)} estimated"
        notes.append(("Later resume", f"{count(later['calls'], 'call')}, {estimate}"))
    for rate in pricing["zero_rates"]:
        notes.append(("Zero rates", f"{rate['provider']}/{rate['model']} - {', '.join(rate['components'])}"))
    return notes


def cap_label(value):
    # Preserve exact authorization for sub-cent caps.
    if value is None:
        return "unlimited"
    return "USD " + (value if Decimal(value) != Decimal(f"{Decimal(value):.2f}") else amount(value))
