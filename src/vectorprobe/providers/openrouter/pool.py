"""Qualify OpenRouter endpoints against the single request that the gateway will receive."""

from dataclasses import dataclass

from . import catalog as gateway_catalog, search as gateway_search
from ...planning.request_policy import admission_policy, effective_generation
from ...configuration.schema import StudyError
from ...model_metadata.rules import for_request
from ...configuration.search_locations import gateway_issue


@dataclass(frozen=True)
class SavedPool:
    """Already dated endpoint facts from a single journal admission."""

    endpoints: list[dict]


def material_pool(request):
    """Keep the allowed deployments and their facts stable across listing refresh times."""
    if "gateway_pool" in request:
        return [{key: value for key, value in endpoint.items() if key not in {"retrieved_at", "source"}}
                for endpoint in request["gateway_pool"]]
    return None


def _qualify_endpoint(request, facts, assignment, scoped):
    model = request["model"]
    uncertainty = None
    generation = effective_generation(request)
    search = request["web_search"]
    gateway_catalog.validate_endpoint(facts, generation, search, request.get("gateway_zdr", False))
    limit = generation.get("max_output_tokens")
    if limit is not None:
        if not facts.get("max_output") or not facts.get("context"):
            uncertainty = "output or context limit is unverified"
        if facts.get("context") and limit > facts["context"]:
            raise StudyError("requested output exceeds the context length")
    if search:
        options = request["search_options"]
        location = request.get("search_location") or {}
        profiles = [location["fields"]] if location.get("fields") else location.get("paired_profiles")
        if profiles and (issue := gateway_issue(request, facts, profiles)):
            uncertainty = issue[1]
        override = request.get("model_rules")
        uncertainty = gateway_search.check_native(facts, model, options, override) or uncertainty
        engine = options.get("engine")
        if engine is None and {"mode", "max_uses", "max_results"} & options.keys():
            engine = {True: "native", False: "exa"}.get(gateway_search.native_support(facts, model, override))
            if engine is None:
                uncertainty = "search engine for the requested controls is unverified"
        if engine == "native" and ("mode" in options or "max_results" in options
                                   or ("max_uses" in options and not for_request(request).get("native_max_uses"))):
            raise StudyError("native search cannot enforce the requested search controls")
    candidate = request | {"route": facts["tag"], "gateway_endpoint": facts}
    policy = admission_policy(candidate, assignment, {}, scoped=scoped)["reasoning"]
    if issue := policy.get("eligibility"):
        if issue["status"] == "unsupported":
            raise StudyError(issue["reason"])
        uncertainty = issue["reason"]
    preferred = request["reasoning"]
    for field in ("effective_enabled", "controls", "capture"):
        if policy[field] != preferred[field]:
            raise StudyError("reasoning requires a different request on this endpoint")
    if policy["effective_enabled"] and "reasoning_effort" not in generation:
        if policy["provider_default"]["effort"] != preferred["provider_default"]["effort"]:
            raise StudyError("default reasoning effort differs from the preferred endpoint")
    return uncertainty


def qualify_pool(request, catalog, assignment, *, scoped=None):
    model, preferred = request["model"], request.get("route")
    inherited = isinstance(catalog, SavedPool)
    rows = catalog.endpoints if inherited else catalog["models"].get(model, {}).get("endpoints", [])
    allowed, considered = [], []
    for row in sorted(rows, key=lambda r: (r["tag"] != preferred, r["tag"])):
        tag = row["tag"]
        facts = row if inherited else gateway_catalog.dated_endpoint(catalog, model, row)
        precision, source = gateway_catalog.listed_precision(facts)
        failure = warning = None
        try:
            warning = _qualify_endpoint(request, facts, assignment, scoped)
        except (KeyError, TypeError, AttributeError):
            failure = "incomplete endpoint capability or pricing evidence"
        except StudyError as exc:
            failure = str(exc)
        if tag == preferred:
            # Structural validity and any ZDR requirement were checked at selection.
            if issue := failure or warning:
                request["reasoning"].setdefault("eligibility", {
                    "status": "unverified", "reason": issue, "provenance": gateway_catalog.snapshot_source(facts),
                })
            allowed.append(facts)
            disposition = "preferred"
        elif failure:
            disposition = failure
        else:
            allowed.append(facts)
            disposition = f"alternate (unconfirmed: {warning})" if warning else "alternate"
        considered.append({"tag": tag, "precision": precision, "precision_source": source,
                           "disposition": disposition})
    if not allowed or allowed[0]["tag"] != preferred:
        raise StudyError(f"Missing preferred endpoint {preferred} for {model}")
    request.update(gateway_pool=allowed, gateway_candidates=considered)
