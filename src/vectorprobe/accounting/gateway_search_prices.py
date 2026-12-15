"""Resolve search tariffs against the options frozen for a gateway request."""

from dataclasses import dataclass

from ..providers.openrouter.search import native_support, saved_options
from ..model_metadata.rules import resolve


@dataclass(frozen=True)
class SearchPrice:
    engine: str | None
    base_usd: str | None
    extra_usd: str | None = None
    extra_results: int = 0
    uses: int | None = None
    issues: tuple[str, ...] = ()


def search_price(request, entry, *, reported_engine=None):
    options = saved_options(request.get("wire")) if "wire" in request else request.get("search_options")
    options = options or {}
    facts = request.get("gateway_endpoint") or {}
    pinned = options.get("engine")
    engine = reported_engine or pinned
    issues = []
    if not engine:
        support = native_support(facts, request["model"], request.get("model_rules"))
        engine = {True: "native", False: "exa", None: None}[support]
    if not pinned:
        issues.append("search engine is selected by gateway policy")
    uses = options.get("max_uses")
    if type(uses) is not int or uses < 1:
        uses = None
        issues.append("search has no enforced invocation limit")
    results = options.get("max_results")
    tariff = entry.get("openrouter_search")
    if engine == "native":
        if not resolve("openrouter", request["model"], request.get("model_rules")).get("native_max_uses"):
            issues.append("native provider does not enforce max_uses")
        # The endpoint listing can publish its own search-unit rate. Native
        # tool execution and billing units vary across model providers.
        native_rate = facts.get("published_prices", {}).get("web_search") if tariff else None
        if native_support(facts, request["model"], request.get("model_rules")) is not True:
            issues.append("native search billing is unverified for the selected endpoint")
        return SearchPrice(engine, native_rate, uses=uses, issues=tuple(issues))
    if engine != "exa":
        return SearchPrice(engine, None, issues=tuple(issues))
    mode = options.get("mode", "auto")
    if results is None:
        issues.append("search has no explicit per-call result limit")
    if tariff:
        result_count = results or tariff["default_results"]
        return SearchPrice(engine, tariff["exa_usd_per_call"].get(mode), tariff["usd_per_extra_result"],
                           max(0, result_count - tariff["included_results"]), uses, tuple(issues))
    if (entry.get("search_engine") == "exa" and entry.get("enforced_search_unit") == "invocation"
            and pinned == "exa" and mode == "fast" and results == 1):
        return SearchPrice(engine, entry.get("usd_per_search"), uses=uses, issues=tuple(issues))
    return SearchPrice(engine, None, uses=uses, issues=tuple(issues))
