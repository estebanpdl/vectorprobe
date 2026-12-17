"""Dated local text prices, per-request estimates and billable upper bounds."""

from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation, localcontext
import json
from math import ceil
from operator import itemgetter
from pathlib import Path

from ..resources import RESOURCE_ROOT
from ..configuration.schema import StudyError
from ..configuration.settings import ENDPOINTS
from ..providers.openrouter.catalog import price_entry
from ..providers.openrouter.search import EXA_MODES
from .gateway_search_prices import search_price
from ..planning.request_policy import effective_generation


BUILTIN = RESOURCE_ROOT / "pricing" / "prices.json"
INPUT_RATES = {"openai": ("input", "cached", "write_short", "write_long"),
               "anthropic": ("input", "cached", "write_short", "write_long"),
               "gemini": ("input", "cached"), "xai": ("input", "cached"),
               "mistral": ("input", "cached"), "openrouter": ("input", "cached")}


def money(value):
    """Accept only finite nonnegative decimal amounts from a known monetary field."""
    if not isinstance(value, (str, int, float)) or isinstance(value, bool):
        return None
    try:
        amount = Decimal(str(value))
    except InvalidOperation:
        return None
    return amount if amount.is_finite() and amount >= 0 else None


def usd(amount):
    return None if amount is None else format(amount, "f")


def total_usd(amounts):
    """Keep small charges beside large reservations without rounding cap headroom."""
    total = Decimal(0)
    with localcontext() as ctx:
        for amount in amounts:
            if amount == 0:
                continue
            if total == 0:
                total = amount
                continue
            places = min(total.as_tuple().exponent, amount.as_tuple().exponent)
            ctx.prec = max(ctx.prec, max(total.adjusted(), amount.adjusted()) - places + 2)
            total += amount
    return total


def priced_units(rate, units, *, per_million=False):
    quantity = Decimal(units)
    with localcontext() as ctx:
        ctx.prec = max(ctx.prec, len(rate.as_tuple().digits) + len(quantity.as_tuple().digits))
        value = rate * quantity
        return value.scaleb(-6) if per_million else value


def load_catalog(path=None):
    path = path or BUILTIN
    try:
        catalog = json.loads(Path(path).read_text("utf-8-sig"), parse_float=str)
        if (not isinstance(catalog, dict) or catalog.get("currency") != "USD"
                or not isinstance(catalog.get("version"), str) or not catalog["version"]
                or not isinstance(catalog.get("entries"), list)):
            raise ValueError("expected version, USD currency and entries")
        tariff = catalog.get("openrouter_search")
        if tariff is not None:
            if (not isinstance(tariff, dict) or not isinstance(tariff.get("exa_usd_per_call"), dict)
                    or set(tariff["exa_usd_per_call"]) != EXA_MODES
                    or any(money(v) is None for v in tariff["exa_usd_per_call"].values())
                    or money(tariff.get("usd_per_extra_result")) is None
                    or not isinstance(tariff.get("source"), str) or not tariff["source"].startswith("https://")
                    or any(type(tariff.get(k)) is not int or not 1 <= tariff[k] <= 25
                           for k in ("included_results", "default_results"))):
                raise ValueError("invalid OpenRouter search tariff")
            date.fromisoformat(tariff["date"])
        calibrated = set()
        search_scenario = catalog.get("search_estimate")
        if search_scenario is not None:
            date.fromisoformat(search_scenario["date"])
            if (not isinstance(search_scenario.get("source"), str) or not isinstance(search_scenario.get("samples"), list)
                    or not isinstance(search_scenario.get("provider_fallback", False), bool)):
                raise ValueError("invalid search estimate assumptions")
            samples = set()
            for row in search_scenario["samples"]:
                if (not isinstance(row, dict) or row.get("provider") not in INPUT_RATES or not all(isinstance(row.get(k), str) and row[k]
                        for k in ("model", "route")) or row.get("engine") not in (None, "native", "exa")
                        or any(type(row.get(k)) is not int or row[k] < 0 for k in ("input_floor", "output", "searches"))
                        or type(row.get("receipts")) is not int or row["receipts"] < 1):
                    raise ValueError("invalid search receipt sample")
                key = row["provider"], row["model"], row["route"], row.get("engine")
                if key in samples:
                    raise ValueError("duplicate search receipt sample")
                samples.add(key)
        scenario = catalog.get("reasoning_estimate")
        if scenario is not None:
            if (not isinstance(scenario, dict) or not isinstance(scenario.get("models"), list)
                    or not all(isinstance(m, str) for m in scenario["models"])
                    or not isinstance(scenario.get("source"), str)
                    or any(type(scenario.get(k)) is not int or scenario[k] < 0
                           for k in ("input_floor", "non_reasoning_output", "reasoning_on"))):
                raise ValueError("invalid reasoning estimate assumptions")
            date.fromisoformat(scenario["date"])
        allowances = catalog.get("input_allowances", [])
        if not isinstance(allowances, list):
            raise ValueError("expected an array of input allowances")
        for row in allowances:
            if (not isinstance(row, dict) or row.get("provider") not in INPUT_RATES
                    or not all(isinstance(row.get(k), str) and row[k] for k in ("model", "route"))
                    or not isinstance(row.get("receipts"), dict)
                    or not all(type(row.get(k)) is int and row[k] >= 0 and isinstance(row["receipts"].get(k), str)
                               and row["receipts"][k] for k in ("off", "on"))):
                raise ValueError("invalid receipt-calibrated input allowance")
            date.fromisoformat(row["date"])
            key = (row["provider"], row["model"], row["route"])
            if key in calibrated:
                raise ValueError("duplicate receipt-calibrated input allowance")
            calibrated.add(key)
        identities = set()
        for entry in catalog["entries"]:
            if (not isinstance(entry, dict) or entry.get("provider") not in INPUT_RATES
                    or not isinstance(entry.get("models"), list) or not entry["models"]
                    or not all(isinstance(m, str) and m for m in entry["models"])
                    or not isinstance(entry.get("sources"), list) or (not entry["sources"] and not entry.get("operator_supplied"))
                    or not all(isinstance(s, str) and s.startswith("https://") for s in entry["sources"])
                    or not all(isinstance(entry.get(key), str) and entry[key]
                               for key in ("tier", "region", "route", "search_unit", "token_rules"))):
                raise ValueError("invalid price entry or source")
            date.fromisoformat(entry["retrieved"])
            if entry.get("effective") is not None:
                date.fromisoformat(entry["effective"])
            if "search_input_adjustment" in entry:
                adjustment = entry["search_input_adjustment"]
                if (not isinstance(adjustment, dict) or type(adjustment.get("tokens")) is not int
                        or adjustment["tokens"] < 0 or not isinstance(adjustment.get("source"), str)
                        or not adjustment["source"].strip()):
                    raise ValueError("invalid search input adjustment")
                date.fromisoformat(adjustment["date"])
            for model in entry["models"]:
                identity = (entry["provider"], model, entry["tier"], entry["region"], entry["route"])
                if identity in identities:
                    raise ValueError(f"duplicate catalog entry for {model}")
                identities.add(identity)
            for key in ("input_limit", "output_limit", "long_input_threshold"):
                value = entry.get(key)
                if value is not None and (type(value) is not int or value <= 0):
                    raise ValueError(f"invalid {key}")
            rates = entry.get("usd_per_million", {})
            if not isinstance(rates, dict):
                raise ValueError("expected token rates")
            long_rates = entry.get("long_context_usd_per_million", {})
            if not isinstance(long_rates, dict):
                raise ValueError("expected long-context token rates")
            next_rates = entry.get("scheduled_rates", {})
            if not isinstance(next_rates, dict):
                raise ValueError("invalid scheduled tariff")
            if next_rates:
                date.fromisoformat(next_rates["effective"])
                if set(next_rates["usd_per_million"]) != set(rates):
                    raise ValueError("scheduled tariff must specify the same billing components")
            flat = entry.get("flat_usd_per_million", {})
            if not isinstance(flat, dict):
                raise ValueError("invalid optional token tariff")
            for value in (*rates.values(), *long_rates.values(), *next_rates.get("usd_per_million", {}).values(),
                          *flat.values(),
                          entry.get("usd_per_search"), entry.get("usd_per_request")):
                if value is not None:
                    rate = money(value)
                    if rate is None:
                        raise ValueError("invalid USD price")
        return catalog
    except (OSError, ValueError, KeyError, TypeError) as err:
        raise StudyError(f"Invalid price catalog {path}: {err}") from err


def _search_sample(scenario, request, route):
    provider = request["provider"]
    engine = search_price(request, {}).engine if provider == "openrouter" else None
    rows = [row for row in scenario["samples"]
            if row["provider"] == provider and row.get("engine") == engine
            and (provider == "openrouter" or row["route"] == route)]
    for row in rows:
        if (row["model"], row["route"]) == (request["model"], route):
            return row | {"date": scenario["date"], "source": scenario["source"]}
    # Gateway-native tools can have different billing units at different upstreams.
    if rows and scenario.get("provider_fallback") and (provider != "openrouter" or engine == "exa"):
        row = max(rows, key=itemgetter("searches", "input_floor", "output", "receipts", "model", "route"))
        return row | {"provider_fallback": True, "date": scenario["date"], "source": scenario["source"]}
    return None


def snapshot(catalog, request, *, as_of=None):
    provider = request["provider"]
    route = (request.get("endpoint"), request.get("api_version"))
    upstream = request.get("route") if provider == "openrouter" else "direct"
    result = {"version": catalog["version"], "entry": None}
    scenario = catalog.get("reasoning_estimate") or {}
    if request.get("reasoning", {}).get("requested") in ("on", "off") and request["model"] in scenario.get("models", []):
        result["reasoning_estimate"] = {k: v for k, v in scenario.items() if k != "models"}
    if (route == ENDPOINTS.get(provider) and not request.get("region")
            and (provider == "openrouter" or not request.get("route"))):
        if request.get("web_search") and catalog.get("search_estimate"):
            sample = _search_sample(catalog["search_estimate"], request, upstream)
            if sample:
                result["search_estimate"] = sample
        for row in catalog.get("input_allowances", []):
            if (row["provider"], row["model"], row["route"]) == (provider, request["model"], upstream):
                result["input_allowance"] = row
                break
        facts = request.get("gateway_endpoint")
        if (provider == "openrouter" and catalog.get("openrouter_endpoint_prices") is True and facts
                and facts["model"] == request["model"] and facts["tag"] == upstream):
            return result | {"entry": price_entry(facts, catalog.get("openrouter_search"))}
        for entry in catalog["entries"]:
            if (entry["provider"] == provider and request["model"] in entry["models"]
                    and (entry["tier"], entry["region"], entry["route"]) == ("standard", "global", upstream)):
                scheduled = entry.get("scheduled_rates")
                if scheduled and (as_of or datetime.now(timezone.utc).date().isoformat()) >= scheduled["effective"]:
                    entry = entry | scheduled
                if provider == "openrouter" and catalog.get("openrouter_search"):
                    entry = entry | {"openrouter_search": catalog["openrouter_search"]}
                return result | {"entry": entry}
    return result


def token_rate(entry, component, input_tokens):
    entry = entry.get("supplemental_token_tariffs", {}).get(component, entry)
    if component in entry.get("flat_usd_per_million", {}):
        return money(entry["flat_usd_per_million"][component])
    rate = money(entry.get("usd_per_million", {}).get(component))
    threshold = entry.get("long_input_threshold")
    if threshold is not None and input_tokens >= threshold and "long_context_usd_per_million" in entry:
        return money(entry["long_context_usd_per_million"].get(component))
    if rate is not None and threshold is not None and input_tokens > threshold:
        rate = priced_units(rate, Decimal("1.5") if component == "output" else 2)
    return rate


@dataclass
class Quote:
    expected_input: int
    expected_output: int
    max_output: int | None
    expected_searches: int
    expected_tool_usd: Decimal | None
    subtotal: Decimal
    missing: list[str]
    bound: Decimal | None
    limits: list[str]
    expected_non_reasoning: int | None
    expected_reasoning: int | None
    non_reasoning_usd: Decimal | None
    reasoning_usd: Decimal | None
    output_basis: str
    assumed_search_engine: str | None = None
    search_basis: str | None = None
    learned_tokens: dict | None = None


def prompt_input(byte_count, allowance=None, *, search=False):
    """Estimate UTF-8 prompt and system tokens including the applicable framing allowance."""
    overhead = allowance["on" if search else "off"] if allowance is not None else 16
    return (byte_count + 3) // 4 + overhead


def quote(request, prices, *, gateway_credits_confirmed=False, learned_tokens=None):
    entry = prices["entry"] or {}
    provider = request["provider"]
    search = request["web_search"]
    prompt_bytes = sum(len((request.get(k) or "").encode("utf-8")) for k in ("prompt", "system_prompt"))
    # An estimation heuristic only. Admission uses the published model windows.
    allowance = prices.get("input_allowance")
    expected_in = prompt_input(prompt_bytes, allowance, search=search)
    if search and allowance is None:
        expected_in += entry.get("search_input_adjustment", {}).get("tokens", 0)
        if provider == "anthropic" and request["model"].startswith("claude-haiku-4-5"):
            expected_in += 496  # Published auto-tool prompt overhead for Haiku 4.5.
    maximum_in = entry.get("input_limit")
    generation = effective_generation(request)
    maximum_out = generation.get("max_output_tokens", entry.get("output_limit"))
    if maximum_out is not None and entry.get("output_limit") is not None:
        maximum_out = min(maximum_out, entry["output_limit"])
    expected_out = min(64, maximum_out) if maximum_out is not None else 64
    policy = request.get("reasoning", {})
    visible = thoughts = None
    basis = "aggregate output heuristic; no evidenced split"
    scenario = prices.get("reasoning_estimate")
    if scenario:
        expected_in = max(expected_in, scenario["input_floor"])
        visible = scenario["non_reasoning_output"]
        thoughts = scenario["reasoning_on"] if policy.get("requested") == "on" else 0
        if maximum_out is not None:
            visible = min(visible, maximum_out)
            if provider in ("openai", "openrouter", "anthropic", "mistral"):
                thoughts = min(thoughts, maximum_out - visible)
        expected_out = visible + thoughts
        basis = f"{scenario['source']} ({scenario['date']})"
    elif policy.get("effective_enabled") is False:
        visible, thoughts = expected_out, 0
        basis = "disabled-mode estimate"
    gateway = search_price(request, entry) if search and provider == "openrouter" else None
    sample = prices.get("search_estimate") if search else None
    if sample and sample.get("engine") != (gateway.engine if gateway else None):
        sample = None
    searches = int(search)
    search_basis = None
    if search:
        search_basis = "One search unit per call without a matching receipt sample."
    if sample:
        expected_in = max(expected_in, sample["input_floor"])
        searches = sample["searches"]
        wire = request.get("wire") or {}
        if provider == "anthropic":
            tool = next((t for t in wire.get("tools", []) if t.get("name") == "web_search"), {})
            searches = min(searches, tool.get("max_uses", searches))
        elif gateway and gateway.engine == "exa":
            searches = min(searches, gateway.uses or searches, wire.get("max_tool_calls", searches))
        elif gateway and gateway.engine == "native" and request["model"].startswith("anthropic/"):
            searches = min(searches, gateway.uses or searches)
        if not scenario:
            expected_out = min(sample["output"], maximum_out) if maximum_out is not None else sample["output"]
            if visible is not None:
                visible = expected_out
            basis = "Mean aggregate output from saved search-on receipts, rounded up"
        scope = "this model and requested route"
        if sample.get("provider_fallback"):
            scope = f"provider fallback {sample['model']} on {sample['route']}"
        search_basis = (f"{sample['date']} | {sample['receipts']} receipts for {scope}. "
                        f"{sample['source']}. Input floor {sample['input_floor']}, "
                        f"output sample {sample['output']}, {searches} estimated search units per call.")
    if learned_tokens:
        from ..knowledge.evidence import token_label

        # Normalized output already includes reasoning. Never bill the split a second time.
        expected_out = ceil(learned_tokens["output"]["median"])
        split = learned_tokens["reasoning"]
        thoughts = min(expected_out, ceil(split["median"])) if split else None
        if maximum_out is not None:
            if provider in ("gemini", "xai") and thoughts is not None:
                expected_out = min(expected_out, maximum_out + thoughts)
            elif provider not in ("gemini", "xai"):
                expected_out = min(expected_out, maximum_out)
        if thoughts is not None:
            thoughts = min(thoughts, expected_out)
        visible = expected_out - thoughts if thoughts is not None else None
        basis = "Median output " + token_label(learned_tokens)
    missing, limits = [], []
    subtotal = money(entry.get("usd_per_request")) or Decimal(0)
    for name, count in (("input", expected_in), ("output", expected_out)):
        rate = token_rate(entry, name, expected_in)
        if rate is None:
            missing.append(f"missing {name} price")
        else:
            subtotal = total_usd((subtotal, priced_units(rate, count, per_million=True)))
    search_rate = money(gateway.base_usd if gateway else entry.get("usd_per_search"))
    if gateway and search_rate is not None and gateway.extra_results:
        search_rate = total_usd((search_rate, priced_units(money(gateway.extra_usd), gateway.extra_results)))
    if search:
        if search_rate is None:
            missing.append("missing search price")
        else:
            subtotal = total_usd((subtotal, priced_units(search_rate, searches)))
    if entry and maximum_in is not None and maximum_out is not None:
        rates = [token_rate(entry, k, maximum_in) for k in INPUT_RATES[provider]]
        if provider == "openrouter" and entry.get("usd_per_million", {}).get("write_short") is not None:
            rates.append(token_rate(entry, "write_short", maximum_in))
        out = token_rate(entry, "output", maximum_in)
        scheduled = entry.get("scheduled_rates", {}).get("usd_per_million", {})
        if scheduled:
            rates.extend(money(scheduled[k]) for k in INPUT_RATES[provider])
            out = max(out, money(scheduled["output"]))
        if None in rates or out is None:
            limits.append("missing token or cache price for reservation")
            if None in rates and not missing:
                missing.append("incomplete input/cache pricing")
        else:
            output_bound = maximum_out
            if provider == "gemini" and policy and policy.get("effective_enabled") is not False:
                thinking = generation.get("thinking_budget")
                if type(thinking) is int and thinking >= 0:
                    output_bound += thinking
                else:
                    limits.append("no qualified combined bound for candidate output and dynamic thinking")
            bound = total_usd((priced_units(max(rates), maximum_in, per_million=True),
                               priced_units(out, output_bound, per_million=True),
                               money(entry.get("usd_per_request")) or Decimal(0)))
    else:
        limits.append("missing model price or token limit")
    if search:
        tools = (request.get("wire") or {}).get("tools", [])
        uses = tools[0].get("max_uses") if provider == "anthropic" and tools else None
        if gateway:
            uses = gateway.uses
            limits.extend(gateway.issues)
        elif type(uses) is not int or uses < 1:
            limits.append("search has no enforced invocation limit")
        if search_rate is None:
            limits.append("missing search price")
        if not limits:
            # Each search can feed another full context into the same response.
            bound = total_usd((priced_units(bound, uses + 1), priced_units(search_rate, uses)))
    if "gateway_pool" in request:
        limits.append("no verified aggregate billing bound for gateway endpoint attempts, tokens and tools")
    if provider == "openrouter" and not gateway_credits_confirmed:
        limits.append("the pinned endpoint can use an externally billed upstream key")
    elif provider == "openrouter" and money(entry.get("usd_per_request")) is None:
        limits.append("missing gateway request price")
    if provider == "xai" and (request.get("wire") or {}).get("reasoning_effort") != "EFFORT_NONE":
        limits.append("visible output limit does not bound reasoning tokens")
    rate = token_rate(entry, "output", expected_in)
    def component(count):
        if count == 0:
            return Decimal(0)
        return priced_units(rate, count, per_million=True) if rate is not None and count is not None else None
    tool_cost = priced_units(search_rate, searches) if search_rate is not None else None
    return Quote(expected_in, expected_out, maximum_out, searches, tool_cost if search else Decimal(0), subtotal,
                 missing, None if limits else bound, limits, visible, thoughts, component(visible), component(thoughts),
                 basis, gateway.engine if gateway else None, search_basis, learned_tokens)
