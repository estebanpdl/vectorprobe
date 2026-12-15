"""Resolve OpenRouter listings and historical admissions within one study plan."""

from dataclasses import replace
from functools import cache

from ..configuration.schema import StudyError
from ..knowledge import catalog as knowledge
from ..providers.openrouter import catalog as gateway_catalog, pool as gateway_pool


def requires_zdr(request):
    return bool(request.get("gateway_zdr") or (request.get("wire") or {}).get("provider", {}).get("zdr"))


def _saved_endpoints(request):
    preferred = request.get("gateway_endpoint") or {"tag": request["route"]}
    return [preferred, *request.get("gateway_pool", ()), *request.get("gateway_candidates", ())]


class _SavedRoutes:
    """Resolve a pin or missing listing from the matching admission."""

    def __init__(self, target, requests, *, pin_reference=None, lookup=None):
        self.target = target
        self.requests = requests
        self.pin_reference = pin_reference
        self.lookup = lookup
        self.latest = {}
        for coord in requests:
            # The coordinate includes the query, search, reasoning and location.
            key = replace(coord, repetition_index=1)
            if key not in self.latest or coord.repetition_index > self.latest[key].repetition_index:
                self.latest[key] = coord

    def for_cell(self, coord):
        source = coord if coord in self.requests else self.latest.get(replace(coord, repetition_index=1))
        if source is None:
            if self.lookup and (listed := self.lookup(self.target.model)):
                return replace(coord, repetition_index=1), listed
            raise gateway_catalog.RouteError(f"No saved route for {self.target.model} and this condition. "
                                             "Use refresh-models STUDY.toml")
        request = self.requests[source]
        facts = request["gateway_endpoint"]
        pin = self.target.route
        if pin and pin != facts["tag"]:
            if gateway_catalog.resolve_route(self.target.model, pin, _saved_endpoints(request)) != facts["tag"]:
                raise gateway_catalog.RouteError(f'route "{pin}" differs from the saved endpoint '
                                                 f'for {self.target.model}. Use a new run key')
        zdr = self.target.zdr if self.target.zdr is not None else requires_zdr(request)
        gateway_catalog.validate_endpoint(facts, {}, False, zdr)
        pool = None
        if self.target.allow_fallbacks:
            if not request.get("gateway_pool"):
                raise gateway_catalog.RouteError(f"No saved fallback pool for {self.target.model}")
            pool = gateway_pool.SavedPool(request["gateway_pool"])
        reference = (self.pin_reference(request) if self.pin_reference else
                     {"origin": "inherited", "retrieved_at": facts.get("retrieved_at")})
        return source, (facts, zdr, pool, reference)


def _legacy_pin_matches(target, saved, snapshot_for):
    pin, tag = target.route, saved["route"]
    if pin is None or pin == tag:
        return True
    if tag is None:
        return False

    # A shorter string may itself name a different endpoint. Resolve it
    # against the listing before falling back to this admission's tags.
    listing = snapshot_for(target.model, legacy_skip=True)
    rows = listing.data["models"].get(target.model, {}).get("endpoints") if listing else None
    try:
        return gateway_catalog.resolve_route(target.model, pin, rows or _saved_endpoints(saved)) == tag
    except gateway_catalog.RouteError:
        return False
    except (KeyError, TypeError, AttributeError) as exc:
        raise StudyError(f"Invalid OpenRouter endpoint facts for {target.model}: {exc}") from exc


def _check_exclusion(target, coord, request, saved, snapshot_for):
    """Compare study settings before restoring any derived gateway fields."""
    previous = saved.get("gateway_skip_settings")
    if previous is not None:
        same_pin = target.route == previous["route"] or (
            target.route is not None and target.route == saved["route"])
        same_fallbacks = target.allow_fallbacks == previous["allow_fallbacks"]
    else:
        same_pin = _legacy_pin_matches(target, saved, snapshot_for)
        # A skipped request never qualified a pool, even with fallbacks enabled.
        same_fallbacks = "gateway_defaults" not in saved or target.allow_fallbacks == saved["gateway_defaults"]
    if not (same_pin and same_fallbacks and request.get("study_skip") == saved["study_skip"]):
        raise StudyError(f"changed overlapping cell {coord}. Use a new run.key for different study settings")


def gateway_resolver(study, admitted, conditions):
    """Delay listing and pin selection until a cell actually needs them."""
    targets = {t.model: t for t in study.targets if t.provider == "openrouter"}
    if not targets:
        return None
    saved = {}
    saved_zdr = set()
    admissions = {}
    references = {}
    for cell in admitted.values():
        req = cell.request
        if req["provider"] == "openrouter":
            model = req["model"]
            references.setdefault(model, req.get("gateway_catalog"))
            if facts := req.get("gateway_endpoint"):
                requests = admissions.setdefault(model, {})
                if "study_skip" in req:
                    continue
                saved[model] = facts
                references[model] = req.get("gateway_catalog")
                requests[cell.admission.coordinate] = req
            if requires_zdr(req):
                saved_zdr.add(model)

    # Read each source at most once per plan, even if a refresh publishes a new pointer meanwhile.
    path = gateway_catalog.sidecar(study.source_path) if study.source_path else None
    current = cache(knowledge.current_snapshot)
    local = cache(knowledge.local_snapshot)

    def pin_reference(request):
        model, facts = request["model"], request["gateway_endpoint"]
        reference = request.get("gateway_catalog")
        if reference and reference.get("origin") != "inherited":
            return reference
        # A pre-fingerprint pin can predate the shared store. A matching tag
        # alone cannot establish the date, price or capabilities it carried.
        source = (path, "sidecar") if path and path.exists() else (gateway_catalog.BUNDLED, "bundled")
        try:
            original = local(*source)
            candidate = gateway_catalog.select_endpoint(original.data, model, facts["tag"], False, {}, False)
        except StudyError:
            pass
        else:
            if candidate == facts:
                return original.reference()
        return {"origin": "inherited", "retrieved_at": facts.get("retrieved_at")}

    @cache
    def snapshot_for(model, *, legacy_skip=False):
        legacy = model in references and (references[model] or {}).get("origin", "sidecar") == "sidecar"
        if legacy and path and path.exists():
            sidecar = local(path, "sidecar")
            if not legacy_skip or sidecar.covers(model):
                return sidecar
        shared = current()
        if shared and shared.covers(model):
            return shared
        if path and path.exists():
            return local(path, "sidecar")
        if legacy_skip:
            # A bundled baseline cannot establish what an older study pinned.
            return None
        baseline = local(gateway_catalog.BUNDLED, "bundled")
        if model in baseline.data["models"]:
            return baseline
        return shared or baseline

    @cache
    def listed(model):
        target = targets[model]
        prior = saved.get(model)
        zdr = target.zdr if target.zdr is not None else model in saved_zdr
        listing = snapshot_for(model)
        catalog = listing.data
        route = target.route or (prior and prior["tag"])
        rows = catalog["models"].get(model, {}).get("endpoints")
        if not rows and model in admissions:
            return None
        if not route and not zdr and not rows:
            stamp = listing.unavailable_at(model) or catalog["retrieved_at"]
            source = gateway_catalog.snapshot_source({"sources": catalog.get("sources"), "retrieved_at": stamp})
            return source, False, None, listing.reference()
        facts = gateway_catalog.select_endpoint(catalog, model, route, zdr, target.generation,
                                                any(study.search), reasoning=study.reasoning, searches=study.search,
                                                options=target.search, reasoning_settings=target.reasoning_settings,
                                                rules=target.rules)
        return facts, zdr, catalog if target.allow_fallbacks else None, listing.reference()

    @cache
    def select(model):
        target = targets[model]
        if model in references and all(target.skip_for(*axes) is not None for axes in conditions):
            # New exclusions for an admitted model need no endpoint selection.
            return None
        prior = saved.get(model)
        if prior and not target.allow_fallbacks and target.route in (None, prior["tag"]):
            # A new dispatchable condition needs a listing even when a
            # matching single-endpoint repetition can replay without one.
            return _SavedRoutes(target, admissions[model], pin_reference=pin_reference, lookup=listed)
        return listed(model) or _SavedRoutes(target, admissions[model])

    def for_cell(target, coord, prior, request, condition):
        if prior and prior.admission.capability == "skipped":
            _check_exclusion(target, coord, request, prior.request, snapshot_for)
            request.update((key, value) for key, value in prior.request.items()
                           if key == "route" or key.startswith("gateway_"))
            return coord, None

        selection = select(target.model)
        if "study_skip" in request:
            request["gateway_skip_settings"] = {"route": target.route, "allow_fallbacks": target.allow_fallbacks}
            # Keep available listing facts for mixed studies. Never look up
            # an inherited route or fallback pool for an excluded condition.
            if selection is None or isinstance(selection, _SavedRoutes):
                request["route"] = None
                return condition, None

        if isinstance(selection, _SavedRoutes):
            return selection.for_cell(coord)
        return condition, selection

    return for_cell
