"""Dated study-supplied model prices and their campaign snapshots."""

from datetime import date

from .pricing import money
from ..configuration.schema import StudyError, table, text


def operator_price(provider, model, raw):
    where = f"providers.{provider}.model_settings.{model}.price"
    values = table(raw, where, {"input_per_million", "output_per_million", "search_per_unit", "date", "source"})
    try:
        dated = date.fromisoformat(str(values.get("date", ""))).isoformat()
    except ValueError as exc:
        raise StudyError(f"{where}.date: expected YYYY-MM-DD") from exc
    source = text(values.get("source"), f"{where}.source")
    rates = {}
    for field in ("input_per_million", "output_per_million", "search_per_unit"):
        if field in values:
            number = money(values[field])
            if number is None:
                raise StudyError(f"{where}.{field}: expected a finite nonnegative USD rate")
            rates[field] = format(number, "f")
    if not rates:
        raise StudyError(f"{where}: supply at least one token or search rate")
    return {"date": dated, "source": source, **rates}


def with_overrides(catalog, overrides):
    entries = list(catalog["entries"])
    for provider, model, override in overrides:
        existing = next((e for e in entries if e["provider"] == provider and model in e["models"]
                         and (e["tier"], e["region"], e["route"]) == ("standard", "global", "direct")), None)
        base = dict(existing or {"provider": provider, "tier": "standard", "region": "global", "route": "direct",
                                 "effective": None, "sources": [], "search_unit": "Provider billed search unit",
                                 "token_rules": "Operator-supplied USD rates for the specified billing components."})
        if existing:
            entries.remove(existing)
            siblings = [m for m in existing["models"] if m != model]
            if siblings:
                entries.append(existing | {"models": siblings})
        rates = dict(base.get("usd_per_million", {}))
        flat = dict(base.get("flat_usd_per_million", {}))
        for field, component in (("input_per_million", "input"), ("output_per_million", "output")):
            if field in override:
                rates[component] = flat[component] = override[field]
        if "search_per_unit" in override:
            base["usd_per_search"] = override["search_per_unit"]
        source = override["source"]
        sources = list(base["sources"])
        if source.startswith("https://") and source not in sources:
            sources.append(source)
        entries.append(base | {"models": [model], "retrieved": override["date"], "sources": sources,
                               "usd_per_million": rates, "flat_usd_per_million": flat,
                               "operator_supplied": dict(override)})
    return catalog | {"entries": entries}
