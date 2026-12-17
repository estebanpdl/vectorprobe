"""Offline historical reconstruction on matched dispatches at the stored launch prices."""

from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import datetime
from decimal import Decimal
from hashlib import sha256

from .backtest_folds import Fold, utc
from .history_forecast import ForecastCell, forecast
from .history_pools import HistoryPools
from .history_pricing import reprice
from .history_usage import DrawTarget
from .history_weights import MINIMUMS, Minimum
from .pricing import quote, total_usd
from ..knowledge.evidence import lookup, rebuild
from ..knowledge.observations import canonical


THRESHOLDS = {"default": (8, 20, 50, 100), "lower": (4, 10, 25, 50), "higher": (16, 40, 100, 200)}
METHODS = ("baseline", "raw_input", "calibrated")


def minimums(counts):
    """Vary effective support without weakening the prompt or campaign requirements."""
    return {key: Minimum(n, m.prompts, m.campaigns)
            for (key, m), n in zip(MINIMUMS.items(), counts, strict=True)}


@dataclass(frozen=True)
class SampleSource:
    """Provenance of the dated search sample. Unknown source overlap fails closed."""

    available_at: datetime
    campaigns: frozenset[str]
    families: frozenset[str] | None = None
    receipts: frozenset[str] = frozenset()

    def eligible(self, fold):
        return (bool(self.campaigns) and utc(self.available_at) < fold.cutoff
                and self.campaigns.isdisjoint(fold.excluded_campaigns)
                and all(o.row["receipt"] not in self.receipts for o in fold.held)
                and (not fold.exclude_families or (bool(self.families)
                                                   and self.families.isdisjoint(fold.held_families))))


@dataclass(frozen=True)
class Launch:
    request: dict
    prices: dict | None


@dataclass(frozen=True)
class Prediction:
    usd: Decimal | None
    inputs: float | None
    missing: tuple[str, ...] = ()
    draws: tuple[Decimal, ...] = ()


@dataclass(frozen=True)
class Comparison:
    key: str
    provider: str
    search: bool
    family: str
    attempts: int
    evidence: str
    actual_usd: Decimal | None
    actual_input: int | None
    tariff_digest: str | None
    sample: str
    learned: bool
    basis: str
    predictions: dict[str, Prediction]

    @property
    def matched(self):
        return self.actual_usd is not None and all(self.predictions[m].usd is not None for m in METHODS)


def _charge(rows):
    """A retry stays with its first selection. Incomplete jobs never enter settled scores."""
    amounts, kinds = [], set()
    for row in rows:
        a = row["attempt"]
        if (a["exposure"] not in ("settled", "uncharged") or a["settled_usd"] is None
                or a["charge_kind"] not in ("calculated", "provider_reported")):
            return "unpriced", None
        amounts.append(Decimal(a["settled_usd"]))
        kinds.add(a["charge_kind"])
    return next(iter(kinds)) if len(kinds) == 1 else "mixed", total_usd(amounts)


def _launch(launches, row, fold, allowed):
    a = row["attempt"]
    saved = launches.get(row["receipt"])
    if a["ordinal"] != 1 or saved is None:
        return None, "selection_unavailable"
    if not saved.prices or "entry" not in saved.prices:
        return None, "tariff_unavailable"
    prices = saved.prices
    sample = prices.get("search_estimate")
    state = "absent"
    if sample:
        if (allowed and sample.get("date") == "2026-11-30"
                and sample["date"] < fold.cutoff.date().isoformat()):
            state = "eligible"
        else:
            prices = prices | {"search_estimate": None}
            state = "excluded"
    return ForecastCell(a["job_id"], saved.request, a["language"], prices), state


def _historical(item):
    inputs = sum(d.usage.input for d in item.draws) / len(item.draws)
    if item.missing:
        return Prediction(None, inputs, item.missing)
    if not item.coverage["bundle"].basis:
        return Prediction(item.draws[0].price.estimated_usd, inputs)
    return Prediction(item.estimated_usd, inputs, draws=tuple(d.price.estimated_usd for d in item.draws))


def _raw_input(cell, item, pools):
    """Replace only projected input. Use identical receipts, ordering, limits and target tariffs."""
    target = DrawTarget(cell.request, cell.prices)
    selection = pools.select(cell.request, cell.language, cell.prices)
    members = [s for c in selection.bundle.clusters for s in c.members]
    limits = target.limits_for(members)
    outcomes, missing = {}, set()
    for member in members:
        # Projecting with the donor's own baseline restores its measured input,
        # then applies the same cache allocation and context rules.
        base = member.tokens["input"] - member.residual
        usage = target.project(member, replace(selection.calibration, tokens=base), limits=limits)
        price = reprice(target, usage)
        outcomes[member.row["receipt"]] = usage.input, price.estimated_usd
        missing.update(price.missing)
    inputs, amounts = zip(*(outcomes[d.receipt] for d in item.draws))
    mean_input = sum(inputs) / len(inputs)
    if missing:
        return Prediction(None, mean_input, tuple(sorted(missing)))
    return Prediction(total_usd(amounts) / len(amounts), mean_input, draws=amounts)


def compare(fold: Fold, launches, catalog, *, counts=THRESHOLDS["default"], source=None, seed=0, draws=1000):
    """Compare all methods on the same launch keys, with no knowledge-store or journal reads."""
    training = [o.row for o in fold.training]
    history = rebuild(training)
    pools = HistoryPools(training, fold.cutoff, catalog, minimums=minimums(counts))
    allowed = source is not None and source.eligible(fold)
    jobs = defaultdict(list)
    for observation in fold.held:
        jobs[observation.row["attempt"]["job_id"]].append(observation)
    selections = {}
    for key, attempts in sorted(jobs.items()):
        attempts.sort(key=lambda o: (o.dispatched, o.row["attempt"]["ordinal"], o.row["receipt"]))
        selections[key] = _launch(launches, attempts[0].row, fold, allowed)
    cells = [cell for cell, _ in selections.values() if cell]
    result = forecast(cells, pools, seed=seed, draws=draws, allow_november=allowed)
    items = {item.key: item for item in result.cells}
    comparisons = []
    for key, (cell, sample) in selections.items():
        attempts = jobs[key]
        first = attempts[0]
        row = first.row
        kind, amount = _charge([o.row for o in attempts])
        inputs = row["attempt"]["tokens"]["input"] if row["attempt"]["outcome"] == "answered" else None
        if cell is None:
            predictions = dict.fromkeys(METHODS, Prediction(None, None, (sample,)))
            digest, learned, basis = None, None, "unavailable"
        else:
            item = items[key]
            digest = sha256(canonical(launches[row["receipt"]].prices).encode()).hexdigest()
            learned = (lookup(history, cell.request) or {}).get("tokens")
            legacy = quote(cell.request, cell.prices, learned_tokens=learned)
            baseline = Prediction(None if legacy.missing else legacy.subtotal,
                                  legacy.expected_input, tuple(legacy.missing))
            calibrated = _historical(item)
            raw = _raw_input(cell, item, pools) if item.coverage["bundle"].basis else calibrated
            predictions = dict(baseline=baseline, raw_input=raw, calibrated=calibrated)
            basis = item.basis
        comparisons.append(Comparison(key, row["provider"], row["condition"]["web_search"], first.family,
                                      len(attempts), kind, amount, inputs, digest, sample, bool(learned),
                                      basis, predictions))
    return tuple(comparisons)
