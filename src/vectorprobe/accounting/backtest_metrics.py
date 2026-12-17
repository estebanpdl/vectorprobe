"""Comparable cost and input scores for historical reconstructions only."""

from collections import Counter
from decimal import Inexact, localcontext

from .backtest_folds import nearest
from .forecast_backtest import METHODS
from .history_weights import MINIMUMS
from .pricing import total_usd


BASES = (*MINIMUMS, "november_sample", "heuristic", "unavailable")
STRATA = ("provider_reported", "calculated", "mixed", "unpriced")


def _percent(n, d):
    return round(float(n / d) * 100, 4) if d > 0 else None


def _aggregate(predictions):
    """Sum corresponding draws before ranking. Fixed points contribute the same amount each time."""
    fixed = total_usd(p.usd for p in predictions if not p.draws)
    vectors = [p.draws for p in predictions if p.draws]
    if not vectors:
        return None
    try:
        with localcontext() as ctx:
            ctx.traps[Inexact] = True
            totals = [fixed] * len(vectors[0])
            for vector in vectors:
                totals = [x + y for x, y in zip(totals, vector, strict=True)]
    except Inexact:
        totals = [total_usd((fixed, *row)) for row in zip(*vectors, strict=True)]
    low, high = nearest(totals)
    return dict(p10_usd=low, p90_usd=high, kind="empirical" if len(vectors) == len(predictions)
                else "conditional_on_points")


def _score(matched, method, *, aggregate):
    predictions = [c.predictions[method] for c in matched]
    n = len(matched)
    actual = total_usd(c.actual_usd for c in matched)
    predicted = total_usd(p.usd for p in predictions)
    bias = predicted - actual
    errors = [abs(p.usd - c.actual_usd) for c, p in zip(matched, predictions, strict=True)]
    absolute = total_usd(errors)
    positives = [e / c.actual_usd for c, e in zip(matched, errors, strict=True) if c.actual_usd > 0]
    ranges = [(c.actual_usd, *nearest(p.draws)) for c, p in zip(matched, predictions, strict=True) if p.draws]
    hits = sum(low <= value <= high for value, low, high in ranges)
    interval = _aggregate(predictions) if aggregate else None
    if interval:
        interval["included"] = interval["p10_usd"] <= actual <= interval["p90_usd"]
    return dict(n=n, settled_usd=actual if n else None, forecast_usd=predicted if n else None,
                signed_usd=bias if n else None, absolute_usd=abs(bias) if n else None,
                mean_bias_usd=bias / n if n else None, mae_usd=absolute / n if n else None,
                relative_pct=_percent(bias, actual), absolute_relative_pct=_percent(abs(bias), actual),
                mape_pct=_percent(total_usd(positives), len(positives)), positive_n=len(positives),
                coverage=dict(nominal_pct=80, hits=hits, n=len(ranges), pct=_percent(hits, len(ranges)),
                              status="provisional" if ranges else "insufficient_evidence"),
                matched_interval=interval)


def scores(cells, *, aggregate=False):
    """Cost errors always use the intersection of complete prices and classified settlements."""
    matched = [c for c in cells if c.matched]
    result = {name: _score(matched, name, aggregate=aggregate) for name in METHODS}
    legacy = result["baseline"]["mae_usd"]
    for score in result.values():
        score["mae_change_vs_baseline_usd"] = score["mae_usd"] - legacy if legacy is not None else None
    return result


def _inputs(cells):
    valid = [c for c in cells if c.actual_input is not None
             and all(p.inputs is not None for p in c.predictions.values())]
    result = {"n": len(valid)}
    for method in METHODS:
        errors = [c.predictions[method].inputs - c.actual_input for c in valid]
        result[method] = dict(mae=sum(map(abs, errors)) / len(valid) if valid else None,
                              bias=sum(errors) / len(valid) if valid else None)
    return result


def summarize(cells):
    """One run or provider. A single campaign cannot demonstrate independent calibration."""
    cells = tuple(cells)
    basis = Counter(c.basis for c in cells)
    complete = Counter(c.basis for c in cells if c.predictions["calibrated"].usd is not None)
    exact = complete["setup"]
    pooled = sum(complete[k] for k in MINIMUMS if k != "setup")
    evidence = Counter(c.evidence for c in cells)
    strata = {}
    for kind in STRATA:
        group = [c for c in cells if c.evidence == kind]
        if group:
            strata[kind] = dict(cells=len(group), methods=scores(group, aggregate=True))
    by_method = {}
    for method in METHODS:
        partial = [c for c in cells if c.predictions[method].usd is None]
        gaps = Counter(reason for c in partial for reason in c.predictions[method].missing)
        by_method[method] = dict(incomplete=len(partial), reasons=dict(gaps))
    return dict(label="historical_reconstruction", independence="insufficient_evidence",
                planned=len(cells), attempts=sum(c.attempts for c in cells),
                families=len({c.family for c in cells}), matched=sum(c.matched for c in cells),
                evidence={k: evidence[k] for k in STRATA}, sample_provenance=dict(Counter(c.sample for c in cells)),
                historical_baseline_available=sum(c.sample != "excluded" and c.predictions["baseline"].usd is not None
                                                  for c in cells),
                learned_output=sum(c.learned for c in cells), basis={k: basis[k] for k in BASES},
                complete_basis={k: complete[k] for k in BASES}, exact=exact, pooled=pooled,
                complete_fallback=complete["november_sample"] + complete["heuristic"],
                history_pct=_percent(exact + pooled, len(cells)), missing=by_method,
                inputs=_inputs(cells), methods=scores(cells, aggregate=True), strata=strata)


def report(cells):
    """All cells, provider, search arm and forecast basis on the same run."""
    cells = tuple(cells)
    providers = sorted({c.provider for c in cells})
    by_provider = {p: summarize(c for c in cells if c.provider == p) for p in providers}
    cohorts = {}
    for name, rows in (("search_on", [c for c in cells if c.search]),
                       ("search_off", [c for c in cells if not c.search]),
                       ("learned_fallback", [c for c in cells if c.learned and c.basis not in MINIMUMS]),
                       ("other_fallback", [c for c in cells if not c.learned and c.basis not in MINIMUMS]),
                       *((k, [c for c in cells if c.basis == k]) for k in BASES)):
        if rows:
            cohorts[name] = dict(cells=len(rows), methods=scores(rows), inputs=_inputs(rows))
    return dict(run=summarize(cells), providers=by_provider, cohorts=cohorts)


def common_scores(variants):
    """Hold the cost denominator fixed when different thresholds expose different price gaps."""
    cohorts = {}
    launches = None
    for name, cells in variants.items():
        cells = tuple(cells)
        keys = {c.key: (c.tariff_digest, c.evidence, c.actual_usd) for c in cells}
        if len(keys) != len(cells) or (launches is not None and keys != launches):
            raise ValueError("Different selections, tariffs or settlements across variants")
        launches = keys
        cohorts[name] = {c.key: c for c in cells if c.matched}
    common = set.intersection(*(set(g) for g in cohorts.values())) if cohorts else set()
    return {k: scores([group[key] for key in sorted(common)], aggregate=True)
            for k, group in cohorts.items()}
