"""Project one whole usage observation into the target request's units and limits."""

from dataclasses import dataclass

from .gateway_search_prices import search_price
from .history_compatibility import target_profile
from .pricing import quote
from ..knowledge.metering import SEARCH_UNITS
from ..model_metadata.rules import resolve
from ..planning.request_policy import effective_generation
from ..providers.openrouter.search import saved_options


_VISIBLE_LIMIT = {"gemini", "xai"}


@dataclass(frozen=True)
class _Limits:
    output: int | None = None
    thinking: int | None = None
    uses: int | None = None


@dataclass(frozen=True)
class Usage:
    input: int
    cached: int
    write_short: int
    write_long: int
    output: int
    reasoning: int | None
    search_use: str | None
    search_units: int | None
    search_unit: str | None
    engine: str | None
    billed_extra_results: int | None
    connector_tokens: int | None = None

    @property
    def ordinary(self):
        return self.input - self.cached - self.write_short - self.write_long

    @property
    def non_reasoning(self):
        return self.output - self.reasoning if self.reasoning is not None else None


def _allocate(total, tokens):
    """Scale four input classes by largest remainder, keeping their sum exact."""
    original = tokens["input"]
    if not original:
        return 0, 0, 0
    writes = tokens["cache_write"]
    parts = [tokens["cached_input"], (tokens["write_short"] or 0) if writes else 0,
             (tokens["write_long"] or 0) if writes else 0]
    parts.insert(0, original - sum(parts))
    split = [divmod(total * part, original) for part in parts]
    counts = [n for n, _ in split]
    order = sorted(range(len(parts)), key=lambda i: -split[i][1])
    for index in order[:total - sum(counts)]:
        counts[index] += 1
    return tuple(counts[1:])


def _invocation_limit(request, engine, options):
    if request["provider"] == "anthropic":
        return options.get("max_uses")
    if request["provider"] != "openrouter":
        return None
    limits = [options.get("max_tool_calls")]
    if engine == "exa" or (engine == "native" and resolve(
            "openrouter", request["model"], request.get("model_rules")).get("native_max_uses")):
        limits.append(options.get("max_uses"))
    return min((n for n in limits if type(n) is int and n > 0), default=None)


def _tighter(target, donor, observed):
    """A missing, dynamic or contradicted donor limit cannot justify cutting a receipt."""
    if (type(target) is int and type(donor) is int and 0 <= target < donor
            and observed is not None and observed <= donor):
        return target
    return None


def _bounded(value, maximum):
    return min(value, maximum) if value is not None and maximum is not None else value


def _output(provider, output, reasoning, maximum, thinking):
    if thinking is not None and thinking < 0:
        thinking = None
    if provider in _VISIBLE_LIMIT:
        # These limits apply to candidates or visible tokens. Unknown thoughts
        # cannot be subtracted from aggregate output to invent a visible count.
        if reasoning is None:
            ceiling = maximum + thinking if None not in (maximum, thinking) else None
            return _bounded(output, ceiling), None
        visible = _bounded(output - reasoning, maximum)
        reasoning = _bounded(reasoning, thinking)
        return visible + reasoning, reasoning
    if reasoning is not None:
        visible = output - reasoning
        reasoning = _bounded(reasoning, thinking)
        output = visible + reasoning
    output = _bounded(output, maximum)
    return output, _bounded(reasoning, output)


class DrawTarget:
    """Read a single selected price snapshot, including an already reserved tariff."""

    def __init__(self, request, prices, *, planning_quote=None):
        self.request = request
        self.prices = prices
        self.provider = request["provider"]
        self.search = request["web_search"]
        self.entry = prices.get("entry") or {}
        self.gateway = (search_price(request, self.entry)
                        if self.provider == "openrouter" and self.search else None)
        self.engine = self.gateway.engine if self.gateway else None
        options = {}
        if self.gateway:
            options = (saved_options(request["wire"]) if "wire" in request else request.get("search_options")) or {}
        elif self.search and self.provider == "anthropic":
            tools = (request.get("wire") or {}).get("tools", ())
            options = next((t for t in tools if t.get("name") == "web_search"), {})
        self.gateway_policy = self.gateway is not None and not options.get("engine")
        self.quote = planning_quote or quote(request, prices)
        self.limits = _Limits(self.quote.max_output, effective_generation(request).get("thinking_budget"),
                              _invocation_limit(request, self.engine, options))

    def limits_for(self, samples):
        """Keep only stricter limits supported by the entire eligible population."""
        maximum, thinking, uses = self.limits.output, self.limits.thinking, self.limits.uses
        visible = self.provider in _VISIBLE_LIMIT
        has_evidence = False
        for sample in samples:
            has_evidence = True
            row, tokens = sample.row, sample.tokens
            condition = row["condition"]
            generation = condition["generation"]
            if visible != (row["provider"] in _VISIBLE_LIMIT):
                maximum = None
            count = tokens["non_reasoning_output" if visible else "output"]
            maximum = _tighter(maximum, generation.get("max_output_tokens"), count)
            thinking = _tighter(thinking, generation.get("thinking_budget"), tokens["reasoning"])
            if uses is not None:
                requested = _invocation_limit(row, self.engine, condition["search_options"])
                uses = _tighter(uses, requested, sample.search["count"])
            if maximum is None and thinking is None and uses is None:
                return _Limits()
        return _Limits(maximum, thinking, uses) if has_evidence else _Limits()

    def _usage(self, inputs, output, reasoning, units, observed, extras, tokens=None, *, limits=_Limits()):
        recorded_units = units
        units = _bounded(units, limits.uses)
        # A request with tools can consume a full input window on each turn.
        # A billable action count need not count every intermediate turn.
        context = self.entry.get("input_limit")
        if context is not None:
            if not self.search or observed == "not_used":
                inputs = min(inputs, context)
            elif limits.uses is not None:
                inputs = min(inputs, context * (1 + limits.uses))
        cached, short, long = _allocate(inputs, tokens) if tokens else (0, 0, 0)
        output, reasoning = _output(self.provider, output, reasoning, limits.output, limits.thinking)
        if (self.engine == "exa" and self.entry.get("openrouter_search")
                and extras is not None and units != recorded_units):
            extras = min(extras, self.gateway.extra_results * units)
        return Usage(inputs, cached, short, long, output, reasoning, observed, units,
                     SEARCH_UNITS[self.provider] if self.search and self.provider != "gemini" else None,
                     self.engine, extras, tokens.get("connector") if tokens else None)

    def project(self, sample, calibration, *, limits=None):
        t, s = sample.tokens, sample.search
        inputs = max(0, calibration.tokens + sample.residual)
        if limits is None:
            limits = self.limits_for((sample,))
        return self._usage(inputs, t["output"], t["reasoning"], s["count"] if self.search else 0,
                           s["observed"] if self.search else None, s["billed_extra_results"], t, limits=limits)

    def _compatible_sample(self, cutoff):
        sample = self.prices.get("search_estimate")
        if (not self.search or not sample or sample.get("date") != "2026-11-30"
                or sample["date"] >= cutoff.date().isoformat() or sample["provider"] != self.provider
                or sample.get("engine") != self.engine or target_profile(self.request) is None):
            return False
        gateway = self.provider == "openrouter"
        route = self.request.get("route") if gateway else "direct"
        if gateway and not self.engine:
            return False
        if (sample["model"], sample["route"]) == (self.request["model"], route):
            return True
        return bool(sample.get("provider_fallback") and
                    (self.engine == "exa" if gateway else sample["route"] == route))

    def point(self, calibration, cutoff, allow_november):
        """No measured bundle. Keep a labelled point independent of the draw distribution."""
        sample = self.prices["search_estimate"] if allow_november and self._compatible_sample(cutoff) else None
        estimate = self.quote
        if self.search and not sample and self.prices.get("search_estimate"):
            estimate = quote(self.request, self.prices | {"search_estimate": None},
                             learned_tokens=self.quote.learned_tokens)
        inputs = estimate.expected_input
        if not self.search and calibration.ratio is not None:
            inputs = calibration.tokens
        units = _bounded(sample["searches"] if sample else estimate.expected_searches, self.limits.uses)
        if self.search and (self.provider == "gemini" or (self.gateway and not self.engine)):
            units = None
        extras = self.gateway.extra_results * units if self.engine == "exa" else None
        # The planning quote already applies the provider's output ceiling to a median.
        # Reapplying a requested thinking budget here can erase billed reasoning.
        limits = _Limits(uses=self.limits.uses) if estimate.learned_tokens else self.limits
        usage = self._usage(inputs, estimate.expected_output, estimate.expected_reasoning, units, None, extras,
                            limits=limits)
        return usage, sample
