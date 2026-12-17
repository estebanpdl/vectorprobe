"""Chronological splits and search overhead checks for historical reconstructions."""

from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from statistics import median


def utc(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    if value.utcoffset() is None:
        raise ValueError("Historical evidence requires a time zone")
    return value.astimezone(timezone.utc)


@dataclass(frozen=True)
class Observation:
    """A version of a receipt. Corrections carry their own availability time."""

    row: dict
    available_at: datetime | None = None
    prompt_family: str | None = None

    @property
    def known(self):
        observed = utc(self.row["observed_at"])
        return max(observed, utc(self.available_at)) if self.available_at is not None else observed

    @property
    def family(self):
        return self.prompt_family or self.row["attempt"]["prompt_digest"]

    @property
    def dispatched(self):
        return utc(self.row["attempt"]["dispatched_at"])


@dataclass(frozen=True)
class Fold:
    campaign: str
    cutoff: datetime
    held: tuple[Observation, ...]
    training: tuple[Observation, ...]
    excluded_campaigns: frozenset[str]
    held_families: frozenset[str]
    exclude_families: bool
    exclusions: dict[str, int]


def latest(observations):
    """Choose one known version per dispatch, independent of the order of input files."""
    records = {}
    for observation in observations:
        row = observation.row
        key = row["receipt"]
        prior = records.get(key)
        if prior is None or observation.known > prior.known:
            records[key] = observation
        elif observation.known == prior.known and observation != prior:
            raise ValueError("Conflicting versions of a receipt at the same instant")
    return tuple(records[k] for k in sorted(records))


def split(observations, campaign, *, related=(), exclude_families=False):
    """Reconstruct the first selection without using later knowledge to update earlier versions."""
    observations = tuple(observations)
    targets = [o for o in observations if o.row["campaign"] == campaign]
    if not targets:
        raise ValueError("No marked dispatches for this campaign")
    cutoff = min(o.dispatched for o in targets)
    excluded = frozenset((campaign, *related))
    embargo = [o for o in observations if o.row["campaign"] in excluded]
    families = frozenset(o.family for o in embargo)
    digests = {o.row["attempt"]["prompt_digest"] for o in embargo}
    jobs = {o.row["attempt"]["job_id"] for o in embargo}
    receipts = {o.row["receipt"] for o in embargo}
    receipts.update(o.row["attempt"]["previous_attempt_id"] for o in embargo
                    if o.row["attempt"]["previous_attempt_id"])
    counts = Counter()
    eligible = []
    for obs in observations:
        row, attempt = obs.row, obs.row["attempt"]
        if row["campaign"] in excluded:
            counts["held_or_related"] += 1
        elif (row["receipt"] in receipts or attempt["job_id"] in jobs
              or attempt["previous_attempt_id"] in receipts):
            counts["linked"] += 1
        elif obs.known >= cutoff or obs.dispatched >= cutoff:
            counts["not_yet_known"] += 1
        else:
            eligible.append(obs)
    versions = latest(eligible)
    counts["copies_or_superseded"] = len(eligible) - len(versions)
    training = tuple(o for o in versions if not exclude_families
                     or (o.family not in families and o.row["attempt"]["prompt_digest"] not in digests))
    counts["held_prompt_family"] = len(versions) - len(training)
    return Fold(campaign, cutoff, latest(targets), training, excluded, families, exclude_families, dict(counts))


def nearest(values):
    """Return the two nearest-rank endpoints of a central 80 percent interval."""
    ordered = sorted(values)
    if not ordered:
        return None, None
    n = len(ordered)
    return ordered[(n - 1) // 10], ordered[(9 * n - 1) // 10]


def paired_overhead(observations):
    """Descriptive on-minus-off input differences, independent of price and forecast support."""
    arms = defaultdict(dict)
    for obs in sorted(latest(observations), key=lambda o: (o.known, o.row["receipt"])):
        row, attempt = obs.row, obs.row["attempt"]
        if attempt["outcome"] != "answered" or attempt["tokens"]["input"] is None:
            continue
        key = (row["campaign"], row["provider"], row["model"], attempt["query_digest"],
               attempt["language"], attempt["prompt_digest"], row["condition"]["reasoning"],
               attempt["repetition_index"], row["route"], row["served_provider"])
        arms[key][row["condition"]["web_search"]] = attempt["tokens"]["input"]
    groups = defaultdict(list)
    for key, arm in arms.items():
        if len(arm) == 2:
            groups[key[1]].append((key[0], key[5], arm[True] - arm[False]))
    result = {}
    for provider, pairs in sorted(groups.items()):
        values = [p[2] for p in pairs]
        low, high = nearest(values)
        result[provider] = dict(pairs=len(pairs), campaigns=len({p[0] for p in pairs}),
                                prompt_texts=len({p[1] for p in pairs}), p10=low, median=median(values), p90=high)
    return result
