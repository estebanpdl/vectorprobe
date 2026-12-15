"""Deterministic cell identities and append-only comparison of study requests."""

import hashlib
import json
from dataclasses import asdict, dataclass, field, replace
from functools import cache
from itertools import product
from typing import Iterable

from ..execution.adapter import wire_request
from ..knowledge import catalog as knowledge
from ..knowledge.evidence import apply_evidence, load_history
from ..providers.openrouter import catalog as gateway_catalog, pool as gateway_pool
from ..configuration import search_locations
from ..configuration.queries import provenance_fields
from ..providers.capabilities import ADAPTERS, LEGACY_OPENAI, MATRIX_VERSION, assess, assess_with_source
from ..providers.requests import OPERATIONS, fixture_wire
from ..accounting.pricing import load_catalog, snapshot
from .conditions import capability_error
from .request_policy import admission_policy
from ..configuration.schema import StudyError
from ..configuration.study import Study


def digest(kind: str, value) -> str:
    data = json.dumps({"version": 1, "kind": kind, "value": value}, sort_keys=True,
                      ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class Coordinate:
    query_id: str
    provider: str
    requested_model: str
    search_requested: bool
    repetition_index: int


@dataclass(frozen=True)
class ReasoningCoordinate(Coordinate):
    reasoning_requested: bool


@dataclass(frozen=True)
class LocationCoordinate(Coordinate):
    search_location_profile: str


@dataclass(frozen=True)
class ReasoningLocationCoordinate(ReasoningCoordinate):
    search_location_profile: str


def coordinate(query_id, provider, requested_model, search_requested, repetition_index,
               reasoning_requested=None, search_location_profile=None):
    parts = (query_id, provider, requested_model, search_requested, repetition_index)
    if search_location_profile not in (None, "none"):
        if reasoning_requested is None:
            return LocationCoordinate(*parts, search_location_profile)
        return ReasoningLocationCoordinate(*parts, reasoning_requested, search_location_profile)
    return Coordinate(*parts) if reasoning_requested is None else ReasoningCoordinate(*parts, reasoning_requested)


def job_identity(run_id: str, coordinate: Coordinate, request_digest: str) -> str:
    return digest("job", {"run_id": run_id, "coordinate": asdict(coordinate), "request_digest": request_digest})


def research_digest(request: dict) -> str:
    if not isinstance(request, dict):
        raise ValueError("expected a saved request object")
    provenance = {"adapter", "sdk", "sdk_version", "capability_matrix", "capability_reason", "gateway_endpoint",
                  "capability_source", "gateway_snapshot", "gateway_catalog", "gateway_zdr", "gateway_candidates",
                  "reasoning", "generation_policy", "request_timeout"}
    material = {key: value for key, value in request.items() if key not in provenance}
    location = material.pop("search_location", None)
    if location and location["fields"]:
        material["search_location"] = {"profile": location["profile"], "fields": location["fields"]}
    if "gateway_pool" in material:
        material["gateway_pool"] = gateway_pool.material_pool(request)
    return digest("research-request", material)


@dataclass(frozen=True)
class Admission:
    run_id: str
    job_id: str
    coordinate: Coordinate
    request_digest: str
    language: str
    narrative: str | None
    variant: str | None
    tags: tuple[str, ...]
    capability: str

    def identity_fields(self) -> dict:
        fields = asdict(self)
        fields.update(fields.pop("coordinate"))
        return fields


@dataclass(frozen=True)
class SourcedAdmission(Admission):
    provenance_id: str
    provenance: dict


@dataclass(frozen=True)
class Cell:
    admission: Admission
    request: dict
    endpoint_explicit: bool = False

    @property
    def dispatchable(self):
        # Older unverified admissions were placeholders with no serialized request.
        return self.admission.capability == "supported" or (
            self.admission.capability == "unverified" and self.request["wire"] is not None
        )


@dataclass(frozen=True)
class Plan:
    study: Study
    run_id: str
    cells: tuple[Cell, ...]
    history: dict = field(default_factory=dict, compare=False, repr=False)
    knowledge_warning: str | None = None


def campaign_id(study_id: str, key: str) -> str:
    return digest("run", {"study_id": study_id, "key": key})


def offline_mapping(request: dict) -> dict:
    provider = request["provider"]
    saved = request.get("adapter")
    if saved == LEGACY_OPENAI and provider == "openai":
        return {"adapter": saved, "operation": OPERATIONS[provider], "wire": wire_request(request)}
    if saved == "unimplemented/1":
        return {"adapter": saved, "operation": None, "wire": None}
    if saved is not None and saved != ADAPTERS.get(provider):
        raise StudyError(f"Unknown saved request mapping {saved} for {provider}")
    capability, reason = assess(request)
    provenance = {"capability_matrix": MATRIX_VERSION, "capability_reason": reason}
    if saved is None and capability == "unsupported":
        return {"adapter": "unimplemented/1", "operation": None, "wire": None, **provenance}
    return {"adapter": ADAPTERS[provider], "operation": OPERATIONS[provider],
            "wire": fixture_wire(request), **provenance}


def _saved_cells(study, run_id):
    directory = study.output / run_id
    if not (directory / "journal.sqlite").is_file():
        return {}
    from ..execution.campaign import read_campaign
    from ..execution.journal import connect
    with connect(directory, readonly=True) as db:
        jobs = read_campaign(db, run_id).jobs.values()
        return {job.cell.admission.coordinate: job.cell for job in jobs}


def requires_zdr(request):
    return bool(request.get("gateway_zdr") or (request.get("wire") or {}).get("provider", {}).get("zdr"))


def same_intent(old, proposed):
    fields = ("provider", "model", "api_version", "endpoint", "region", "route", "generation", "system_prompt",
              "prompt", "web_search", "search_options")
    def location(req):
        spec = req.get("search_location") or {}
        return spec.get("profile", "none"), spec.get("fields", {}), spec.get("paired_profiles", [])
    return (all(old[k] == proposed[k] for k in fields) and location(old) == location(proposed)
            and all(old.get(k) == proposed.get(k) for k in ("model_rules", "study_skip", "gateway_defaults"))
            and requires_zdr(old) == requires_zdr(proposed)
            and gateway_pool.material_pool(old) == gateway_pool.material_pool(proposed))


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
            rows = [facts, *request.get("gateway_pool", ()), *request.get("gateway_candidates", ())]
            if gateway_catalog.resolve_route(self.target.model, pin, rows) != facts["tag"]:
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


def _gateway_targets(study, admitted):
    targets = {t.model: t for t in study.targets if t.provider == "openrouter"}
    if not targets:
        return {}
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

    def snapshot_for(model):
        legacy = model in references and (references[model] or {}).get("origin", "sidecar") == "sidecar"
        if legacy and path and path.exists():
            return local(path, "sidecar")
        shared = current()
        if shared and shared.covers(model):
            return shared
        if path and path.exists():
            return local(path, "sidecar")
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

    selected = {}
    for model, target in targets.items():
        prior = saved.get(model)
        if prior and not target.allow_fallbacks and target.route in (None, prior["tag"]):
            # Replaying an exact pin needs no current catalog. Only a new
            # condition needs to consult a listing before it can be admitted.
            selected[model] = _SavedRoutes(target, admissions[model], pin_reference=pin_reference, lookup=listed)
        else:
            selected[model] = listed(model) or _SavedRoutes(target, admissions[model])
    return selected


def _request(study, query, target, coord, gateway, profile, assignment, prior):
    search = coord.search_requested
    condition = (search, assignment, profile)
    request = {"provider": target.provider, "model": target.model, "api_version": target.api_version,
               "endpoint": target.endpoint, "region": target.region, "route": target.route,
               "generation": target.generation_for(assignment), "system_prompt": study.system_prompt, "prompt": query.text,
               "web_search": search, "search_options": target.search if search else {}}
    if target.rules:
        request["model_rules"] = target.rules
    axes = {"web_search": search, "reasoning": assignment, "search_location": profile}
    for skip in target.skip:
        if all(axes[k] == v for k, v in skip.items()):
            request["study_skip"] = skip
            break
    if "study_skip" in request and target.provider == "openrouter":
        # A historical exclusion can have a resolved tag or gateway defaults
        # in its digest. Recheck the study fields against that same admission.
        if prior and prior.admission.capability == "skipped":
            request.update((key, value) for key, value in prior.request.items()
                           if key == "route" or key.startswith("gateway_"))
            condition = coord
            gateway = None
        elif isinstance(gateway, _SavedRoutes):
            request["route"] = None
            gateway = None
    elif isinstance(gateway, _SavedRoutes):
        # Repetitions can have distinct pools and retrieval dates.
        condition, gateway = gateway.for_cell(coord)
    if search:
        location = search_locations.design(target.provider, profile, study.search_locations.get(profile, {}))
        if gateway and profile == "none" and study.search_location:
            paired = [fields for name in study.search_location if (fields := study.search_locations.get(name))
                      and search_locations.gateway_issue(request, gateway[0], [fields]) is None]
            if paired:
                location["paired_profiles"] = paired
        request["search_location"] = location
    if gateway:
        facts, zdr, _, reference = gateway
        if reference:
            request["gateway_catalog"] = reference
        if "tag" in facts:
            request.update(route=facts["tag"], gateway_endpoint=facts)
        else:
            request.update(gateway_unlisted=True, gateway_defaults=target.allow_fallbacks, gateway_snapshot=facts)
        if zdr:
            request["gateway_zdr"] = True
    return request, condition, gateway


def _qualify(request, study, assignment, catalogs, gateway, scoped):
    if "study_skip" in request:
        mode = "provider_default" if assignment is None else "on" if assignment else "off"
        request.update(reasoning={"requested": mode, "controls": {}, "capture": {}, "effective_enabled": assignment,
                                  "provider_default": None, "origins": {}, "capture_origin": None, "visibility": None},
                       adapter="unimplemented/1", operation=None, wire=None, capability_matrix=MATRIX_VERSION,
                       capability_reason="Skipped by study TOML")
        return request, research_digest(request), "skipped"
    entry = {}
    for catalog in catalogs:
        # A price-only supplement may not establish an API maximum.
        facts = snapshot(catalog, request)["entry"] or {}
        if facts.get("output_limit") or not entry:
            entry = facts
        if entry.get("output_limit"):
            break
    request = request | admission_policy(request, assignment, entry, timeout=study.operations.request_timeout_seconds,
                                         scoped=scoped)
    if gateway and gateway[2] is not None:
        gateway_pool.qualify_pool(request, gateway[2], assignment, scoped=scoped)
    status, reason, source = assess_with_source(request)
    if status == "unsupported":
        raise capability_error(request, status, reason)
    if source:
        request["capability_source"] = source
    request.update(offline_mapping(request))
    if request["wire"] is None and status == "supported":
        status = "unverified"
    return request, research_digest(request), status


def compile_plan(study: Study, *, system_prompts: dict[str, str] | None = None) -> Plan:
    run_id = campaign_id(study.id, study.key)
    saved = _saved_cells(study, run_id)
    gateways = _gateway_targets(study, saved)
    history, warning = load_history() if system_prompts is None else ({}, None)
    catalogs = [load_catalog()]
    if study.budget.price_catalog:
        catalogs.insert(0, load_catalog(study.budget.price_catalog))
    conditions = list(product(study.search, study.reasoning))
    if len(conditions) == 4:
        conditions = [conditions[i] for i in (0, 3, 1, 2)]
    conditions = [(search, assignment, profile) for search, assignment in conditions
                  for profile in ((study.search_location or ("none",)) if search else (None,))]
    cells = []
    for group, (query, target) in enumerate(product(study.queries, study.targets)):
        mappings = {}
        source = provenance_fields(query)
        admission_type = SourcedAdmission if source else Admission
        selection = gateways.get(target.model) if target.provider == "openrouter" else None
        for repetition in range(1, study.repetitions + 1):
            offset = (group + repetition - 1) % len(conditions) if study.reasoning != (None,) else 0
            for search, assignment, profile in conditions[offset:] + conditions[:offset]:
                coord = coordinate(query.id, target.provider, target.model, search, repetition, assignment, profile)
                prior = saved.get(coord)
                request, condition, gateway = _request(study, query, target, coord, selection, profile, assignment, prior)
                if system_prompts is not None:
                    request["system_prompt"] = system_prompts[query.id]
                if (prior and not target.allow_fallbacks and prior.request["adapter"] != "unimplemented/1"
                        and getattr(prior.admission, "provenance_id", None) == source.get("provenance_id")
                        and same_intent(prior.request, request)):
                    a = prior.admission
                    if (a.language, a.narrative, a.variant, a.tags) == (query.language, query.narrative, query.variant, query.tags):
                        if "reasoning" not in prior.request or (target.provider == "openrouter" and search):
                            cells.append(prior)
                            continue
                        mapping = offline_mapping(prior.request)
                        if (mapping["wire"], mapping["operation"]) == (prior.request["wire"], prior.request["operation"]):
                            cells.append(prior)
                            continue
                if condition not in mappings:
                    mappings[condition] = _qualify(request, study, assignment, catalogs, gateway,
                                                   target.reasoning_settings.get(assignment))
                request, fingerprint, capability = mappings[condition]
                if not prior or prior.request["adapter"] == "unimplemented/1":
                    request, capability = apply_evidence(request, capability, history)
                elif (prior.admission.request_digest == fingerprint and
                      prior.request.get("capability_source", {}).get("source_kind") == "learned"):
                    capability = prior.admission.capability
                job_id = job_identity(run_id, coord, fingerprint)
                admission = admission_type(run_id, job_id, coord, fingerprint, query.language, query.narrative,
                                           query.variant, query.tags, capability, **source)
                if prior and prior.admission == admission:
                    cells.append(prior)
                    continue
                cells.append(Cell(admission, request, target.endpoint_explicit))
    return Plan(study, run_id, tuple(cells), history, warning)


@dataclass(frozen=True)
class Comparison:
    matched: int
    kept: int
    added: tuple[Admission, ...]
    union: tuple[Admission, ...]

    @property
    def spec_digest(self) -> str:
        return digest("spec", [cell.identity_fields() for cell in self.union])


def compare_cells(admitted: Iterable[Admission], proposed: Iterable[Admission]) -> Comparison:
    """Preserve prior order and identities. Refuse the entire proposal on a conflict."""
    prior = tuple(admitted)
    known = {cell.coordinate: cell for cell in prior}
    if len(known) != len(prior):
        raise StudyError("campaign includes a duplicate admitted coordinate")
    run_id = prior[0].run_id if prior else None
    if any(cell.run_id != run_id for cell in prior):
        raise StudyError("admitted cells belong to different campaigns")
    seen = set()
    added = []
    matched = 0
    for cell in proposed:
        if run_id is None:
            run_id = cell.run_id
        if cell.run_id != run_id:
            raise StudyError("cannot compare cells from different campaigns")
        coord = cell.coordinate
        if coord in seen:
            raise StudyError(f"duplicate proposed coordinate: {coord}")
        seen.add(coord)
        if coord not in known:
            added.append(cell)
        elif known[coord] == cell:
            matched += 1
        else:
            raise StudyError(f"changed overlapping cell {coord}; use a new run.key for a different study design")
    return Comparison(matched, len(prior) - matched, tuple(added), prior + tuple(added))
