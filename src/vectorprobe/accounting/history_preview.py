"""Summarize a selected history preview without publishing raw observations or draws."""

from collections import Counter
from dataclasses import asdict
from hashlib import sha256

from .history_compatibility import donor_profile
from .history_forecast import METHOD_VERSION, aggregate, forecast
from .history_pools import HistoryPools
from .history_weights import HALF_LIFE_DAYS, PREVIEW_THRESHOLDS, minimums
from .pricing import usd
from ..knowledge.observations import canonical


SEED = 4817


def _range(low, high):
    if low is None:
        return None
    return dict(p10=usd(low), p90=usd(high))


def _cell_range(cell):
    if cell.missing or not cell.coverage["bundle"].basis:
        return None
    ranked = sorted(draw.price.estimated_usd for draw in cell.draws)
    n = len(ranked)
    return _range(ranked[(n - 1) // 10], ranked[(9 * n - 1) // 10])


def _group(cell, result):
    request = cell.request
    quote = result.quote
    learned = quote.learned_tokens if not result.coverage["bundle"].basis else None
    return dict(
        provider=request["provider"], model=request["model"], route=request.get("route"),
        web_search=request["web_search"], reasoning=request.get("reasoning", {}).get("requested", "provider_default"),
        location=(request.get("search_location") or {}).get("profile"),
        price_version=cell.prices.get("version"), basis=result.basis, sample=result.sample,
        output_basis="learned_median" if learned else result.basis, learned_tokens=learned,
        calibration=asdict(result.calibration), metrics={k: asdict(v) for k, v in result.coverage.items()},
        missing=list(result.missing), qualifications=list(result.qualifications), limits=quote.limits,
    )


def _details(cells, results):
    """Share identical metric provenance across repetitions, retaining each job's own interval."""
    by_id = {r.key: r for r in results}
    groups, indices, targets = [], {}, []
    for cell in cells:
        result = by_id[cell.key]
        group = _group(cell, result)
        key = canonical(group)
        if key not in indices:
            indices[key] = len(groups)
            groups.append(group | {"calls": 0})
        index = indices[key]
        groups[index]["calls"] += 1
        targets.append(dict(job_id=cell.key, group=index, estimated_usd=usd(result.estimated_usd),
                            known_subtotal_usd=usd(result.known_subtotal_usd), range_usd=_cell_range(result)))
    return groups, targets


def _coverage(results):
    calls = len(results)
    bases = Counter(c.basis for c in results)
    complete = Counter(c.basis for c in results if not c.missing and c.coverage["bundle"].basis)
    history = sum(complete.values())
    return dict(eligible_calls=calls, history_calls=history, exact_setup_calls=complete["setup"],
                history_pct=round(100 * history / calls, 4) if calls else None,
                exact_setup_pct=round(100 * complete["setup"] / calls, 4) if calls else None,
                basis_counts=dict(sorted(bases.items())), complete_history_by_basis=dict(sorted(complete.items())))


def _calculate(cells, attempts, catalog, cutoff, available):
    eligible = [r for r in attempts if donor_profile(r, include_unresolved=True)]
    fingerprint = sha256()
    for row in sorted(eligible, key=lambda r: r["receipt"]):
        fingerprint.update(canonical(row).encode("utf-8") + b"\n")
    thresholds = minimums(PREVIEW_THRESHOLDS)
    pools = HistoryPools(eligible, cutoff, catalog, minimums=thresholds)
    result = forecast(cells, pools, seed=SEED)
    groups, targets = _details(cells, result.cells)
    providers = {cell.key: cell.request["provider"] for cell in cells}
    ranges = {}
    for provider in sorted(set(providers.values())):
        subset = tuple(c for c in result.cells if providers[c.key] == provider)
        part = result if len(subset) == len(cells) else aggregate(subset, result.seed, result.draw_count)
        ranges[provider] = _range(part.p10_usd, part.p90_usd)
    return dict(
        method="joint_usage", method_version=result.method_version, status="uncalibrated",
        scope="one_dispatch_per_selected_job", seed=result.seed, draws=result.draw_count,
        thresholds={k: asdict(v) for k, v in thresholds.items()}, half_life_days=HALF_LIFE_DAYS,
        history_available=available, history_count=len(eligible),
        history_cutoff=pools.cutoff.isoformat(timespec="microseconds") if eligible else None,
        history_digest=fingerprint.hexdigest() if available else None,
        catalog=catalog["version"], calls=len(cells), incomplete_calls=result.incomplete_calls,
        estimated_usd=usd(result.estimated_usd), known_subtotal_usd=usd(result.known_subtotal_usd),
        missing=list(result.missing), range_status=result.range_status, nominal_pct=80,
        range_usd=_range(result.p10_usd, result.p90_usd), coverage=_coverage(result.cells),
        groups=groups, targets=targets, provider_ranges_usd=ranges,
    )


def history_preview(cells, attempts, catalog, cutoff, available):
    """Optional analytics cannot change a valid plan, reservation or dispatch decision."""
    try:
        return _calculate(cells, attempts, catalog, cutoff, available)
    except (ArithmeticError, LookupError, OSError, RuntimeError, TypeError, ValueError):
        return dict(method="joint_usage", method_version=METHOD_VERSION, status="unavailable",
                    calls=len(cells), history_available=available, catalog=catalog["version"],
                    seed=None, draws=0, estimated_usd=None, known_subtotal_usd=None,
                    range_status="unavailable", range_usd=None, coverage=None,
                    missing=["history calculation unavailable"], groups=[], targets=[])
