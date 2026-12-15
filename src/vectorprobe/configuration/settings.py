"""Resolve per-model settings from shared, provider and exact-model tables."""

from dataclasses import dataclass, field
from urllib.parse import urlsplit

from .schema import StudyError, integer, number, strings, table, text
from ..model_metadata.family_rules import check_generation
from ..model_metadata.rules import overrides as rule_overrides
from ..providers.openrouter import search as gateway_search


# Endpoint and API identities shared by planning and the direct adapters.
ENDPOINTS = {
    "openai": ("https://api.openai.com/v1/responses", "v1"),
    "anthropic": ("https://api.anthropic.com/v1/messages", "2023-06-01"),
    "gemini": ("https://generativelanguage.googleapis.com/v1beta/models", "v1beta"),
    "xai": ("api.x.ai:443", "v1"),
    "mistral": ("https://api.mistral.ai/v1/conversations", "v1"),
    "openrouter": ("https://openrouter.ai/api/v1/responses", "v1"),
}
GENERATION_KEYS = {"max_output_tokens", "temperature", "top_p", "reasoning_effort", "thinking_level", "thinking_budget"}
REASONING_TABLES = {"reasoning_on": True, "reasoning_off": False}
SEARCH_KEYS = {
    "openai": {"search_context_size"},
    "anthropic": {"tool_version", "max_uses"},
    "gemini": set(),
    "xai": set(),
    "mistral": {"tool_version"},
    "openrouter": set(gateway_search.FIELDS),
}


@dataclass(frozen=True)
class Target:
    provider: str
    model: str
    endpoint: str
    api_version: str
    region: str | None
    route: str | None
    generation: dict
    search: dict
    requests_per_minute: int
    max_in_flight: int
    endpoint_explicit: bool = False
    zdr: bool | None = None
    price: dict | None = None
    allow_fallbacks: bool = False
    reasoning_settings: dict[bool, dict] = field(default_factory=dict)

    rules: dict = field(default_factory=dict)
    skip: tuple[dict, ...] = ()

    def generation_for(self, assignment: bool | None) -> dict:
        return self.generation | self.reasoning_settings.get(assignment, {})

    def skip_for(self, search, assignment, profile):
        axes = {"web_search": search, "reasoning": assignment, "search_location": profile}
        return next((rule for rule in self.skip if all(axes[k] == v for k, v in rule.items())), None)


def generation_settings(raw: dict, where: str, *, keys=GENERATION_KEYS) -> dict:
    values = table(raw, where, keys).copy()
    for key, value in values.items():
        field = f"{where}.{key}"
        if key == "max_output_tokens":
            values[key] = integer(value, field)
        elif key in ("temperature", "top_p"):
            values[key] = number(value, field, 2.0 if key == "temperature" else 1.0)
        elif key == "thinking_budget":
            if type(value) is not int or value < -1:
                raise StudyError(f"{field}: expected -1 or a nonnegative integer")
        elif key == "thinking_level":
            if text(value, field) not in {"minimal", "low", "medium", "high", "xhigh"}:
                raise StudyError(f"{field}: unrecognized Gemini thinking level")
        elif text(value, field) not in {"none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"}:
            raise StudyError(f"{field}: unrecognized reasoning effort")
    return values


def _reasoning_settings(opts, name, provider, model):
    settings = {}
    for section, enabled in REASONING_TABLES.items():
        if section not in opts:
            continue
        where = f"{name}.{section}"
        keys = GENERATION_KEYS if enabled else GENERATION_KEYS - {"thinking_level"}
        values = generation_settings(opts[section], where, keys=keys)
        effort = values.get("reasoning_effort")
        if enabled and effort == "none":
            raise StudyError(f"{where}.reasoning_effort: expected an enabled effort")
        if not enabled and effort not in (None, "none"):
            raise StudyError(f"{where}.reasoning_effort: expected 'none'")
        if "thinking_budget" in values:
            if enabled and values["thinking_budget"] == 0:
                raise StudyError(f"{where}.thinking_budget: zero disables thinking")
            if not enabled and (provider != "gemini" or values["thinking_budget"] != 0):
                raise StudyError(f"{where}.thinking_budget: only Gemini's zero budget can disable thinking")
        controls = {key: values[key] for key in ("reasoning_effort", "thinking_level", "thinking_budget") if key in values}
        try:
            check_generation(provider, model, controls)
        except StudyError as exc:
            raise StudyError(f"{where}: {exc}") from exc
        if values:
            settings[enabled] = values
    return settings


def search_settings(raw: dict, provider: str, where: str) -> dict:
    values = table(raw, where, SEARCH_KEYS[provider]).copy()
    if provider == "openrouter":
        gateway_search.validate_options(values, where)
        return values
    for key, value in values.items():
        if key == "max_uses":
            integer(value, f"{where}.{key}")
        else:
            text(value, f"{where}.{key}")
        if key == "search_context_size" and value not in {"low", "medium", "high"}:
            raise StudyError(f"{where}.{key}: expected low, medium or high")
    return values


def _endpoint(provider: str, cfg: dict, where: str) -> str:
    default, _ = ENDPOINTS[provider]
    endpoint = text(cfg.get("endpoint", default), f"{where}.endpoint")
    if endpoint == default:
        return endpoint
    # Keep credential-bearing URLs and unrelated origins out of saved studies.
    try:
        url = urlsplit(endpoint)
    except ValueError as exc:
        raise StudyError(f"{where}.endpoint: expected a trusted provider endpoint") from exc
    if (provider == "xai" or url.scheme != "https" or url.netloc != urlsplit(default).netloc
            or url.query or url.fragment or not url.path.strip("/")):
        raise StudyError(f"{where}.endpoint: expected a trusted provider endpoint")
    return endpoint


def _skip_conditions(value, where):
    if type(value) is bool:
        return ({},) if value else ()
    if not isinstance(value, list) or not value:
        raise StudyError(f"{where}: expected a boolean or a nonempty list of condition tables")
    for item in value:
        table(item, where, {"reasoning", "web_search", "search_location"})
        if not item:
            raise StudyError(f"{where}: use true to skip the entire model")
        for key in ("reasoning", "web_search"):
            if key in item and type(item[key]) is not bool:
                raise StudyError(f"{where}.{key}: expected a boolean")
        if "search_location" in item:
            text(item["search_location"], f"{where}.search_location")
            if item.get("web_search") is False:
                raise StudyError(f"{where}: search_location requires web search")
    return tuple(value)


def gateway_alias(model):
    return (model.endswith((":online", ":nitro", ":floor")) or "@" in model or "~" in model
            or model in {"openrouter/auto", "openrouter/free", "openrouter/bodybuilder", "openrouter/fusion"})


def _targets(provider: str, raw: dict, defaults: dict, assigned: bool) -> list[Target]:
    where = f"providers.{provider}"
    allowed = {"models", "endpoint", "region", "generation", "search", "model_settings", "limits"}
    cfg = table(raw, where, allowed | ({"zdr", "allow_fallbacks"} if provider == "openrouter" else set()))
    zdr = cfg.get("zdr")
    if "zdr" in cfg and type(zdr) is not bool:
        raise StudyError(f"{where}.zdr: expected a boolean")
    if "allow_fallbacks" in cfg and type(cfg["allow_fallbacks"]) is not bool:
        raise StudyError(f"{where}.allow_fallbacks: expected a boolean")
    models = strings(cfg.get("models"), f"{where}.models", distinct=True)
    endpoint = _endpoint(provider, cfg, where)
    region = text(cfg["region"], f"{where}.region") if "region" in cfg else None
    generation = defaults | generation_settings(cfg.get("generation", {}), f"{where}.generation")
    search = search_settings(cfg.get("search", {}), provider, f"{where}.search")
    overrides = table(cfg.get("model_settings", {}), f"{where}.model_settings", set(models))
    limits = table(cfg.get("limits", {}), f"{where}.limits", {"requests_per_minute", "max_in_flight"})
    rpm = integer(limits.get("requests_per_minute", 30), f"{where}.limits.requests_per_minute")
    concurrency = integer(limits.get("max_in_flight", 1), f"{where}.limits.max_in_flight")
    targets = []
    for model in models:
        name = f"{where}.model_settings.{model}"
        keys = {"generation", "search", "route", "allow_fallbacks"} if provider == "openrouter" else {"generation", "search", "price"}
        opts = table(overrides.get(model, {}), name, keys | REASONING_TABLES.keys() | {"rules", "skip"})
        rules = rule_overrides(opts.get("rules", {}), provider, name + ".rules")
        skips = _skip_conditions(opts.get("skip", False), name + ".skip")
        scoped = _reasoning_settings(opts, name, provider, model)
        fallbacks = opts.get("allow_fallbacks", cfg.get("allow_fallbacks", False))
        if type(fallbacks) is not bool:
            raise StudyError(f"{name}.allow_fallbacks: expected a boolean")
        effective = generation | generation_settings(opts.get("generation", {}), f"{name}.generation")
        if not assigned:
            check_generation(provider, model, effective)
        if provider == "openrouter" and gateway_alias(model):
            raise StudyError(f"{name}: select one literal model without a routing or search alias")
        route = text(opts["route"], f"{name}.route") if "route" in opts else None
        effective_search = search | search_settings(opts.get("search", {}), provider, f"{name}.search")
        if provider == "openrouter":
            gateway_search.validate_options(effective_search, f"{name}.search")
        price = opts.get("price")
        if "price" in opts:
            from ..accounting.model_prices import operator_price
            price = operator_price(provider, model, price)
        targets.append(Target(provider, model, endpoint, ENDPOINTS[provider][1], region,
                              route, effective, effective_search, rpm, concurrency, "endpoint" in cfg, zdr, price,
                              fallbacks, scoped, rules, skips))
    return targets


def resolve_targets(raw: dict, defaults: dict, *, assigned=False) -> tuple[Target, ...]:
    providers = table(raw, "providers", set(ENDPOINTS))
    if not providers:
        raise StudyError("providers: select at least one provider and model")
    return tuple(target for name, cfg in providers.items() for target in _targets(name, cfg, defaults, assigned))
