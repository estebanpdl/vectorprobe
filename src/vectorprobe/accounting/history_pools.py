"""Build reusable forecast pools from a private, cutoff-bounded attempt snapshot."""

from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from math import ceil

from .history_compatibility import bundle_issues, donor_profile, metrics, target_profile
from .history_weights import MINIMUMS, Baseline, Coverage, Pool, Sample, band, pool
from .pricing import prompt_input


@dataclass(frozen=True)
class Calibration:
    heuristic: int
    ratio: float | None
    tokens: int
    coverage: Coverage


@dataclass(frozen=True)
class Selection:
    calibration: Calibration
    metrics: dict[str, Pool]

    @property
    def bundle(self):
        return self.metrics["bundle"]


def _pair_key(profile, row):
    attempt = row["attempt"]
    return (row["campaign"], attempt["query_digest"], attempt["prompt_digest"],
            attempt["language"], attempt["repetition_index"], profile.off(),
            (row["served_provider"] or "").casefold())


def _candidates(rows, cutoff, catalog):
    allowances = {(r["provider"], r["model"], r["route"]): r for r in catalog.get("input_allowances", ())}
    for row in rows:
        if row.get("version") != 2:
            continue
        instant = datetime.fromisoformat(row["observed_at"]).astimezone(timezone.utc)
        if instant > cutoff:
            continue
        profile = donor_profile(row, include_unresolved=True)
        if profile is None:
            continue
        attempt = row["attempt"]
        size = attempt["prompt_bytes"] + attempt["system_bytes"]
        allowance = allowances.get((profile.provider, profile.model, profile.route or "direct"))
        yield profile, Sample(row, instant, band(size), prompt_input(size, allowance))


class HistoryPools:
    """No store reads or clock access. Reuse one instance per training set, cutoff and catalog."""

    def __init__(self, rows, cutoff, catalog, *, minimums=None):
        if cutoff.utcoffset() is None:
            raise ValueError("A forecast cutoff must include a UTC offset")
        self.cutoff = cutoff.astimezone(timezone.utc)
        self.minimums = dict(MINIMUMS)
        if minimums is not None:
            self.minimums.update(minimums)
        self._index = defaultdict(list)
        self._cache = {}
        pairs, searches = {}, []
        for profile, sample in _candidates(rows, self.cutoff, catalog):
            if profile.search and profile.provider == "openrouter" and profile.engine is None:
                # Do not let only the calls with identifiable engines define the outcome mix.
                # A pin limits which populations are affected. No engine gains an observation.
                pinned = sample.row["condition"]["search_options"].get("engine")
                gap = replace(sample, bundle_issues=("unverified_search_engine",))
                for engine in ((pinned,) if pinned else ("exa", "native")):
                    for key in replace(profile, engine=engine).keys():
                        self._index[key, "bundle"].append(gap)
                continue
            if profile.search:
                searches.append((profile, sample))
                continue
            self._add(profile, sample)
            if sample.tokens["input"] is not None:
                key = _pair_key(profile, sample.row)
                previous = pairs.get(key)
                order = sample.instant, sample.row["receipt"]
                if previous is None or order > (previous.instant, previous.row["receipt"]):
                    pairs[key] = sample

        # Finish indexing the off arm before estimating any unpaired donor's baseline.
        for profile, sample in searches:
            other = pairs.get(_pair_key(profile, sample.row))
            if other:
                baseline = Baseline("paired", other.tokens["input"], other.row["receipt"])
            else:
                calibration = self._calibrate(profile, sample.row["attempt"]["language"],
                                              sample.length_band, sample.heuristic)
                kind = "calibrated" if calibration.ratio is not None else "heuristic"
                baseline = Baseline(kind, calibration.tokens, coverage=calibration.coverage)
            self._add(profile, replace(sample, baseline=baseline))

    def _add(self, profile, sample):
        fields = metrics(sample)
        # Check metering across the same candidate group used for the draw.
        # A gap must survive widening from setup to model or provider.
        issues = bundle_issues(profile, sample, fields)
        if issues or {"output", "cache"} <= fields:
            fields.add("bundle")
        if issues:
            sample = replace(sample, bundle_issues=issues)
        for key in profile.keys():
            for metric in fields:
                if key[0] == "compatible_history" and (
                        metric in ("cache_write", "write_short", "write_long")
                        or (metric in ("bundle", "cache") and sample.tokens["cache_write"])):
                    # Cache write lifetime classes are not portable between providers.
                    continue
                self._index[key, metric].append(sample)

    def _lookup(self, key, metric, language, length_band, local_only=False):
        cache_key = key, metric, language, length_band, local_only
        if cache_key in self._cache:
            return self._cache[cache_key]
        basis = key[0]
        candidates = self._index.get((key, metric), ())
        nearby = [s for s in candidates if abs(s.length_band - length_band) <= 1]
        local = [s for s in nearby if s.row["attempt"]["language"] == language]
        same_band = [s for s in nearby if s.length_band == length_band]
        exact = [s for s in local if s.length_band == length_band]
        groups = [exact]
        if len(local) > len(exact):
            groups.append(local)
        if not local_only and len(nearby) > len(local):
            if len(exact) < len(same_band) < len(nearby):
                groups.append(same_band)
            groups.append(nearby)
        for samples in groups:
            result = pool(samples, self.cutoff, basis, self.minimums[basis], language, length_band,
                          bundle=metric == "bundle")
            if result.coverage.basis:
                break
        self._cache[cache_key] = result
        return result

    def _select(self, profile, metric, language, length_band):
        if profile is None:
            return pool([], self.cutoff, "setup", self.minimums["setup"], language, length_band)
        keys = tuple(profile.keys())
        if metric == "input_ratio":
            # Prefer same-language evidence for this model to another language's exact setup.
            for key in keys[:2]:
                result = self._lookup(key, metric, language, length_band, local_only=True)
                if result.coverage.basis:
                    return result
        candidates = []
        for key in keys:
            result = self._lookup(key, metric, language, length_band)
            if result.coverage.basis:
                return result
            candidates.append(result)
        # Report the largest observed shortfall population without supplying draw candidates.
        return max(candidates, key=lambda p: (p.coverage.effective_count, p.coverage.raw_count))

    def _calibrate(self, profile, language, length_band, heuristic):
        evidence = self._select(profile.off() if profile else None, "input_ratio", language, length_band)
        ratio = evidence.median_ratio
        if ratio is None:
            return Calibration(heuristic, None, heuristic, evidence.coverage)
        return Calibration(heuristic, float(ratio), ceil(heuristic * ratio), evidence.coverage)

    def select(self, request, language, prices):
        """Select independent metric evidence and a single complete joint usage population."""
        profile = target_profile(request)
        size = sum(len((request.get(k) or "").encode("utf-8")) for k in ("prompt", "system_prompt"))
        length_band = band(size)
        heuristic = prompt_input(size, prices.get("input_allowance"))
        calibration = self._calibrate(profile, language, length_band, heuristic)
        fields = ["output", "reasoning", "cached_input", "cache", "bundle"]
        if request["provider"] in ("anthropic", "openai", "openrouter"):
            fields.extend(("cache_write", "write_short"))
            if request["provider"] != "openrouter":
                fields.append("write_long")
        if request["web_search"]:
            fields.extend(("search_input", "search_use", "search_units"))
            if request["provider"] == "gemini":
                fields.append("proxy_count")
            if profile and profile.engine == "exa":
                fields.append("billed_extra_results")
        selected = {metric: self._select(profile, metric, language, length_band) for metric in fields}
        return Selection(calibration, selected)
