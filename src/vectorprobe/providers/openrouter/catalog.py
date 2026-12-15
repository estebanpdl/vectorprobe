"""Public OpenRouter endpoint facts for offline planning and journal replay."""

from decimal import Decimal, InvalidOperation
from difflib import get_close_matches
from email.utils import parsedate_to_datetime
from functools import cache
import json
from pathlib import Path
import re
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from ...resources import RESOURCE_ROOT
from ...configuration.schema import StudyError
from ...configuration.settings import gateway_alias
from ...knowledge import catalog as shared_catalog
from ...model_metadata.reasoning_modes import model_modes
from ...model_metadata.rules import rule_source
from . import search as gateway_search


ROOT = "https://openrouter.ai/api/v1"
BUNDLED = RESOURCE_ROOT / "openrouter" / "openrouter-models.json"
LITERAL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*(?::[a-z0-9_-]+)?")
SEARCH_SOURCE = "https://openrouter.ai/docs/guides/features/server-tools/web-search"


def sidecar(study_path):
    return Path(study_path).with_suffix(".openrouter.json")


def public_json(url):
    req = Request(url, headers={"Accept": "application/json", "User-Agent": "vectorprobe-model-catalog"})
    with urlopen(req, timeout=30) as response:
        return json.load(response, parse_float=str)["data"]


def read_snapshot(path):
    return shared_catalog.local_snapshot(Path(path), "local").data


def _rate(value, *, per_million=False):
    if value is None:
        return None
    try:
        rate = Decimal(str(value))
    except InvalidOperation:
        return None
    if not rate.is_finite() or rate < 0:
        return None
    amount = format(rate * (1_000_000 if per_million else 1), "f")
    return amount.rstrip("0").rstrip(".") if "." in amount else amount


def _listed_alias(row, model):
    name = row.get("name")
    if isinstance(name, str):
        _, separator, alias = name.partition(" | ")
        if separator and alias != model and LITERAL.fullmatch(alias):
            return alias
    return None


@cache
def _archived_aliases():
    path = RESOURCE_ROOT / "openrouter" / "openrouter-model-aliases.json"
    return json.loads(path.read_text("utf-8"))


def endpoint_alias(model, facts):
    if not facts or facts.get("model") != model:
        return None
    if "model_alias" in facts:
        return facts["model_alias"]
    # Older campaign snapshots omitted endpoint display names. Bind the
    # supplement to the original listing independently of subsequent refreshes.
    for listing in _archived_aliases():
        if (listing["model"] == model and facts.get("retrieved_at") == listing["snapshot_at"]
                and facts.get("source") == listing["source"]
                and (facts.get("tag"), facts.get("provider")) in listing["endpoints"].items()):
            return listing["model_alias"]
    return None


_FETCH_ERRORS = (OSError, URLError, ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError)


def _retry_wait(error, attempt):
    header = (error.headers or {}).get("Retry-After")
    if header:
        try:
            return max(0, int(header))
        except ValueError:
            try:
                return max(0, parsedate_to_datetime(header).timestamp() - time.time())
            except (TypeError, ValueError, OverflowError, OSError):
                pass
    return 2 ** attempt


def _fetch(url, fetch, sleep):
    for attempt in range(3):
        try:
            return fetch(url)
        except HTTPError as exc:
            exc.close()
            if attempt == 2 or (exc.code != 429 and not 500 <= exc.code < 600):
                raise
            wait = _retry_wait(exc, attempt)
            if wait > 60:
                # Skip this model instead of retrying earlier than the server allows.
                raise
            sleep(wait)


def _text_models(listed, skipped):
    models = []
    for model, row in listed.items():
        if not LITERAL.fullmatch(model) or gateway_alias(model):
            continue
        architecture = row.get("architecture")
        if not isinstance(architecture, dict) or not all(
                isinstance(architecture.get(key), list) for key in ("input_modalities", "output_modalities")):
            skipped.append(model)
        elif "text" in architecture["input_modalities"] and "text" in architecture["output_modalities"]:
            models.append(model)
    return sorted(models)


def _model_listing(model, url, details, listing, zdr):
    if details["id"] != model:
        raise StudyError(f"Endpoint listing returned another model for {model}")
    architecture = listing["architecture"]
    for key in ("input_modalities", "output_modalities"):
        if not isinstance(architecture.get(key), list) or not all(isinstance(v, str) for v in architecture[key]):
            raise StudyError(f"Invalid public {key} for {model}")
    endpoints = []
    for row in details["endpoints"]:
        if row.get("model_id") != model or not row.get("tag"):
            continue
        params = row.get("supported_parameters") or []
        prices = row.get("pricing") or {}
        endpoints.append({
            "tag": row["tag"], "provider": row["provider_name"], "context": row.get("context_length"),
            "model_alias": _listed_alias(row, model),
            "max_output": row.get("max_completion_tokens"), "parameters": sorted(set(params)),
            "auto_tools": (row.get("supports_tool_choice") or {}).get("auto") is True,
            "reasoning": (listing.get("reasoning") or {}) | (row.get("reasoning") or {}),
            "zdr": (model, row["tag"]) in zdr, "prices": {
                k: _rate(prices.get(k), per_million=True)
                for k in ("prompt", "completion", "input_cache_read", "input_cache_write")},
            "per_request": _rate(prices.get("request", "0")),
            "published_prices": prices,
        })
        native = row.get("native_tools")
        if isinstance(native, dict):
            endpoints[-1]["native_web_search"] = gateway_search.TOOL in native
        if isinstance(row.get("quantization"), str):
            endpoints[-1]["quantization"] = row["quantization"]
        validate_endpoint(endpoints[-1], {}, False, False)
    if not endpoints:
        raise StudyError(f"No public OpenRouter endpoints for {model}")
    return {"input": architecture.get("input_modalities"), "output": architecture.get("output_modalities"),
            "source": url, "endpoints": sorted(endpoints, key=lambda r: r["tag"])}


def refresh(study_path=None, models=None, *, fetch=public_json, progress=None, sleep=time.sleep):
    if study_path is not None and models is None:
        from ...configuration.study import load_study

        models = [target.model for target in load_study(study_path).targets if target.provider == "openrouter"]
    targeted = models is not None
    if targeted:
        if not models or any(not isinstance(m, str) or not LITERAL.fullmatch(m) or gateway_alias(m) for m in models):
            raise StudyError("Select literal OpenRouter model IDs in the study before refreshing")
        models = list(dict.fromkeys(models))

    def receive(url, index, label):
        status = "failed"
        try:
            result = _fetch(url, fetch, sleep)
            status = "received"
            return result
        finally:
            if progress:
                progress("Call", index, len(models) + 2 if models is not None else None, status, label)

    skipped = []
    try:
        entries = receive(f"{ROOT}/models", 1, "model catalog")
        listed = {}
        for position, row in enumerate(entries, 1):
            model = row.get("id") if isinstance(row, dict) else None
            if not isinstance(model, str) or not model:
                if not targeted:
                    skipped.append(f"<index row {position}>")
                continue
            listed[model] = row
        if not targeted:
            models = _text_models(listed, skipped)
        if not models and not skipped:
            raise StudyError("No public OpenRouter text models found")
        zdr = {(r["model_id"], r["tag"]) for r in receive(f"{ROOT}/endpoints/zdr", 2, "retention policies")
               if r.get("safety_retention") is False}
        models_data = {}
        empty_models = []
        for index, model in enumerate(models, 3):
            if model not in listed:
                raise StudyError(f"OpenRouter has no public listing for {model}")
            url = f"{ROOT}/models/{model}/endpoints"
            try:
                details = receive(url, index, model)
                if not targeted and details["id"] == model and details["endpoints"] == []:
                    empty_models.append(model)
                    continue
                listing = _model_listing(model, url, details, listed[model], zdr)
                json.dumps(listing, allow_nan=False)
            except _FETCH_ERRORS:
                if targeted:
                    raise
                skipped.append(model)
                continue
            models_data[model] = listing
        if not models_data and not empty_models:
            return None, {"models": {}, "retrieved_at": None, "skipped_models": sorted(skipped)}
        return shared_catalog.publish(models_data, [f"{ROOT}/models", f"{ROOT}/endpoints/zdr"],
                                      targeted=targeted, skipped=sorted(skipped), empty=empty_models)
    except StudyError:
        raise
    except _FETCH_ERRORS as exc:
        raise StudyError(f"OpenRouter snapshot refresh failed: {exc}") from exc


def validate_endpoint(facts, generation, search, zdr):
    if not isinstance(facts["tag"], str) or not facts["tag"] or not isinstance(facts["provider"], str):
        raise StudyError("invalid endpoint identity")
    alias = facts.get("model_alias")
    if alias is not None and (not isinstance(alias, str) or not LITERAL.fullmatch(alias)):
        raise StudyError("invalid endpoint model alias")
    if (type(facts["zdr"]) is not bool or type(facts["auto_tools"]) is not bool
            or not isinstance(facts["parameters"], list) or not all(isinstance(p, str) for p in facts["parameters"])):
        raise StudyError("invalid endpoint capabilities")
    if "native_web_search" in facts and type(facts["native_web_search"]) is not bool:
        raise StudyError("invalid native web search capability")
    if any(n is not None and (type(n) is not int or n < 1) for n in (facts["context"], facts["max_output"])):
        raise StudyError("invalid endpoint token limits")
    if any(v is not None and _rate(v) is None for v in (*facts["prices"].values(), facts["per_request"])):
        raise StudyError("invalid endpoint price")
    if zdr and facts["zdr"] is not True:
        raise StudyError("endpoint is outside the strict ZDR listing")
    params = set(facts["parameters"])
    for control in generation:
        if control == "max_output_tokens":
            allowed = "max_tokens" in params or "max_completion_tokens" in params
        elif control == "reasoning_effort":
            allowed = bool(params & {"reasoning", "reasoning_effort"})
        else:
            allowed = control in params
        if not allowed:
            raise StudyError(f"endpoint does not advertise {control}")
    if "reasoning_effort" in generation:
        reasoning = facts.get("reasoning") or {}
        effort = generation["reasoning_effort"]
        efforts = reasoning.get("supported_efforts", [])
        if ((efforts is not None and (not isinstance(efforts, list) or effort not in efforts))
                or (effort == "none" and reasoning.get("mandatory"))):
            raise StudyError(f"model does not advertise reasoning effort {effort}")
    limit = facts["max_output"]
    output = generation.get("max_output_tokens")
    if limit is not None and type(output) is int and output > limit:
        raise StudyError(f"endpoint allows at most {limit} output tokens")
    if search and ("tools" not in params or "tool_choice" not in params or not facts["auto_tools"]):
        raise StudyError("endpoint cannot use automatic OpenRouter web search")


class RouteError(StudyError):
    """A configured pin cannot identify one endpoint in the model listing."""


def resolve_route(model, route, rows):
    """Resolve against all listed tags before applying any per-cell filters."""
    tags = sorted({row["tag"] for row in rows})
    if route in tags:
        return route
    matches = [tag for tag in tags if tag.startswith(route)]
    if len(matches) == 1:
        return matches[0]
    if matches:
        raise RouteError(f'route "{route}" is ambiguous for {model}; matches: {", ".join(matches)}')
    closest = get_close_matches(route, tags, n=5, cutoff=0)
    available = ", ".join(closest) or "none (refresh the model snapshot)"
    raise RouteError(f'route "{route}" not found for {model}; available: {available}')


def dated_endpoint(catalog, model, row):
    listing = catalog["models"][model]
    facts = dict(row, model=model, retrieved_at=listing.get("retrieved_at", catalog["retrieved_at"]),
                 source=listing["source"])
    if "model_alias" not in facts and (alias := endpoint_alias(model, facts)):
        facts["model_alias"] = alias
    return facts


PRECISIONS = {"int4", "int8", "nf4", "fp4", "mxfp4", "nvfp4", "fp6", "fp8", "mxfp8", "fp16", "bf16", "fp32"}


def listed_precision(facts):
    """Return a dated precision and the listing field that establishes it."""
    if facts and facts.get("retrieved_at"):
        for key in ("quantization", "tag"):
            value = facts.get(key)
            if isinstance(value, str):
                precision = value.casefold() if key == "quantization" else value.casefold().rpartition("/")[2]
                if precision in PRECISIONS and (key == "quantization" or "/" in value):
                    return precision, f"snapshot.{key}"
                if key == "quantization" and precision == "unknown":
                    return None, "snapshot.quantization"
    return None, None


def _reasoning_coverage(row, choices, generation, scoped, model, rules):
    modes = model_modes("openrouter", model, row, override=rules)
    count = 0
    for choice in choices:
        controls = scoped.get(choice, {})
        action = modes.action(choice, controls)
        if action in {"unsupported", "unverified"}:
            continue
        if scoped:
            effective = generation | controls
            try:
                validate_endpoint(row, effective, False, False)
            except StudyError:
                continue
            if modes.conflict(effective, "openrouter", choice, action, controls):
                continue
        count += 1
    return count


def select_endpoint(catalog, model, route, zdr, generation, search, *, reasoning=(None,), searches=None,
                    options=None, reasoning_settings=None, rules=None):
    if model not in catalog["models"]:
        if route:
            raise RouteError(f'route "{route}" not found for {model}; available: none. Use refresh-models STUDY.toml')
        raise StudyError(f"OpenRouter model {model} is absent from the snapshot. Use refresh-models STUDY.toml")
    try:
        listing = catalog["models"][model]
        rows = listing["endpoints"]
        if route:
            route = resolve_route(model, route, rows)
        text_supported = "text" in listing["input"] and "text" in listing["output"]
        eligible, unconfirmed = [], []
        issues = []
        scoped = {arm: values for arm, values in (reasoning_settings or {}).items() if arm in reasoning}
        for row in rows:
            tag = row["tag"]
            if route and tag != route:
                continue
            try:
                validate_endpoint(row, {}, False, zdr)
            except StudyError as exc:
                issues.append(f"{tag}: {exc}")
                continue
            try:
                # A model-wide value can be replaced in just one arm. Rank those
                # requests individually while keeping one preferred route per model.
                validate_endpoint(row, {} if scoped else generation, search if reasoning == (None,) else False, zdr)
                if search and reasoning == (None,):
                    gateway_search.check_native(row, model, options or {}, rules)
            except StudyError:
                unconfirmed.append(row)
            else:
                eligible.append(row)
        # A stale listing can rank endpoints but cannot veto a requested condition.
        eligible = eligible or unconfirmed
        if not eligible:
            reason = "; ".join(issues) or f"route {route} is absent"
            raise StudyError(f"No eligible endpoint for {model}: {reason}")
        def sort_key(row):
            prices = row["prices"]
            modes_ok = _reasoning_coverage(row, reasoning, generation, scoped, model, rules)
            native_ok = (options or {}).get("engine") != "native" or gateway_search.native_support(row, model, rules) is True
            search_ok = sum(not use or (native_ok and row["auto_tools"] and {"tools", "tool_choice"} <= set(row["parameters"]))
                            for use in (searches or (search,)))
            return (-modes_ok * search_ok, -modes_ok, -search_ok, Decimal(prices["prompt"] or "Infinity"),
                    Decimal(prices["completion"] or "Infinity"), row["tag"])
        chosen = min(eligible, key=sort_key)
        selected = dated_endpoint(catalog, model, chosen)
        if not text_supported:
            selected["modality_warning"] = "text input or output is not listed"
        return selected
    except (KeyError, TypeError, AttributeError, InvalidOperation) as exc:
        raise StudyError(f"Invalid OpenRouter endpoint facts for {model}: {exc}") from exc


def price_entry(facts, tariff=None):
    rates = facts["prices"]
    # Historical catalogs priced only the Exa fast request in their saved wire.
    search = ({"usd_per_search": None, "openrouter_search": tariff,
               "search_unit": "Server-tool search priced by engine, mode and returned results."} if tariff else
              {"usd_per_search": "0.007", "search_unit": "Exa fast search invocation",
               "search_engine": "exa", "enforced_search_unit": "invocation"})
    return {"provider": "openrouter", "models": [facts["model"]], "tier": "standard", "region": "global",
            "route": facts["tag"], "retrieved": facts["retrieved_at"][:10], "effective": None,
            "snapshot_at": facts["retrieved_at"], "sources": [facts["source"], SEARCH_SOURCE],
            "usd_per_million": {"input": rates["prompt"], "output": rates["completion"],
                                "cached": rates["input_cache_read"], "write_short": rates["input_cache_write"]},
            "usd_per_request": facts["per_request"], **search,
            "input_limit": facts["context"], "output_limit": facts["max_output"],
            "token_rules": "Rates apply to the selected upstream. A separate upstream account can fund inference."}


def request_endpoint(request):
    facts = request.get("gateway_endpoint")
    zdr = request.get("gateway_zdr", False) or (request.get("wire") or {}).get("provider", {}).get("zdr", False)
    if request.get("gateway_unlisted") and not request.get("route") and not zdr:
        return None
    if facts is None:
        return select_endpoint(read_snapshot(BUNDLED), request["model"], request.get("route"), zdr,
                               request["generation"], request["web_search"], options=request.get("search_options"))
    if facts["model"] != request["model"] or facts["tag"] != request.get("route"):
        raise StudyError("Saved OpenRouter endpoint differs from the requested model or route")
    validate_endpoint(facts, {}, False, zdr)
    return facts


def snapshot_source(facts):
    """Use the model index for an unsuccessful lookup and the endpoint URL for a hit."""
    sources = facts.get("sources") or []
    source = facts.get("source") or (sources[0] if isinstance(sources, list) and sources else None)
    return dict(source_kind="OpenRouter snapshot", source=source, date=(facts.get("retrieved_at") or "")[:10] or None)


def endpoint_warning(request, facts):
    if not facts:
        return "Model absent from snapshot. The gateway will select the endpoint", request.get("gateway_snapshot")
    source = snapshot_source(facts)
    if facts.get("modality_warning"):
        return facts["modality_warning"], source
    generation = request.get("generation_policy", {}).get("effective", request["generation"])
    try:
        validate_endpoint(facts, generation, request["web_search"], False)
    except StudyError as exc:
        return str(exc), source
    if request["web_search"]:
        try:
            issue = gateway_search.check_native(facts, request["model"], request.get("search_options", {}),
                                                request.get("model_rules"))
        except StudyError as exc:
            # Older listings omit this field. Only a family rule can then rule out native search.
            if "native_web_search" not in facts:
                source = rule_source(request, "native_search")
            return str(exc), source
        if issue:
            return issue, source
    return None
