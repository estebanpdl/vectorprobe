"""Deterministic cell identities and append-only comparison of study requests."""

import hashlib
import json
from dataclasses import asdict, dataclass
from itertools import product
from typing import Iterable

from .adapter import wire_request
from . import gateway_catalog
from .providers import capabilities
from .providers.capabilities import ADAPTERS, LEGACY_OPENAI, MATRIX_VERSION, assess
from .providers.requests import OPERATIONS, fixture_wire
from .schema import StudyError
from .study import Study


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


def job_identity(run_id: str, coordinate: Coordinate, request_digest: str) -> str:
    return digest("job", {"run_id": run_id, "coordinate": asdict(coordinate), "request_digest": request_digest})


def research_digest(request: dict) -> str:
    if not isinstance(request, dict):
        raise ValueError("expected a saved request object")
    provenance = {"adapter", "sdk", "sdk_version", "capability_matrix", "capability_reason", "gateway_endpoint", "gateway_zdr"}
    return digest("research-request", {key: value for key, value in request.items() if key not in provenance})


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
class Cell:
    admission: Admission
    request: dict
    endpoint_explicit: bool = False


@dataclass(frozen=True)
class Plan:
    study: Study
    run_id: str
    cells: tuple[Cell, ...]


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
    if saved is None and capability != "supported":
        return {"adapter": "unimplemented/1", "operation": None, "wire": None, **provenance}
    return {"adapter": ADAPTERS[provider], "operation": OPERATIONS[provider],
            "wire": fixture_wire(request), **provenance}


def _gateway_targets(study, run_id):
    targets = [t for t in study.targets if t.provider == "openrouter"]
    if not targets:
        return {}
    saved = {}
    legacy_zdr = set()
    directory = study.output / run_id
    if (directory / "journal.sqlite").is_file():
        from .campaign import read_campaign
        from .journal import connect
        with connect(directory, readonly=True) as db:
            for job in read_campaign(db, run_id).jobs.values():
                request = job.cell.request
                facts = request.get("gateway_endpoint")
                if facts:
                    saved[facts["model"]] = facts
                elif request["provider"] == "openrouter" and (request.get("wire") or {}).get("provider", {}).get("zdr"):
                    legacy_zdr.add(request["model"])
    path = gateway_catalog.sidecar(study.source_path) if study.source_path else None
    catalog = None
    selected = {}
    for target in targets:
        prior = saved.get(target.model)
        zdr = target.zdr if target.zdr is not None else target.model in legacy_zdr
        if prior and (target.route is None or target.route == prior["tag"]):
            gateway_catalog.validate_endpoint(prior, target.generation, any(study.search), zdr)
            selected[target.model] = prior, zdr
            continue
        if catalog is None:
            catalog = gateway_catalog.read_snapshot(path if path and path.exists() else gateway_catalog.BUNDLED)
        facts = gateway_catalog.select_endpoint(catalog, target.model, target.route, zdr, target.generation, any(study.search))
        selected[target.model] = facts, zdr
    return selected


def compile_plan(study: Study) -> Plan:
    run_id = campaign_id(study.id, study.key)
    gateways = _gateway_targets(study, run_id)
    cells = []
    for query, target in product(study.queries, study.targets):
        requests = {}
        for search in study.search:
            request = {
                "provider": target.provider, "model": target.model,
                "api_version": target.api_version, "endpoint": target.endpoint,
                "region": target.region, "route": target.route, "generation": target.generation,
                "system_prompt": study.system_prompt, "prompt": query.text,
                "web_search": search, "search_options": target.search if search else {},
            }
            if target.provider == "openrouter":
                facts, zdr = gateways[target.model]
                request.update(route=facts["tag"], gateway_endpoint=facts)
                if zdr:
                    request["gateway_zdr"] = True
            if target.provider == "openrouter" or study.transport == "direct":
                status, reason = capabilities.assess(request)
                if status != "supported":
                    raise StudyError(f"{target.provider} {target.model}: {reason}")
            request.update(offline_mapping(request))
            capability = "supported"
            if request["wire"] is None:
                capability = "unsupported" if assess(request)[0] == "unsupported" else "unverified"
            requests[search] = (request, research_digest(request), capability)
        for repetition, search in product(range(1, study.repetitions + 1), study.search):
            request, fingerprint, capability = requests[search]
            coord = Coordinate(query.id, target.provider, target.model, search, repetition)
            job_id = job_identity(run_id, coord, fingerprint)
            admission = Admission(run_id, job_id, coord, fingerprint, query.language, query.narrative,
                                  query.variant, query.tags, capability)
            cells.append(Cell(admission, request, target.endpoint_explicit))
    return Plan(study, run_id, tuple(cells))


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
