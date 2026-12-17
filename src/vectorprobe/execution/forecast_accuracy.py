"""Reproject cost accuracy from immutable forecasts and current journal settlements."""

from collections import defaultdict
from datetime import datetime, timezone
from decimal import Decimal
import json
import sqlite3

from ..accounting.accuracy import Cell, Charge, summarize
from ..auth.schema import AuthError
from ..cli_output import save_summary
from ..knowledge.accuracy import remember


FILE = "forecast.accuracy.json"
_UNAVAILABLE = (ArithmeticError, AttributeError, LookupError, OSError, RuntimeError, TypeError, ValueError,
                sqlite3.Error, AuthError)


def record_stops(db, forecast_id, jobs):
    """A blocked retry can have a paid first attempt. Keep the stop distinct from its charge."""
    if forecast_id is None or not jobs:
        return
    with db:
        db.execute("""CREATE TABLE IF NOT EXISTS forecast_stops (
            forecast_id INTEGER NOT NULL REFERENCES forecasts, job_id TEXT NOT NULL REFERENCES jobs(job_id),
            PRIMARY KEY (forecast_id, job_id))""")
        db.executemany("INSERT INTO forecast_stops VALUES (?, ?)", [(forecast_id, job) for job in jobs])


def _amount(value):
    return Decimal(value) if value is not None else None


def _charge(row):
    details = json.loads(row["accounting"] or "{}")
    kind = details.get("kind")
    amount = _amount(row["cost_usd"]) if row["exposure"] in ("settled", "uncharged") else None
    if amount is None:
        kind = row["exposure"] or "unpriced"
    elif kind == "reported":
        kind = "provider_reported"
    corrections = []
    for item in details.get("reconciliation_history", []):
        prior = item["previous"]
        corrections.append(dict(reconciled_at=item["reconciled_at"], rule_version=item["rule_version"],
                                previous_state=prior["exposure_state"], previous_usd=prior["cost_usd"]))
    missing = tuple(details.get("missing") or ()) if amount is None else ()
    subtotal = _amount(details.get("known_subtotal_usd")) if amount is None else None
    return Charge(row["attempt_id"], kind or "unknown", amount, row["reason"] == "retry", missing,
                  tuple(corrections), subtotal)


def _invocation(saved, record, attempts, stopped):
    preview = record.get("history_preview") or {}
    points = {p["job_id"]: p for p in preview.get("targets", [])}
    cells, corrections = [], []
    providers = defaultdict(list)
    cutoff = datetime.fromisoformat(saved["frozen_at"])
    if len({job["job_id"] for job in record["targets"]}) != len(record["targets"]):
        raise ValueError("Duplicate job in frozen selection")
    for job in record["targets"]:
        key = job["job_id"]
        point = points.get(key, {})
        charges = []
        for row in attempts.get((saved["forecast_id"], key), ()):
            if (row["active_revision"] != job["active_revision"]
                    or datetime.fromtimestamp(row["dispatched_at"], timezone.utc) < cutoff):
                continue
            charge = _charge(row)
            charges.append(charge)
            if charge.corrections:
                corrections.append(dict(job_id=key, attempt_id=charge.receipt, history=charge.corrections,
                                        kind=charge.kind, settled_usd=row["cost_usd"]))
        cell = Cell(key, job["provider"], _amount(job["estimated_usd"]), _amount(point.get("estimated_usd")),
                    point.get("range_usd"), tuple(charges), key in stopped)
        cells.append(cell)
        providers[cell.provider].append(cell)
    ranges = preview.get("provider_ranges_usd", {})
    interval = preview.get("range_usd")
    by_provider = {p: summarize(group, ranges.get(p, interval if len(providers) == 1 else None))
                   for p, group in sorted(providers.items())}
    return dict(forecast_id=saved["forecast_id"], revision=saved["revision"],
                command=saved["command"], origin=record["origin"], method=record["method"],
                method_version=record["method_version"], preview_version=preview.get("method_version"),
                planned_usd=record["estimated_usd"], preview_planned_usd=preview.get("estimated_usd"),
                run=summarize(cells, interval), providers=by_provider, corrections=corrections)


def accuracy(db, manifest):
    result = dict(version=1, command="accuracy", run_id=manifest["run_id"], status="unavailable",
                  invocations=[], unlinked_attempts=0)
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "forecasts" not in tables:
        result["unlinked_attempts"] = db.execute(
            "SELECT count(*) FROM attempts WHERE dispatched_at IS NOT NULL").fetchone()[0]
        return result
    stops = defaultdict(set)
    if "forecast_stops" in tables:
        for fid, job in db.execute("SELECT forecast_id, job_id FROM forecast_stops"):
            stops[fid].add(job)
    attempts = defaultdict(list)
    rows = db.execute("""SELECT a.attempt_id, a.forecast_id, a.job_id, a.active_revision, a.dispatched_at,
                                a.reason, e.state AS exposure, e.cost_usd, e.accounting
                         FROM attempts a LEFT JOIN exposures e USING(attempt_id, job_id)
                         WHERE a.dispatched_at IS NOT NULL ORDER BY a.rowid""")
    for row in rows:
        attempts[row["forecast_id"], row["job_id"]].append(row)
        result["unlinked_attempts"] += 1
    for saved in db.execute("SELECT * FROM forecasts ORDER BY forecast_id"):
        record = json.loads(saved["payload"])
        # Empty invocations retain their journal reference without adding a duplicate score.
        if (record.get("origin") != "pre_dispatch" or record.get("run_id") != manifest["run_id"]
                or record.get("revision") != saved["revision"] or record.get("command") != saved["command"]
                or not record.get("targets")):
            continue
        invocation = _invocation(saved, record, attempts, stops[saved["forecast_id"]])
        result["invocations"].append(invocation)
        result["unlinked_attempts"] -= invocation["run"]["attempts"]
        result["status"] = "available"
    return result


def publish_accuracy(db, directory, campaign, *, update_history=True):
    """Optional accuracy publication never undoes a dispatch, reconciliation or projection."""
    try:
        report = accuracy(db, campaign.manifest)
    except _UNAVAILABLE:
        return dict(status="unavailable", reason="score_failed")
    if update_history and campaign.manifest["transport_mode"] == "direct" and report["invocations"]:
        try:
            remember(report, db, campaign)
        except _UNAVAILABLE:
            report["history_warning"] = "Could not update recent forecast accuracy."
    try:
        save_summary(directory / FILE, report)
    except _UNAVAILABLE:
        report["file_warning"] = "Could not save the accuracy projection."
    return report
