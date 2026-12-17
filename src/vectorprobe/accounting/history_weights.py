"""Recency and diversity of observed usage at one forecast cutoff."""

from bisect import bisect_left
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from fractions import Fraction
from functools import cached_property
from math import fsum, isclose


# Upper bounds in combined prompt and system UTF-8 bytes, followed by an open band.
BAND_VERSION = 1
BYTE_LIMITS = (128, 512, 2048, 8192)
HALF_LIFE_DAYS = 30


def band(byte_count):
    return bisect_left(BYTE_LIMITS, byte_count)


@dataclass(frozen=True)
class Minimum:
    effective: int
    prompts: int
    campaigns: int


MINIMUMS = {
    "setup": Minimum(8, 3, 2),
    "model": Minimum(20, 5, 2),
    "provider": Minimum(50, 5, 2),
    "compatible_history": Minimum(100, 5, 2),
}


PREVIEW_THRESHOLDS = (4, 10, 25, 50)


def minimums(counts):
    """Vary effective support without weakening the prompt or campaign requirements."""
    return {key: Minimum(n, m.prompts, m.campaigns)
            for (key, m), n in zip(MINIMUMS.items(), counts, strict=True)}


@dataclass(frozen=True)
class Coverage:
    basis: str | None
    evaluated_basis: str
    raw_count: int
    effective_count: float
    prompt_count: int
    campaign_count: int
    earliest: str | None
    latest: str | None
    earliest_receipt: str | None
    latest_receipt: str | None
    language: str
    length_band: int
    language_fallback: bool
    length_fallback: bool
    band_version: int = BAND_VERSION
    bundle_issues: tuple[str, ...] = ()
    bundle_assumptions: tuple[str, ...] = ()


@dataclass(frozen=True)
class Baseline:
    kind: str
    tokens: int
    receipt: str | None = None
    coverage: Coverage | None = None


@dataclass(frozen=True)
class Sample:
    row: dict
    instant: datetime
    length_band: int
    heuristic: int
    baseline: Baseline | None = None
    bundle_issues: tuple[str, ...] = ()
    cache_read_assumption: str | None = None

    @property
    def tokens(self):
        tokens = self.row["attempt"]["tokens"]
        return tokens | {"cached_input": 0} if self.cache_read_assumption else tokens

    @property
    def search(self):
        return self.row["attempt"]["search"]

    @property
    def residual(self):
        if self.tokens["input"] is None:
            return None
        return self.tokens["input"] - self.baseline.tokens if self.baseline else 0


@dataclass(frozen=True)
class Cluster:
    campaign: str
    prompt_digest: str
    weight: float
    members: tuple[Sample, ...]
    weights: tuple[float, ...]


@dataclass(frozen=True)
class Pool:
    coverage: Coverage
    clusters: tuple[Cluster, ...]

    @cached_property
    def median_ratio(self):
        """Lower weighted median of search-off input divided by its own heuristic."""
        ratios = sorted((Fraction(sample.tokens["input"], sample.heuristic), weight)
                        for cluster in self.clusters
                        for sample, weight in zip(cluster.members, cluster.weights, strict=True))
        if not ratios:
            return None
        halfway = fsum(c.weight for c in self.clusters) / 2
        cumulative = 0
        for ratio, weight in ratios:
            cumulative += weight
            if cumulative >= halfway:
                return ratio
        return ratios[-1][0]


def _recency(instant, cutoff):
    age_days = (cutoff - instant).total_seconds() / 86400
    return 2 ** (-age_days / HALF_LIFE_DAYS)


def _clusters(samples, cutoff):
    grouped = defaultdict(dict)
    for sample in samples:
        row = sample.row
        # Copies count in raw coverage, but each receipt participates in the draw only once.
        grouped[row["campaign"], row["attempt"]["prompt_digest"]][row["receipt"]] = sample
    for (campaign, prompt), receipts in sorted(grouped.items()):
        members = tuple(receipts[k] for k in sorted(receipts))
        newest = max(sample.instant for sample in members)
        weight = _recency(newest, cutoff)
        relative = [_recency(sample.instant, newest) for sample in members]
        scale = weight / fsum(relative)
        yield Cluster(campaign, prompt, weight, members, tuple(w * scale for w in relative))


def pool(samples, cutoff, basis, minimum, language, length_band, *, bundle=False):
    clusters = tuple(_clusters(samples, cutoff))
    prompts = len({c.prompt_digest for c in clusters})
    campaigns = len({c.campaign for c in clusters})
    # A common scaling factor cancels and avoids squaring tiny absolute weights.
    peak = max((c.weight for c in clusters), default=0)
    weights = [c.weight / peak for c in clusters] if peak else []
    effective = fsum(weights) ** 2 / fsum(w * w for w in weights) if weights else 0.0
    enough = effective >= minimum.effective or isclose(effective, minimum.effective, rel_tol=1e-14)
    issues = tuple(sorted({issue for s in samples for issue in s.bundle_issues})) if bundle else ()
    assumptions = {s.cache_read_assumption for s in samples if s.cache_read_assumption} if bundle else set()
    qualifies = not issues and enough and prompts >= minimum.prompts and campaigns >= minimum.campaigns
    times = [(s.instant.isoformat(), s.row["receipt"]) for s in samples]
    earliest, first = min(times, default=(None, None))
    latest, last = max(times, default=(None, None))
    coverage = Coverage(
        basis if qualifies else None, basis, len(samples), effective, prompts, campaigns,
        earliest, latest, first, last,
        language, length_band, any(s.row["attempt"]["language"] != language for s in samples),
        any(s.length_band != length_band for s in samples),
        bundle_issues=issues, bundle_assumptions=tuple(sorted(assumptions)),
    )
    return Pool(coverage, clusters if qualifies else ())
