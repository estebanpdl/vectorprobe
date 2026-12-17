"""Private recent campaign totals. Reconstructions and exchange files never seed this view."""

from collections import defaultdict
from datetime import datetime
from decimal import Decimal, ROUND_CEILING
import json

from ..accounting.pricing import total_usd, usd
from ..auth import protection
from .observations import canonical
from .storage import knowledge_directory, read_private, replace_private


_NAME = "forecast-scores.json"


def _read(directory):
    path = directory / _NAME
    if protection.inspect_path(path) is None:
        return {}
    return json.loads(read_private(path))


def _write(directory, records):
    replace_private(directory / _NAME, (canonical(records) + "\n").encode("utf-8"))


def forget_locked(directory, provider, model):
    try:
        records = _read(directory)
    except ValueError:
        # An unreadable derived index must not retain forgotten records.
        _write(directory, {})
        return
    for record in records.values():
        for key, score in list(record["providers"].items()):
            if (provider is None or provider == key) and (model is None or model in score["models"]):
                del record["providers"][key]
    if records:
        _write(directory, {k: v for k, v in records.items() if v["providers"]})


def _providers(invocations, models):
    groups = defaultdict(list)
    for item in invocations:
        for provider, group in item["providers"].items():
            groups[provider].append(group)
    result = {}
    for provider, groups_for_provider in groups.items():
        if any(g["status"] != "complete" or g["headline"]["status"] != "complete"
               or set(g["job_kinds"]) != {"provider_reported"} for g in groups_for_provider):
            continue
        actual = total_usd(Decimal(g["settled_usd"]) for g in groups_for_provider)
        estimate = total_usd(Decimal(g["headline"]["forecast_usd"]) for g in groups_for_provider)
        # Ranges cannot be added across independent resampling invocations.
        sides = {g["coverage"]["actual_vs_range"] for g in groups_for_provider}
        result[provider] = dict(models=sorted(models[provider]), actual=usd(actual), forecast=usd(estimate),
                                side=next(iter(sides)) if len(sides) == 1 else None)
    return result


def remember(report, db, campaign):
    """Replace one campaign, only while its source receipts still exist in local knowledge."""
    from . import ledger

    directory = knowledge_directory()
    active = report["invocations"]
    if directory is None or not active:
        return
    key = report["run_id"]
    frozen = db.execute("SELECT frozen_at FROM forecasts WHERE forecast_id=?",
                        (active[0]["forecast_id"],)).fetchone()[0]
    models = defaultdict(set)
    required = set()
    for receipt, job_id in db.execute("SELECT attempt_id, job_id FROM attempts WHERE dispatched_at IS NOT NULL"):
        job = campaign.jobs[job_id]
        models[job.provider].add(job.cell.request["model"])
        required.add((campaign.manifest["study_id"], key, receipt))
    providers = {} if report["unlinked_attempts"] else _providers(active, models)
    with protection.private_lock(directory / ".observations.lock", busy="Knowledge store is busy. Retry later."):
        records = _read(directory)
        old = records.pop(key, None)
        if providers:
            times = ledger.receipt_times_locked(directory, required)
            if times:
                times.extend(datetime.fromisoformat(change["reconciled_at"]) for item in active
                             for entry in item["corrections"] for change in entry["history"])
                records[key] = dict(origin="pre_dispatch", frozen_at=frozen, known_at=max(times).isoformat(),
                                    providers=providers)
        if old != records.get(key):
            _write(directory, records)


def recent(records, run_id, providers, cutoff):
    """Require complete, reported costs for every selected provider in each independent campaign."""
    previous = [row for key, row in sorted(records.items()) if key != run_id and row.get("origin") == "pre_dispatch"
                and datetime.fromisoformat(row["frozen_at"]) <= cutoff
                and datetime.fromisoformat(row["known_at"]) <= cutoff]
    previous.sort(key=lambda r: datetime.fromisoformat(r["frozen_at"]), reverse=True)
    errors = []
    for row in previous:
        if providers <= row["providers"].keys():
            scope = [row["providers"][p] for p in sorted(providers)]
            actual = total_usd(Decimal(p["actual"]) for p in scope)
            if actual > 0:
                estimate = total_usd(Decimal(p["forecast"]) for p in scope)
                errors.append(100 * abs(estimate - actual) / actual)
                if len(errors) == 5:
                    break
    summary = {}
    if len(errors) >= 3:
        summary["last_runs"] = dict(runs=len(errors), within_pct=int(max(errors).to_integral_value(ROUND_CEILING)),
                                    providers=sorted(providers), kind="provider_reported", method="planning_quote")
    drift = {}
    for provider in sorted(providers):
        sides = [r["providers"][provider]["side"] for r in previous if provider in r["providers"]][:3]
        if len(sides) == 3 and len(set(sides)) == 1 and sides[0] in ("below", "above"):
            drift[provider] = dict(runs=3, actual_vs_preview=sides[0])
    if drift:
        summary["drift"] = drift
    return summary


def previous_scores(data, cutoff):
    if data["transport"] != "direct":
        return {}
    providers = {group["provider"] for group in data["pricing"]["selected"]["groups"]}
    if not providers:
        return {}
    try:
        directory = knowledge_directory()
        if directory is None:
            return {}
        with protection.private_lock(directory / ".observations.lock", busy="Knowledge store is busy. Retry later."):
            return recent(_read(directory), data["run_id"], providers, cutoff)
    except (ArithmeticError, AttributeError, LookupError, OSError, RuntimeError, TypeError, ValueError):
        return {}
