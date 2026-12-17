"""Rerun rolling-origin comparisons on copied campaign journals, without live knowledge."""

import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path
import sqlite3

from .backtest_folds import nearest, paired_overhead, split
from .backtest_metrics import common_scores, report
from .backtest_studies import corpus
from .forecast_backtest import THRESHOLDS, compare
from .history_compatibility import donor_profile
from .history_forecast import DEFAULT_DRAWS
from .history_preview import SEED
from .history_weights import PREVIEW_THRESHOLDS
from .pricing import total_usd


def performance(cells):
    """Compare the deployed pair directly, independently of the raw-input diagnostic."""
    headline, preview, hits, intervals = [], [], 0, 0
    for cell in cells:
        current = cell.predictions["baseline"]
        challenger = cell.predictions["calibrated"]
        actual = cell.actual_usd
        if cell.sample == "excluded" or None in (current.usd, challenger.usd, actual):
            continue
        headline.append(abs(current.usd - actual))
        preview.append(abs(challenger.usd - actual))
        if challenger.draws:
            low, high = nearest(challenger.draws)
            hits += low <= actual <= high
            intervals += 1
    n = len(headline)
    a = total_usd(headline) / n if n else None
    b = total_usd(preview) / n if n else None
    status = "insufficient_evidence"
    if n and intervals:
        status = "beats_headline" if b < a and 100 * hits >= 75 * intervals else "does_not_beat_headline"
    return dict(jobs=len(cells), prompt_families=len({c.family for c in cells}),
                paired_jobs=n, headline_mae_usd=a, preview_mae_usd=b, status=status,
                coverage=dict(nominal_pct=80, hits=hits, n=intervals,
                              pct=round(100 * hits / intervals, 4) if intervals else None))


def decision(studies):
    """Never pool studies, skip a weak latest result or change the active estimator."""
    ordered = sorted(studies, key=lambda s: (s["first_dispatch"] is None, s["first_dispatch"], s["study"]))
    window = ordered[-2:]
    status = "insufficient_evidence"
    if len(window) == 2 and all(s["status"] != "insufficient_evidence" for s in window):
        status = ("beats_headline" if all(s["status"] == "beats_headline" for s in window)
                  else "does_not_beat_headline")
    return dict(status=status, studies=window, automatic_promotion=False,
                criterion="Lower paired job MAE and at least 75% inclusion in nominal 80% job intervals in each study.")


def _fold(observations, run, related, launches, source, *, family=False, grid=False):
    fold = split(observations, run.campaign, related=related, exclude_families=family)
    choices = dict(THRESHOLDS, pooled=(4, 5, 5, 5)) if grid else {"lower": PREVIEW_THRESHOLDS}
    variants = {name: compare(fold, launches, run.catalog, counts=limits, source=source, seed=SEED)
                for name, limits in choices.items()}
    detail = dict(cutoff=fold.cutoff, training=len(fold.training), held=len(fold.held),
                  eligible_training=sum(bool(donor_profile(o.row)) for o in fold.training),
                  training_campaigns=dict(Counter(o.row["campaign"] for o in fold.training)),
                  exclusions=fold.exclusions, held_families=len(fold.held_families),
                  prompt_overlap=len(fold.held_families & {o.family for o in fold.training}),
                  sample_eligible=bool(source and source.eligible(fold)), thresholds=choices,
                  metrics={k: report(rows) for k, rows in variants.items()})
    if grid:
        detail["common"] = common_scores(variants)
    return detail, variants["lower"]


def evaluate(path, *, sensitivity=False):
    runs, source = corpus(path)
    observations = [o for run in runs.values() for o in run.observations]
    main = [o for o in observations if runs[o.row["campaign"]].role != "pilots"]
    launches = {key: item for run in runs.values() for key, item in run.launches.items()}
    campaigns, cohorts = {}, defaultdict(list)
    for key, run in sorted(runs.items()):
        campaigns[key] = dict(study=run.study, role=run.role, admitted=run.jobs, receipts=len(run.observations))
        if run.role != "holdouts":
            continue
        cohort = cohorts[run.study]
        if not run.observations:
            campaigns[key]["status"] = "insufficient_evidence"
            continue
        related = [k for k, r in runs.items() if r.study == run.study and k != key]
        detail, rows = _fold(main, run, related, launches, source, grid=sensitivity)
        campaigns[key].update(main=detail, comparison=performance(rows))
        cohort.extend(rows)
        if sensitivity:
            for tag, sample, data in (("family", source, main), ("no_sample", None, main),
                                      ("pilots", source, observations)):
                variant, _ = _fold(data, run, related, launches, sample, family=tag == "family", grid=True)
                campaigns[key][tag] = variant

    studies = []
    for study, cells in sorted(cohorts.items()):
        held = [k for k, r in runs.items() if r.role == "holdouts" and r.study == study]
        first = min((o.dispatched for k in held for o in runs[k].observations), default=None)
        studies.append(dict(study=study, campaigns=held, first_dispatch=first, **performance(cells)))
    promotion = decision(studies)
    newest = promotion["studies"][-1]["campaigns"] if studies else []
    earlier = [o for o in observations if o.row["campaign"] not in newest]
    return dict(label="historical_reconstruction", seed=SEED, draws=DEFAULT_DRAWS,
                preview_thresholds=PREVIEW_THRESHOLDS, promotion=promotion, studies=studies,
                campaigns=campaigns, paired_overhead=dict(all=paired_overhead(observations),
                                                         before_last_study=paired_overhead(earlier)))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--sensitivity", action="store_true", help="Also run threshold, prompt, pilot and sample checks")
    args = parser.parse_args()
    try:
        result = evaluate(args.manifest, sensitivity=args.sensitivity)
    except (KeyError, TypeError, ValueError, OSError, sqlite3.Error) as exc:
        parser.error(str(exc))
    print(json.dumps(result, default=str, indent=2, sort_keys=True, allow_nan=False))


if __name__ == "__main__":
    main()
