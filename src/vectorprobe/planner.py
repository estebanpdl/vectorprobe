"""Deterministic cell identities and append-only comparison of study requests."""

import hashlib
import json
from dataclasses import asdict, dataclass
from itertools import product
from typing import Iterable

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
    return digest("research-request", {key: value for key, value in request.items() if key != "adapter"})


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


@dataclass(frozen=True)
class Plan:
    study: Study
    run_id: str
    cells: tuple[Cell, ...]


def compile_plan(study: Study) -> Plan:
    run_id = digest("run", {"study_id": study.id, "key": study.key})
    cells = []
    for query, target in product(study.queries, study.targets):
        requests = {}
        contract = "openai-responses-fixture/1" if target.provider == "openai" else "unimplemented/1"
        capability = "supported" if target.provider == "openai" else "unverified"
        for search in study.search:
            request = {
                "adapter": contract, "provider": target.provider, "model": target.model,
                "api_version": target.api_version, "endpoint": target.endpoint,
                "region": target.region, "route": target.route, "generation": target.generation,
                "system_prompt": study.system_prompt, "prompt": query.text,
                "web_search": search, "search_options": target.search if search else {},
            }
            requests[search] = (request, research_digest(request))
        for repetition, search in product(range(1, study.repetitions + 1), study.search):
            request, fingerprint = requests[search]
            coord = Coordinate(query.id, target.provider, target.model, search, repetition)
            job_id = job_identity(run_id, coord, fingerprint)
            admission = Admission(run_id, job_id, coord, fingerprint, query.language, query.narrative,
                                  query.variant, query.tags, capability)
            cells.append(Cell(admission, request))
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
