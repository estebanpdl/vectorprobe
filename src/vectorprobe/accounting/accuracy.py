"""Compare the two frozen estimates to the same selected jobs, including paid retries."""

from collections import Counter, defaultdict
from dataclasses import dataclass
from decimal import Decimal

from .pricing import total_usd, usd


@dataclass(frozen=True)
class Charge:
    receipt: str
    kind: str
    amount: Decimal | None
    retry: bool
    missing: tuple[str, ...] = ()
    corrections: tuple[dict, ...] = ()
    open_subtotal: Decimal | None = None


@dataclass(frozen=True)
class Cell:
    job_id: str
    provider: str
    headline: Decimal | None
    preview: Decimal | None
    interval: dict | None
    charges: tuple[Charge, ...]
    stopped: bool = False

    @property
    def kind(self):
        if not self.charges:
            return "cap_stop" if self.stopped else "skipped"
        if any(c.amount is None for c in self.charges):
            return "open"
        kinds = {c.kind for c in self.charges}
        return next(iter(kinds)) if len(kinds) == 1 else "mixed"

    @property
    def actual(self):
        if not self.charges or self.stopped or any(c.amount is None for c in self.charges):
            return None
        return total_usd(c.amount for c in self.charges)


def _direction(interval, actual):
    if not interval or actual is None:
        return None
    if actual < Decimal(interval["p10"]):
        return "below"
    if actual > Decimal(interval["p90"]):
        return "above"
    return "within"


def _coverage(cells, interval):
    observations = Counter(_direction(c.interval, c.actual) for c in cells)
    n = len(cells) - observations[None]
    hits = observations["within"]
    actual = total_usd(c.actual for c in cells) if all(c.actual is not None for c in cells) else None
    return dict(nominal_pct=80, hits=hits, n=n, pct=round(100 * hits / n, 4) if n else None,
                range_usd=interval, actual_vs_range=_direction(interval, actual))


def _mae(points):
    return usd(total_usd(abs(p - a) for p, a in points) / len(points)) if points else None


def _score(cells, name):
    estimates = [getattr(c, name) for c in cells]
    matched = [(point, c.actual) for c, point in zip(cells, estimates)
               if point is not None and c.actual is not None]
    n = len(matched)
    planned = total_usd(estimates) if None not in estimates else None
    predicted = total_usd(p for p, _ in matched) if n else None
    actual = total_usd(a for _, a in matched) if n else None
    error = total_usd((predicted, actual.copy_negate())) if n else None
    relative = round(100 * error / actual, 4) if actual else None
    return dict(status="complete" if n == len(cells) else "partial" if n else "unavailable",
                planned_usd=usd(planned), missing_estimates=estimates.count(None), matched_jobs=n,
                forecast_usd=usd(predicted), actual_usd=usd(actual), signed_usd=usd(error),
                absolute_usd=usd(abs(error)) if n else None, signed_pct=float(relative) if actual else None,
                absolute_pct=float(abs(relative)) if actual else None, mae_usd=_mae(matched))


def _metrics(cells, interval=None):
    charges = [a for c in cells for a in c.charges]
    retries = [a for a in charges if a.retry]
    subtotals = [a.open_subtotal for a in charges if a.open_subtotal is not None]
    complete = sum(c.actual is not None for c in cells)
    paired = [c for c in cells if c.actual is not None and c.headline is not None and c.preview is not None]
    return dict(
        status="complete" if complete == len(cells) else "partial",
        selected_jobs=len(cells), settled_jobs=complete, attempts=len(charges),
        settled_usd=usd(total_usd(a.amount for a in charges if a.amount is not None)),
        retry_attempts=len(retries), retry_usd=usd(total_usd(a.amount for a in retries if a.amount is not None)),
        missing_amounts=sum(a.amount is None for a in charges),
        open_known_subtotal_usd=usd(total_usd(subtotals)) if subtotals else None,
        missing_components=dict(Counter(reason for a in charges for reason in a.missing)),
        cap_stops=sum(c.stopped for c in cells), skipped=sum(not c.charges and not c.stopped for c in cells),
        attempt_kinds=dict(Counter(a.kind for a in charges)), job_kinds=dict(Counter(c.kind for c in cells)),
        headline=_score(cells, "headline"), history_preview=_score(cells, "preview"),
        paired=dict(n=len(paired), headline_mae_usd=_mae([(c.headline, c.actual) for c in paired]),
                    preview_mae_usd=_mae([(c.preview, c.actual) for c in paired])),
        coverage=_coverage(cells, interval),
    )


def summarize(cells, interval=None):
    """A mixed job stays intact. Never allocate its forecast twice or pro-rate a retry."""
    strata = defaultdict(list)
    for cell in cells:
        strata[cell.kind].append(cell)
    return _metrics(cells, interval) | {"strata": {k: _metrics(group) for k, group in sorted(strata.items())}}
