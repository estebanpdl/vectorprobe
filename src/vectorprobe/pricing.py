"""Dated local text prices, per-request estimates and billable upper bounds."""

from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation, localcontext
import json
from pathlib import Path

from .schema import StudyError
from .settings import ENDPOINTS
from .gateway_catalog import price_entry


BUILTIN = Path(__file__).with_name("prices.json")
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
        calibrated = set()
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


def snapshot(catalog, request, *, as_of=None):
    provider = request["provider"]
    route = (request.get("endpoint"), request.get("api_version"))
    upstream = request.get("route") if provider == "openrouter" else "direct"
    result = {"version": catalog["version"], "entry": None}
    if (route == ENDPOINTS.get(provider) and not request.get("region")
            and (provider == "openrouter" or not request.get("route"))):
        for row in catalog.get("input_allowances", []):
            if (row["provider"], row["model"], row["route"]) == (provider, request["model"], upstream):
                result["input_allowance"] = row
                break
        facts = request.get("gateway_endpoint")
        if (provider == "openrouter" and catalog.get("openrouter_endpoint_prices") is True and facts
                and facts["model"] == request["model"] and facts["tag"] == upstream):
            return result | {"entry": price_entry(facts)}
        for entry in catalog["entries"]:
            if (entry["provider"] == provider and request["model"] in entry["models"]
                    and (entry["tier"], entry["region"], entry["route"]) == ("standard", "global", upstream)):
                scheduled = entry.get("scheduled_rates")
                if scheduled and (as_of or datetime.now(timezone.utc).date().isoformat()) >= scheduled["effective"]:
                    entry = entry | scheduled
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


def quote(request, prices):
    entry = prices["entry"] or {}
    provider = request["provider"]
    search = request["web_search"]
    prompt_bytes = sum(len((request.get(k) or "").encode("utf-8")) for k in ("prompt", "system_prompt"))
    # An estimation heuristic only. Admission uses the published model windows.
    allowance = prices.get("input_allowance")
    if allowance is not None:
        overhead = allowance["on" if search else "off"]
    else:
        overhead = 16
        if search:
            overhead += entry.get("search_input_adjustment", {}).get("tokens", 0)
            if provider == "anthropic" and request["model"].startswith("claude-haiku-4-5"):
                overhead += 496  # Published auto-tool prompt overhead for Haiku 4.5.
    expected_in = (prompt_bytes + 3) // 4 + overhead
    maximum_in = entry.get("input_limit")
    maximum_out = request["generation"].get("max_output_tokens", entry.get("output_limit"))
    if maximum_out is not None and entry.get("output_limit") is not None:
        maximum_out = min(maximum_out, entry["output_limit"])
    expected_out = min(64, maximum_out) if maximum_out is not None else 64
    missing, limits = [], []
    subtotal = money(entry.get("usd_per_request")) or Decimal(0)
    for name, count in (("input", expected_in), ("output", expected_out)):
        rate = token_rate(entry, name, expected_in)
        if rate is None:
            missing.append(f"missing {name} price")
        else:
            subtotal = total_usd((subtotal, priced_units(rate, count, per_million=True)))
    search_rate = money(entry.get("usd_per_search"))
    if search:
        if search_rate is None:
            missing.append("missing search price")
        else:
            subtotal = total_usd((subtotal, search_rate))
    if entry and maximum_in is not None and maximum_out is not None:
        rates = [token_rate(entry, k, maximum_in) for k in INPUT_RATES[provider]]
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
            bound = total_usd((priced_units(max(rates), maximum_in, per_million=True),
                               priced_units(out, maximum_out, per_million=True)))
    else:
        limits.append("missing model price or token limit")
    if search:
        tools = (request.get("wire") or {}).get("tools", [])
        uses = tools[0].get("max_uses") if provider == "anthropic" and tools else None
        if provider == "openrouter" and tools:
            parameters = tools[0].get("parameters", {})
            if entry.get("search_engine") == parameters.get("engine") and entry.get("enforced_search_unit") == "invocation":
                uses = parameters.get("max_uses")
        if type(uses) is not int or uses < 1:
            limits.append("search has no enforced invocation limit")
        if search_rate is None:
            limits.append("missing search price")
        if not limits:
            # Each search can feed another full context into the same response.
            bound = total_usd((priced_units(bound, uses + 1), priced_units(search_rate, uses)))
    if provider == "openrouter":
        limits.append("the pinned endpoint can use an externally billed upstream key")
    if provider == "xai" and (request.get("wire") or {}).get("reasoning_effort") != "EFFORT_NONE":
        limits.append("visible output limit does not bound reasoning tokens")
    return Quote(expected_in, expected_out, maximum_out, int(search), search_rate if search else Decimal(0), subtotal, missing,
                 None if limits else bound, limits)
