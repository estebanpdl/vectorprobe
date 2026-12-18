"""Compatibility of attempt measurements for usage forecasting, independent of capabilities."""

from dataclasses import dataclass, replace
from datetime import date
from functools import cache
import re

from .gateway_search_prices import search_price
from ..configuration.settings import ENDPOINTS
from ..knowledge.metering import SEARCH_UNITS
from ..knowledge.observations import canonical, scope, setup_condition
from ..providers.openrouter.catalog import BUNDLED, read_snapshot


# Only direct, tool-free normalized input and aggregate output have a common unit.
# Provider-specific writes, native searches, proxies and gateway routes stay separate.
TOKEN_FAMILIES = {
    "openai": "direct_tokens",
    "anthropic": "direct_tokens",
    "gemini": "direct_tokens",
    "mistral": "direct_tokens",
    "xai": "direct_tokens",
}


@dataclass(frozen=True)
class Profile:
    provider: str
    model: str
    route: str | None
    setup: str
    controls: str
    search: bool
    search_setup: str | None
    options: str | None
    engine: str | None
    unit: str | None

    def off(self):
        return replace(self, search=False, search_setup=None, options=None, engine=None, unit=None)

    def keys(self):
        """Only the exact key keeps sampling controls, geography and requested route policy."""
        common = self.route, self.search, self.engine, self.unit
        yield ("setup", self.setup, self.search_setup, *common)
        compatible = self.controls, self.options, *common
        yield ("model", self.provider, self.model, *compatible)
        yield ("provider", self.provider, *compatible)
        if not self.search and self.provider in TOKEN_FAMILIES:
            yield ("compatible_history", TOKEN_FAMILIES[self.provider], *compatible)


def _profile(record, route, engine):
    condition = record["condition"]
    search = condition["web_search"]
    generation = condition["generation"]
    # Preserve reasoning budgets and response limits even when relaxing sampling settings.
    material = {k: v for k, v in generation.items() if k not in ("temperature", "top_p")}
    enabled = condition["enabled"]
    controls = canonical([enabled if enabled is not None else condition["reasoning"],
                          condition["effort"], condition["reasoning_controls"], material])
    search_keys = ("location", "location_fields", "search_options")
    base = {k: v for k, v in setup_condition(record).items() if k not in (*search_keys, "web_search")}
    identity = ("provider", "model", "route", "endpoint", "api_version", "adapter")
    setup = canonical([*(record[k] for k in identity), base])
    options = {k: v for k, v in condition["search_options"].items() if k != "engine"}
    return Profile(record["provider"], record["model"], route, setup, controls, search,
                   canonical([condition[k] for k in search_keys]) if search else None,
                   canonical(options) if search else None, engine if search else None,
                   SEARCH_UNITS[record["provider"]] if search else None)


def _standard(record):
    provider = record["provider"]
    return ((record["endpoint"], record["api_version"]) == ENDPOINTS[provider]
            and record["adapter"] == f"{provider}-direct/1"
            and (provider == "openrouter" or record.get("route") is None))


def target_profile(request):
    record = scope(request)
    if not _standard(record) or request.get("region"):
        return None
    engine = None
    route = record["route"]
    if record["provider"] == "openrouter":
        if not route:
            return None
        route = route.casefold()
        if record["condition"]["web_search"]:
            engine = search_price(request, {}).engine
    return _profile(record, route, engine)


@cache
def _endpoint_names():
    """Resolve display names from the bundled listing without consulting a mutable catalog."""
    names = {}
    for model in read_snapshot(BUNDLED)["models"].values():
        for endpoint in model["endpoints"]:
            names.setdefault(endpoint["tag"].casefold(), set()).add(endpoint["provider"].casefold())
    return {tag: next(iter(values)) for tag, values in names.items() if len(values) == 1}


def _gateway_route(row):
    condition = row["condition"]
    allowed = condition["allowed_routes"]
    served = row["served_route"]
    if served:
        tags = allowed or [row["route"]]
        return served.casefold() if any(tag and tag.casefold() == served.casefold() for tag in tags) else None

    # Even a single-member fallback pool sends allow_fallbacks. A provider
    # name alone cannot identify which endpoint served a pooled request.
    route, provider = row["route"], row["served_provider"]
    if not route or not provider or condition["allow_fallbacks"] or len(allowed) != 1:
        return None
    tag = route.casefold()
    if allowed[0].casefold() != tag:
        return None
    name = provider.casefold()
    return tag if name == tag.partition("/")[0] or name == _endpoint_names().get(tag) else None


def _served_route(row):
    """A fallback can donate to its evidenced route only."""
    provider = row["provider"]
    if provider == "openrouter":
        return _gateway_route(row)
    served = row["served_route"]
    endpoints = {row["endpoint"]}
    if provider == "gemini":
        endpoints.add(f'{row["endpoint"]}/{row["model"]}:generateContent')
    if served in endpoints and row["served_provider"] == provider:
        return "direct"
    return None


def _matches_model(row):
    model, served = row["model"], row["attempt"]["served_model"]
    if not served or served == model or re.fullmatch(re.escape(model) + r"-\d{4}-?\d{2}-?\d{2}", served):
        return True
    # A verified gateway endpoint can expand the requested MMDD release to YYYYMMDD.
    stem, _, suffix = model.rpartition("-")
    if row["provider"] != "openrouter" or not stem or not re.fullmatch(r"[0-9]{4}", suffix):
        return False
    if not re.fullmatch(re.escape(stem) + r"-[0-9]{4}" + suffix, served):
        return False
    try:
        date.fromisoformat(served[-8:])
    except ValueError:
        return False
    return True


def donor_profile(row, *, include_unresolved=False):
    """Optionally retain an unresolved gateway profile solely to flag incomplete metering."""
    if row.get("version") != 2 or row.get("kind") != "api" or row.get("outcome") != "accepted":
        return None
    attempt = row["attempt"]
    if (attempt["delivery"] != "received" or attempt["outcome"] != "answered"
            or row["cost_kind"] == "fixture" or not _standard(row)):
        return None
    served = _served_route(row)
    if not served or not _matches_model(row):
        return None
    provider = row["provider"]
    condition, search = row["condition"], attempt["search"]
    if search["unit"] != SEARCH_UNITS[provider]:
        return None
    engine = search["engine"]
    if not condition["web_search"]:
        if (search["observed"] in ("used", "failed") or search["count"] or search["proxy_count"]
                or search["basis"] in ("conflict", "partial") or engine):
            return None
    elif provider == "openrouter":
        pinned = condition["search_options"].get("engine")
        if engine is None and search["observed"] == "not_used" and search["count"] == 0:
            engine = pinned
        if engine is None and not include_unresolved:
            return None
        if engine and pinned and engine != pinned:
            return None
    return _profile(row, served if provider == "openrouter" else None, engine)


def _cache_split(provider, tokens):
    total, cached = tokens["input"], tokens["cached_input"]
    written = tokens["cache_write"]
    if total is None or cached is None or cached > total:
        return False
    if written:
        short, long = tokens["write_short"], tokens["write_long"]
        if provider == "openrouter":
            if short != written or long is not None:
                return False
        elif short is None or long is None or short + long != written:
            return False
    ordinary = tokens["billable_input"]
    if written is None and ordinary is None:
        return False
    remainder = total - cached - (written or 0)
    return remainder >= 0 and (ordinary is None or ordinary == remainder)


def metrics(sample):
    """Fields usable from this one receipt. Missing components never borrow another row's values."""
    tokens, search = sample.tokens, sample.search
    result = set()
    if tokens["input"] is not None:
        if sample.baseline:
            result.add("search_input")
        elif sample.heuristic:
            result.add("input_ratio")
    if tokens["output"] is not None:
        result.add("output")
        if tokens["reasoning"] is not None:
            result.add("reasoning")
    for field in ("cached_input", "cache_write", "write_short", "write_long"):
        if tokens[field] is not None:
            result.add(field)
    if _cache_split(sample.row["provider"], tokens):
        result.add("cache")
    if sample.row["condition"]["web_search"]:
        if search["basis"] != "conflict" and search["observed"] in ("used", "not_used"):
            result.add("search_use")
        if search["count"] is not None and search["basis"] in ("reported", "actions", "non_use"):
            result.add("search_units")
        if search["basis"] == "proxy" and search["proxy_count"] is not None:
            result.add("proxy_count")
        if search["engine"] == "exa" and search["billed_extra_results"] is not None:
            result.add("billed_extra_results")
    return result


def bundle_issues(profile, sample, fields):
    """Metering gaps veto a whole population, never just the receipts that used a tool."""
    if not profile.search:
        return ()
    issues = []
    if "search_use" not in fields:
        issues.append("unknown_search_use")
    if "search_units" not in fields:
        issues.append("partial_search_actions" if sample.search["basis"] == "partial" else "unknown_search_units")
    if profile.engine == "exa" and "billed_extra_results" not in fields:
        issues.append("unitemized_exa_results")
    return tuple(issues)


def bundle_candidate(profile, sample, fields):
    """Keep billing assumptions local to draws and preserve all search metering gaps."""
    issues = bundle_issues(profile, sample, fields)
    tokens = sample.tokens
    assumption = None
    if (profile.provider == "gemini" and tokens["input"] is not None
            and tokens["billable_input"] == tokens["input"]
            and all(tokens[k] is None for k in ("cached_input", "cache_write", "write_short", "write_long"))):
        assumption = "gemini_omitted_cache_read_assumed_zero"
    if not issues and ("output" not in fields or ("cache" not in fields and not assumption)):
        return None
    if issues or assumption:
        return replace(sample, bundle_issues=issues, cache_read_assumption=assumption)
    return sample
