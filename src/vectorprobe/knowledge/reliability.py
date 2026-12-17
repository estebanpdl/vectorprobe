"""Dispatch outcomes, measured transport times and observed automatic retry chains."""

from collections import Counter, defaultdict
from datetime import datetime
from math import ceil, isfinite
from statistics import median

from .observations import canonical


# Only these adapters currently normalize an explicit refusal signal.
_REFUSAL_PROVIDERS = {"openai", "anthropic", "openrouter"}
_OUTCOMES = ("answered", "rejected", "transient", "refused", "filtered", "terminal_error",
             "other_error", "incomplete", "truncated", "parse_error", "tool_error",
             "route_mismatch", "missing", "unsent")
_SETUP = ("provider", "model", "route", "endpoint", "api_version", "adapter", "condition")


def _outcome(row):
    attempt = row["attempt"]
    if attempt["delivery"] != "received":
        return attempt["delivery"]
    if attempt["outcome"] != "received_error":
        return attempt["outcome"]
    if row["outcome"] == "rejected" and row["control"]:
        return "rejected"
    return {"transient": "transient", "terminal": "terminal_error"}.get(attempt["error_class"], "other_error")


def _rate(count, denominator, evidence):
    availability = "none" if not evidence else "complete" if evidence == denominator else "partial"
    return dict(count=count, denominator=denominator, evidence_n=evidence, availability=availability,
                pct=round(100 * count / evidence, 4) if evidence else None)


def _dispatch_rate(count, attempts, evidence):
    # Keep the all-dispatch headline separate from the rate among measurable attempts.
    return _rate(count, attempts, evidence) | {
        "dispatch_pct": round(100 * count / attempts, 4) if evidence else None,
    }


def _seconds(value):
    return type(value) in (int, float) and isfinite(value) and value >= 0


def _distribution(values, total):
    values = sorted(values)
    n = len(values)
    return dict(count=n, missing=total - n, p50=median(values) if n else None,
                p90=values[ceil(n * 0.9) - 1] if n else None)


def latency(attempt):
    # The elapsed value comes from a monotonic clock. Dispatch and receipt
    # timestamps alone cannot separate transport time from local scheduling.
    start = attempt["transport_started_at"]
    value = attempt["latency_seconds"]
    if not start or not _seconds(value):
        return None
    if datetime.fromisoformat(start) < datetime.fromisoformat(attempt["dispatched_at"]):
        return None
    return value


def _complete(chain):
    """Demand a contiguous automatic chain and an observed end to retry eligibility."""
    previous = None
    for ordinal, row in enumerate(chain, 1):
        attempt = row["attempt"]
        if (attempt["ordinal"] != ordinal or attempt["previous_attempt_id"] != previous
                or attempt["delivery"] == "missing"
                or (ordinal == 1 and attempt["reason"] not in ("initial", "attempt_unsupported"))
                or (ordinal > 1 and attempt["reason"] != "retry")
                or (ordinal < len(chain) and attempt["error_class"] != "transient")):
            return False
        previous = row["receipt"]
    # A lone transient or a trailing transient might still be retried on resume.
    return chain[-1]["attempt"]["error_class"] != "transient"


def completed_chains(rows):
    """Return automatic chains, censored job count and explicit replacement count."""
    jobs = defaultdict(list)
    replacements = 0
    for row in rows:
        attempt = row["attempt"]
        if attempt["reason"] in ("resend_outcome_unknown", "resend_received_error", "retry_unsupported"):
            replacements += 1
            continue
        jobs[row["study_id"], row["campaign"], attempt["job_id"]].append(row)

    chains = []
    for chain in jobs.values():
        chain.sort(key=lambda row: row["attempt"]["ordinal"])
        if _complete(chain):
            chains.append(chain)
    return chains, len(jobs) - len(chains), replacements


def _retries(rows):
    chains, censored, replacements = completed_chains(rows)
    lengths, waits = Counter(map(len, chains)), []
    for chain in chains:
        for row in chain[1:]:
            wait = row["attempt"]["wait_seconds"]
            if _seconds(wait):
                waits.append(wait)

    complete = sum(lengths.values())
    retries = sum((length - 1) * n for length, n in lengths.items())
    by_ordinal = []
    remaining = complete
    for ordinal in range(1, max(lengths, default=0) + 1):
        repeated = remaining - lengths[ordinal]
        by_ordinal.append(dict(ordinal=ordinal, **_rate(repeated, remaining, remaining)))
        remaining = repeated
    return dict(completed_chains=complete, censored_chains=censored,
                explicit_replacements=replacements, retry_attempts=retries,
                repeat=_rate(complete - lengths[1], complete, complete), by_ordinal=by_ordinal,
                wait_seconds=_distribution(waits, retries))


def _summary(rows):
    n = len(rows)
    counts = Counter(_outcome(row) for row in rows)
    received = n - counts["missing"] - counts["unsent"]
    # A proven unsent failure can itself be normalized as transient. Keep
    # delivery buckets disjoint and expose the overlap in the rate breakdown.
    unsent = Counter(row["attempt"]["error_class"] for row in rows if row["attempt"]["delivery"] == "unsent")
    classified = received - counts["other_error"] + unsent["transient"] + unsent["local"] + unsent["terminal"]
    refusal_evidence = sum(row["attempt"]["delivery"] == "received" and
                           (row["provider"] in _REFUSAL_PROVIDERS or row["attempt"]["outcome"] == "refused")
                           for row in rows)
    timings = [latency(row["attempt"]) for row in rows]
    return dict(
        attempts=n, received=received, outcomes={name: counts[name] for name in _OUTCOMES},
        unsent_transient=unsent["transient"],
        rates=dict(rejected=_dispatch_rate(counts["rejected"], n, received),
                   transient=_dispatch_rate(counts["transient"] + unsent["transient"], n, classified),
                   refused=_dispatch_rate(counts["refused"], n, refusal_evidence)),
        latency_seconds=_distribution([t for t in timings if t is not None], n),
        retries=_retries(rows),
    )


def eligible(rows):
    """Only local v2 rows can attest to a direct dispatch marker."""
    return [r for r in rows if r["kind"] == "api" and r["version"] == 2 and r["attempt"]["dispatched_at"]]


def summarize(rows):
    return _summary(eligible(rows))


def setup_key(row):
    return canonical({k: row[k] for k in _SETUP})


def _setups(rows):
    groups = defaultdict(list)
    for row in rows:
        # Reliability follows the requested setup, including unsuccessful
        # attempts with no serving route. Capability attribution is separate.
        groups[setup_key(row)].append(row)
    return [{k: group[0][k] for k in _SETUP} | _summary(group) for _, group in sorted(groups.items())]


def report(rows):
    """Aggregate only measured fields. No attempt IDs or response text leave the ledger."""
    providers, models = defaultdict(list), defaultdict(lambda: defaultdict(list))
    for row in eligible(rows):
        providers[row["provider"]].append(row)
        models[row["provider"]][row["model"]].append(row)
    result = {}
    for provider, group in sorted(providers.items()):
        details = {name: _summary(items) | {"setups": _setups(items)}
                   for name, items in sorted(models[provider].items())}
        result[provider] = _summary(group) | {"models": details}
    return dict(version=1, attempts=sum(map(len, providers.values())), providers=result)
