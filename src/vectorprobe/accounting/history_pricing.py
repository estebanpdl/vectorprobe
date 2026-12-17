"""Price projected usage with the selected tariff, independently of settlement and admission."""

from dataclasses import dataclass
from decimal import Decimal

from .pricing import money, priced_units, token_rate, total_usd


@dataclass(frozen=True)
class DrawPrice:
    components_usd: dict[str, Decimal]
    known_subtotal_usd: Decimal
    missing: tuple[str, ...]

    @property
    def estimated_usd(self):
        return None if self.missing else self.known_subtotal_usd


def reprice(target, usage):
    entry = target.entry
    costs, missing = {}, []
    if not entry:
        missing.append("missing catalog entry")

    def charge(name, count, rate, *, tokens=False):
        if count is None:
            missing.append(f"unknown {name} units")
        elif count == 0:
            costs[name] = Decimal(0)
        elif rate is None:
            missing.append(f"missing {name} price")
        else:
            costs[name] = priced_units(rate, count, per_million=tokens)

    if target.provider == "openrouter" or "usd_per_request" in entry:
        charge("request", 1, money(entry.get("usd_per_request")))
    tier_input = usage.input
    if (target.provider == "xai" and usage.search_units and entry.get("long_input_threshold")
            and tier_input >= entry["long_input_threshold"]):
        # As in receipt accounting, the aggregate alone cannot establish a
        # higher tier on any particular server-side turn.
        tier_input = 0
        missing.append("input tier of individual server-side turns")

    # Reasoning is included in aggregate output. Only the input classes
    # partition the quantity sent to the tariff.
    for name, count in (("input", usage.ordinary), ("cached", usage.cached),
                        ("write_short", usage.write_short), ("write_long", usage.write_long),
                        ("output", usage.output)):
        charge(name, count, token_rate(entry, name, tier_input), tokens=True)

    if target.search:
        rate = target.gateway.base_usd if target.gateway else entry.get("usd_per_search")
        charge("search", usage.search_units, money(rate))
        if target.engine == "exa" and usage.search_units:
            charge("extra_results", usage.billed_extra_results, money(target.gateway.extra_usd))
    if target.provider == "mistral" and usage.connector_tokens:
        missing.append("connector token billing requires separate evidence")
    return DrawPrice(costs, total_usd(costs.values()), tuple(missing))
