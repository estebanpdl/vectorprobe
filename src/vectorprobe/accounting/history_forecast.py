"""Seeded campaign forecasts from compatible historical usage and frozen target tariffs."""

from bisect import bisect_right
from dataclasses import dataclass
from decimal import Decimal, Inexact, localcontext
from functools import cached_property
from itertools import accumulate
from random import Random

from .history_compatibility import target_profile
from .history_pools import Calibration
from .history_pricing import DrawPrice, reprice
from .history_usage import DrawTarget, Usage
from .history_weights import Baseline, Coverage
from .pricing import Quote, total_usd
from ..knowledge.observations import canonical


METHOD_VERSION = 2
DEFAULT_DRAWS = 1000


@dataclass(frozen=True)
class ForecastCell:
    """One selected dispatch. Prepared attempts supply their saved price snapshot."""

    key: str
    request: dict
    language: str
    prices: dict
    planning_quote: Quote | None = None


@dataclass(frozen=True)
class Draw:
    usage: Usage
    price: DrawPrice
    campaign: str | None = None
    prompt_digest: str | None = None
    receipt: str | None = None
    baseline: Baseline | None = None
    residual: int | None = None
    cache_read_assumption: str | None = None


def _mean(amounts):
    total = total_usd(amounts)
    with localcontext() as context:
        context.prec = max(context.prec, len(total.as_tuple().digits) + len(str(len(amounts))))
        return total / len(amounts)


@dataclass(frozen=True)
class CellForecast:
    key: str
    basis: str
    calibration: Calibration
    coverage: dict[str, Coverage]
    sample: dict | None
    draws: tuple[Draw, ...]
    missing: tuple[str, ...]
    qualifications: tuple[str, ...]
    quote: Quote

    @cached_property
    def known_subtotal_usd(self):
        return _mean([d.price.known_subtotal_usd for d in self.draws])

    @property
    def estimated_usd(self):
        return None if self.missing else self.known_subtotal_usd


@dataclass(frozen=True)
class CampaignForecast:
    seed: int
    cells: tuple[CellForecast, ...]
    known_totals_usd: tuple[Decimal, ...]
    known_subtotal_usd: Decimal
    missing: tuple[str, ...]
    range_status: str
    p10_usd: Decimal | None
    p90_usd: Decimal | None
    method_version: int = METHOD_VERSION

    @property
    def draw_count(self):
        return len(self.known_totals_usd)

    @property
    def unbounded_calls(self):
        return sum(c.quote.bound is None for c in self.cells)

    @property
    def upper_usd(self):
        return None if self.unbounded_calls else total_usd(c.quote.bound for c in self.cells)

    @property
    def incomplete_calls(self):
        return sum(bool(c.missing) for c in self.cells)

    @property
    def estimated_usd(self):
        return None if self.missing else self.known_subtotal_usd


@dataclass(frozen=True)
class _Members:
    outcomes: tuple[Draw, ...]
    cumulative: tuple[float, ...]

    def choose(self, rng):
        if len(self.outcomes) == 1:
            return self.outcomes[0]
        index = bisect_right(self.cumulative, rng.random() * self.cumulative[-1], hi=len(self.outcomes) - 1)
        return self.outcomes[index]


def _outcomes(target, selection):
    """Price each possible whole observation once, before drawing from the distribution."""
    groups = []
    clusters = selection.bundle.clusters
    limits = target.limits_for(member for cluster in clusters for member in cluster.members)
    for cluster in clusters:
        outcomes = []
        for member in cluster.members:
            usage = target.project(member, selection.calibration, limits=limits)
            outcomes.append(Draw(usage, reprice(target, usage), cluster.campaign, cluster.prompt_digest,
                                 member.row["receipt"], member.baseline, member.residual, member.cache_read_assumption))
        groups.append(_Members(tuple(outcomes), tuple(accumulate(cluster.weights))))
    return groups


def _qualifications(target, point):
    notes = []
    if "gateway_pool" in target.request:
        notes.append("Preferred endpoint prices only. Fallback routing and charges may differ.")
    if target.gateway_policy:
        notes.append("Gateway policy determines the search engine.")
    if point and target.engine == "exa":
        notes.append("Extra results use the configured or default result count.")
    return tuple(notes)


class _Simulation:
    """All mutable state belongs to one forecast. A tariff change consumes no randomness."""

    def __init__(self, pools, seed, draws, allow_november):
        self.pools = pools
        self.rng = Random(seed)
        self.draws = draws
        self.allow_november = allow_november
        self.clusters = {}
        self.priced = {}

    def _history(self, cell, selection, target):
        req = cell.request
        bundle = selection.bundle
        # Repeated cells share the campaign and prompt but still sample
        # receipts within that cluster independently. Prices are immaterial.
        group = (target_profile(req), cell.language, req.get("prompt"), req.get("system_prompt"))
        if group not in self.clusters:
            self.clusters[group] = self.rng.choices(range(len(bundle.clusters)),
                                                    weights=[c.weight for c in bundle.clusters], k=self.draws)
        cache_key = cell.language, canonical([req, cell.prices])
        if cache_key not in self.priced:
            groups = _outcomes(target, selection)
            # Do not let a rare unpriced member disappear just because the
            # seed happened to miss it in this particular set of draws.
            gaps = {m for g in groups for d in g.outcomes for m in d.price.missing}
            self.priced[cache_key] = groups, tuple(sorted(gaps))
        groups, missing = self.priced[cache_key]
        return tuple(groups[index].choose(self.rng) for index in self.clusters[group]), missing

    def cell(self, cell):
        target = DrawTarget(cell.request, cell.prices, planning_quote=cell.planning_quote)
        selection = self.pools.select(cell.request, cell.language, cell.prices)
        basis = selection.bundle.coverage.basis
        sample = None
        if basis:
            draws, missing = self._history(cell, selection, target)
        else:
            usage, sample = target.point(selection.calibration, self.pools.cutoff, self.allow_november)
            point = Draw(usage, reprice(target, usage))
            basis = "november_sample" if sample else "heuristic"
            draws, missing = (point,) * self.draws, point.price.missing
        coverage = {key: pool.coverage for key, pool in selection.metrics.items()}
        return CellForecast(cell.key, basis, selection.calibration, coverage, sample, draws, missing,
                            _qualifications(target, not selection.bundle.coverage.basis), target.quote)


def _campaign_totals(results, draws):
    """Sum constant points once. Recompute with adaptive precision if a digit would be lost."""
    fixed = total_usd(c.draws[0].price.known_subtotal_usd for c in results if not c.coverage["bundle"].basis)
    totals = [fixed] * draws
    try:
        with localcontext() as ctx:
            ctx.traps[Inexact] = True
            for cell in results:
                if cell.coverage["bundle"].basis:
                    totals = [amount + d.price.known_subtotal_usd
                              for amount, d in zip(totals, cell.draws, strict=True)]
    except Inexact:
        return tuple(total_usd(c.draws[i].price.known_subtotal_usd for c in results) for i in range(draws))
    return tuple(totals)


def forecast(cells, pools, *, seed=0, draws=DEFAULT_DRAWS, allow_november=True):
    """Sum complete draws before taking nearest ranks. A partial total has no interval."""
    if type(draws) is not int or draws < 1 or type(seed) is not int:
        raise ValueError("Expected an integer seed and positive draw count")
    ordered = sorted(cells, key=lambda cell: cell.key)
    if len({cell.key for cell in ordered}) != len(ordered):
        raise ValueError("Each selected dispatch needs a unique key")
    simulation = _Simulation(pools, seed, draws, allow_november)
    results = tuple(simulation.cell(cell) for cell in ordered)
    return aggregate(results, seed, draws)


def aggregate(results, seed, draws):
    """Summarize an existing draw matrix without sampling a second time."""
    totals = _campaign_totals(results, draws)
    missing = tuple(sorted({m for c in results for m in c.missing}))
    stochastic = sum(bool(c.coverage["bundle"].basis) for c in results)
    low = high = None
    if missing:
        status = "partial"
    elif not stochastic:
        status = "point_only" if results else "empty"
    else:
        status = "empirical" if stochastic == len(results) else "conditional_on_points"
        ranked = sorted(totals)
        low, high = ranked[(draws - 1) // 10], ranked[(9 * draws - 1) // 10]
    return CampaignForecast(seed, results, totals, _mean(totals), missing, status, low, high)
