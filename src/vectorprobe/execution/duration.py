"""Build a duration estimate from the selected work and the launch-time evidence snapshot."""

from collections import defaultdict
from dataclasses import asdict, dataclass
from decimal import Decimal
import sqlite3
from statistics import fmean

from .duration_schedule import Call, Schedule, Stage, Traffic
from .rate_limits import route_key
from ..accounting.pricing import total_usd
from ..knowledge import reliability
from ..knowledge.observations import scope


def traffic(db, campaign, now):
    """Capture read-only timing constraints, including starts from a preceding invocation."""
    current = Traffic()
    if not campaign.jobs:
        return current
    starts = db.execute("""SELECT job_id, coalesce(transport_started_at, dispatched_at) AS start
                           FROM attempts WHERE coalesce(transport_started_at, dispatched_at) > ?
                           ORDER BY start""", (now - 60,))
    for job_id, start in starts:
        provider = campaign.jobs[job_id].provider
        current.starts.setdefault(provider, []).append(start)
    current.cooldowns = dict(db.execute("SELECT provider, until_time FROM cooldowns"))
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='route_limits'").fetchone():
        current.routes = {k: (due, pause) for k, due, pause in
                          db.execute("SELECT route, retry_at, paused_until FROM route_limits")}
    current.ordinals = dict(db.execute("SELECT job_id, max(ordinal) FROM attempts GROUP BY job_id"))
    return current


def _profile(rows):
    times, waits = defaultdict(list), defaultdict(list)
    for row in rows:
        attempt = row["attempt"]
        seconds = reliability.latency(attempt)
        if seconds is not None:
            times[attempt["ordinal"]].append(seconds)

    chains, _, _ = reliability.completed_chains(rows)
    reached = defaultdict(int)
    for chain in chains:
        for ordinal, row in enumerate(chain, 1):
            reached[ordinal] += 1
            wait = row["attempt"]["wait_seconds"]
            if ordinal > 1 and wait is not None:
                waits[ordinal - 1].append(wait)
    return {i: Stage(fmean(times[i]) if times[i] else None,
                     reached[i + 1] / reached[i] if reached[i] else 0,
                     fmean(waits[i]) if waits[i] else None) for i in times.keys() | reached.keys()}


def _profiles(rows, calls):
    keys = {call.setup for call in calls}
    groups = defaultdict(list)
    for row in rows:
        key = reliability.setup_key(row)
        if key in keys:
            groups[key].append(row)
    return {key: _profile(group) for key, group in groups.items()}


def _blocked(cap, balance, quote, prepared):
    if cap is None or prepared:
        return False
    if quote.bound is None or quote.limits or balance.unknown:
        return True
    return total_usd((balance.settled, balance.reserved, quote.bound)) > Decimal(cap)


@dataclass(frozen=True)
class Prediction:
    report: dict
    schedule: Schedule | None


def predict(items, identities, quotes, rows, now, balance, *, proposal=None, launch=None):
    """A missing timing input must never invalidate a quote or prevent dispatch."""
    try:
        if proposal is not None:
            study, view = proposal
            operations = asdict(study.operations)
            providers = {t.provider: dict(max_in_flight=t.max_in_flight, requests_per_minute=t.requests_per_minute)
                         for t in study.targets}
            state = view.traffic or Traffic()
            cap = view.budget.get("max_usd") if view.transport == "direct" else None
        else:
            db, campaign, work = launch
            policy = campaign.manifest["policy"]
            operations, providers = policy["operations"], policy["providers"]
            state = traffic(db, campaign, now)
            cap = policy["budget"].get("max_usd") if campaign.manifest["transport_mode"] == "direct" else None
        calls = []
        for i, ((_, req, _), (key, _), quote) in enumerate(zip(items, identities, quotes, strict=True)):
            intent = work[i] if launch else None
            prepared = bool(intent and intent.prepared_id)
            ordinal = state.ordinals.get(key, 0) + int(not prepared)
            limit = campaign.jobs[key].normal_limit if launch else operations["max_attempts"]
            if intent and intent.resend_of:
                limit = ordinal
            calls.append(Call(key, req["provider"], route_key(req), reliability.setup_key(scope(req)), limit,
                              ordinal, intent.due if intent else 0, intent.reason if intent else "initial",
                              _blocked(cap, balance, quote, prepared)))
        plan = Schedule(operations, providers, state, calls, _profiles(rows, calls), now)
        return Prediction(plan.estimate(), plan)
    except (ArithmeticError, LookupError, OSError, RuntimeError, TypeError, ValueError, sqlite3.Error):
        return Prediction(dict(version=1, status="unavailable", calls=len(items), seconds=None,
                               scheduled_attempts=0, scheduled_seconds=None, request_seconds=None,
                               scheduler_wait_seconds=None, deferred={}, missing_timing=None,
                               expected_retries=None, scenarios=0), None)
