"""Compare proposals to saved research plans and atomically admit compatible work."""

from dataclasses import asdict, dataclass, field, replace
import json
from pathlib import Path
import time

from ..planning import planner
from ..planning.conditions import capability_error
from .adapter import wire_request
from .duration import Traffic, traffic
from ..reporting.export_schema import EXPORT_SCHEMA_VERSION
from .journal import check_directory, connect, encode, require_dispatch
from .rejections import RejectedControls
from ..planning.planner import Admission, Cell, Comparison, Coordinate, ReasoningCoordinate, Plan, campaign_id, compare_cells, job_identity, research_digest
from ..accounting.pricing import load_catalog, snapshot
from ..providers.capabilities import LEGACY_OPENAI
from ..configuration.schema import StudyError
from ..configuration.search_locations import qualification
from ..accounting.spend import Balance, balance, proposed_budget
from ..configuration.study import output_locator


def locate(path: Path) -> tuple[Path, str | None]:
    path = path.absolute()
    if path.is_dir():
        return path, None
    output, study_id, key = output_locator(path)
    run_id = campaign_id(study_id, key)
    return output / run_id, run_id


def decode_cell(data: str) -> Cell:
    value = json.loads(data)
    fields = value["admission"]
    coord = fields["coordinate"]
    fields["coordinate"] = planner.coordinate(**coord)
    fields["tags"] = tuple(fields["tags"])
    admission_type = planner.SourcedAdmission if "provenance_id" in fields else Admission
    return Cell(admission_type(**fields), value["request"], value["endpoint_explicit"])


def verify_cell(cell: Cell, *, active: bool):
    admission, request = cell.admission, cell.request
    coord = admission.coordinate
    if isinstance(admission, planner.SourcedAdmission):
        source = admission.provenance
        if (not isinstance(source, dict) or coord.query_id != f"q-{admission.provenance_id}" or
                planner.digest("draft-provenance", source) != admission.provenance_id or
                ("narrative" in source and admission.narrative != source["narrative"]) or
                (admission.language, admission.variant) != (source.get("language"), source.get("variant"))):
            raise StudyError(f"Saved query provenance mismatch for {admission.job_id}")
    if (research_digest(request) != admission.request_digest or
        (coord.provider, coord.requested_model, coord.search_requested) !=
        (request["provider"], request["model"], request["web_search"]) or
        getattr(coord, "search_location_profile", "none") != (request.get("search_location") or {}).get("profile", "none") or
        (isinstance(coord, ReasoningCoordinate) and request.get("reasoning", {}).get("requested")
         != ("on" if coord.reasoning_requested else "off"))):
        raise StudyError(f"Saved request digest or coordinate mismatch for {admission.job_id}")
    if active and cell.dispatchable:
        mapping = planner.offline_mapping(request)
        if (mapping["wire"] is None or encode(mapping["wire"]) != encode(request["wire"]) or
                mapping["operation"] != request["operation"]):
            raise StudyError(f"Saved wire serialization changed for {admission.job_id}. Use a new run key.")


@dataclass(frozen=True)
class Job:
    original: Cell
    cell: Cell
    admitted_revision: int
    active_revision: int
    normal_limit: int
    scheduled_at: float

    @property
    def id(self):
        return self.original.admission.job_id

    @property
    def provider(self):
        return self.cell.admission.coordinate.provider


@dataclass
class Campaign:
    jobs: dict[str, Job]
    revision: int
    manifest: dict
    rejections: RejectedControls = field(default_factory=RejectedControls)


def read_campaign(db, expected_run: str | None = None) -> Campaign:
    latest = db.execute("SELECT * FROM revisions ORDER BY revision DESC LIMIT 1").fetchone()
    if latest is None:
        return Campaign({}, 0, {})
    try:
        manifest = json.loads(latest["manifest"])
        if planner.digest("manifest", manifest) != latest["manifest_digest"]:
            raise StudyError("Saved manifest fingerprint mismatch")
        if manifest.get("transport_mode") not in ("fake", "direct"):
            raise StudyError("Unknown saved transport mode")
        run_id = campaign_id(manifest["study_id"], manifest["key"])
        if run_id != manifest["run_id"] or (expected_run is not None and run_id != expected_run):
            raise StudyError("Campaign identity does not match its locator")
        jobs = {}
        for row in db.execute("SELECT * FROM jobs ORDER BY position"):
            original, active = (decode_cell(row[name]) for name in ("admitted", "active"))
            a, b = original.admission, active.admission
            verify_cell(original, active=False)
            verify_cell(active, active=False)
            if (a.job_id != job_identity(run_id, a.coordinate, a.request_digest) or
                    not (a.job_id == b.job_id == row["job_id"]) or a.run_id != run_id or
                    replace(a, request_digest=b.request_digest, capability=b.capability) != b or
                    encode(asdict(a.coordinate)) != row["coordinate"]):
                raise StudyError("Saved admission identity mismatch")
            jobs[a.job_id] = Job(original, active, row["admitted_revision"], row["active_revision"],
                                 row["normal_limit"], row["scheduled_at"])
        active_cells = [asdict(job.cell) for job in jobs.values()]
        spec = planner.digest("spec", [job.cell.admission.identity_fields() for job in jobs.values()])
        if encode(active_cells) != encode(manifest["cells"]) or spec != latest["spec_digest"]:
            raise StudyError("Saved jobs disagree with the admitted revision")
        return Campaign(jobs, latest["revision"], manifest, RejectedControls.load(db, jobs))
    except (KeyError, TypeError, ValueError) as exc:
        if isinstance(exc, StudyError):
            raise
        raise StudyError(f"Invalid saved campaign plan: {exc}") from exc


def pin_legacy_prices(db, campaign):
    """Freeze the first usable catalog without changing a historical manifest."""
    policy = campaign.manifest["policy"]
    budget = policy.get("budget", {})
    if "catalog" in budget:
        return campaign
    budget = budget | {"catalog": load_catalog(budget.get("price_catalog"))}
    manifest = campaign.manifest | {"policy": policy | {"budget": budget}}
    revision = campaign.revision + 1
    with db:
        db.execute("""INSERT INTO revisions SELECT ?, spec_digest, ?, ? FROM revisions WHERE revision=?""",
                   (revision, planner.digest("manifest", manifest), encode(manifest), campaign.revision))
    return replace(campaign, revision=revision, manifest=manifest)


@dataclass
class Preview:
    comparison: Comparison
    additions: list[Cell]
    upgrades: list[Cell]
    cells: list[Cell]
    transport: str
    previous_cap: str | None
    budget: dict
    balance: Balance
    rejections: RejectedControls
    traffic: Traffic | None = None

    def dispatchable(self, cell):
        return cell.dispatchable and not self.rejections.reason(cell)


def _upgrade_allowed(db, job: Job, proposed: Cell) -> bool:
    old = job.cell
    derived = {"adapter", "sdk", "sdk_version", "operation", "wire", "api_version", "reasoning", "generation_policy", "request_timeout",
               "capability_reason", "capability_matrix", "capability_source", "gateway_endpoint", "gateway_snapshot",
               "gateway_catalog"}
    if old.request["provider"] == "openrouter" and old.request.get("route") is None:
        derived.add("route")
    if not (old.endpoint_explicit or proposed.endpoint_explicit):
        derived.add("endpoint")
    def intent(request):
        material = {k: v for k, v in request.items() if k not in derived}
        location = material.pop("search_location", None)
        if location and location["fields"]:
            material["search_location"] = (location["profile"], location["fields"])
        return material
    if (old.request["adapter"] != "unimplemented/1" or old.admission.capability != "unverified" or
            not proposed.dispatchable or proposed.request["adapter"] == "unimplemented/1" or
            intent(old.request) != intent(proposed.request) or
            replace(old.admission, request_digest=proposed.admission.request_digest,
                    capability=proposed.admission.capability) != proposed.admission):
        return False
    evidence = db.execute("""SELECT 1 FROM attempts WHERE job_id=?
                             UNION ALL SELECT 1 FROM exposures WHERE job_id=? LIMIT 1""", (job.id, job.id))
    return evidence.fetchone() is None


def _target(request):
    return tuple(request[k] for k in ("provider", "model", "endpoint", "api_version", "region", "route"))


def _legacy_openai_cell(cell, existing):
    """Keep an existing fixture pair on its original implicit service tier."""
    request = cell.request
    wire = wire_request(request)
    if cell.admission.capability == "supported":
        if request["operation"] != "responses.create" or request["wire"] != wire | {"service_tier": "default"}:
            return cell
    elif not existing:
        return cell
    request = request | {"wire": wire, "adapter": LEGACY_OPENAI, "operation": "responses.create"}
    if cell.admission.capability != "supported":
        request["capability_reason"] = "Retained original offline fixture mapping"
    fingerprint = research_digest(request)
    admission = cell.admission
    return replace(cell, request=request, admission=replace(
        admission, capability="supported", request_digest=fingerprint,
        job_id=job_identity(admission.run_id, admission.coordinate, fingerprint)))


def _check_location_growth(retained, additions):
    if not additions:
        return
    profiles = {}
    legacy_openai = False
    for cell in retained:
        request = cell.request
        location = request.get("search_location")
        if location and location["fields"]:
            profiles[location["profile"]] = location["fields"]
        if request["provider"] == "openai" and request["web_search"]:
            legacy_openai |= any(t.get("type") == "web_search" and t.get("user_location") is None
                                 for t in (request.get("wire") or {}).get("tools", []))
    for cell in additions:
        request = cell.request
        location = request.get("search_location")
        if not location:
            continue
        if location["profile"] in profiles and profiles[location["profile"]] != location["fields"]:
            raise StudyError(f"Changed admitted location profile {location['profile']!r}. Use a new run.key.")
        if legacy_openai and request["provider"] == "openai" and request.get("wire"):
            raise StudyError("Retained OpenAI search cells omit user_location and use the historical US default. "
                             "Use a new run.key to admit the new search location wire.")


def compare(plan: Plan, campaign: Campaign, db=None, *, budget=None) -> Preview:
    mode = campaign.manifest.get("transport_mode", plan.study.transport or "fake")
    if mode not in ("fake", "direct") or (plan.study.transport is not None and plan.study.transport != mode):
        raise StudyError("A change of transport requires a new run key or output directory")
    known = {job.cell.admission.coordinate: job for job in campaign.jobs.values()}
    active = {coordinate: job.cell for coordinate, job in known.items()}
    upgrades = []
    candidates = []
    legacy_targets = {_target(job.cell.request) for job in known.values()
                      if job.cell.request["adapter"] == LEGACY_OPENAI}
    legacy_grok = any(req["provider"] == "xai" and req["model"] == "grok-4.3"
                      and "reasoning_effort" not in req["generation"] and "reasoning" not in req
                      and (req.get("wire") or {}).get("reasoning_effort") == "EFFORT_NONE"
                      for req in (j.cell.request for j in known.values()))
    for cell in plan.cells:
        job = known.get(cell.admission.coordinate)
        if job is None and legacy_grok and cell.request["provider"] == "xai" and cell.request["model"] == "grok-4.3":
            raise StudyError("This campaign contains Grok 4.3 with legacy EFFORT_NONE. Use a new run key for new Grok 4.3 cells.")
        if (mode == "direct" and plan.study.transport is None and not isinstance(cell.admission.coordinate, ReasoningCoordinate)
                and "study_skip" not in cell.request and "eligibility" not in cell.request.get("reasoning", {})
                and not qualification(cell.request)
                and not (plan.study.search_location and cell.request["web_search"])):
            status, reason = planner.assess(cell.request)
            if status == "unsupported":
                raise capability_error(cell.request, status, reason)
        if job is not None and _target(cell.request) in legacy_targets and job.cell.request["adapter"] == LEGACY_OPENAI:
            cell = _legacy_openai_cell(cell, existing=job is not None)
        if job is not None and job.cell.request["adapter"] != "unimplemented/1":
            # Compare the study's intent and labels, then use the immutable admission.
            # A pending job is checked against today's serializer at dispatch time.
            if (("reasoning" not in job.cell.request or cell.admission == job.cell.admission or
                 job.cell.request["adapter"] == LEGACY_OPENAI)
                    and planner.same_intent(job.cell.request, cell.request)
                    and (cell.admission.capability == job.cell.admission.capability
                         or job.cell.request["adapter"] == LEGACY_OPENAI)
                    and replace(cell.admission, job_id=job.id, request_digest=job.cell.admission.request_digest,
                                capability=job.cell.admission.capability) == job.cell.admission):
                candidates.append(job.cell)
                continue
        verify_cell(cell, active=True)
        if job is not None:
            cell = replace(cell, admission=replace(cell.admission, job_id=job.id))
            if cell.admission != job.cell.admission and _upgrade_allowed(db, job, cell):
                upgrades.append(cell)
                active[cell.admission.coordinate] = cell
        candidates.append(cell)
    comparison = compare_cells((c.admission for c in active.values()), (c.admission for c in candidates))
    comparison = replace(comparison, matched=comparison.matched - len(upgrades))
    additions = [c for c in candidates if c.admission.coordinate not in known]
    _check_location_growth(active.values(), additions)
    previous = campaign.manifest.get("policy", {}).get("budget", {})
    return Preview(comparison, additions, upgrades, [*active.values(), *additions], mode,
                   previous.get("max_usd"), proposed_budget(plan, previous) if budget is None else budget,
                   balance(db), campaign.rejections)


def preview(plan: Plan) -> Preview:
    directory = plan.study.output / plan.run_id
    check_directory(directory)
    if not (directory / "journal.sqlite").exists():
        return compare(plan, Campaign({}, 0, {}))
    with connect(directory, readonly=True) as db:
        campaign = read_campaign(db, plan.run_id)
        view = compare(plan, campaign, db)
        if view.additions:
            view.traffic = traffic(db, campaign, time.time())
        return view


def _manifest(plan, campaign, view):
    previous = campaign.manifest.get("policy", {})
    providers = dict(previous.get("providers", {}))
    for target in plan.study.targets:
        providers[target.provider] = {"max_in_flight": target.max_in_flight,
                                      "requests_per_minute": target.requests_per_minute}
    operations = asdict(plan.study.operations)
    if operations["request_timeout_seconds"] is None and "operations" in previous:
        operations["request_timeout_seconds"] = previous["operations"].get("request_timeout_seconds")
    version = campaign.manifest.get("cell_export_schema", 4)
    changes = view.additions + view.upgrades
    if not campaign.revision:
        version = EXPORT_SCHEMA_VERSION
    elif any(isinstance(c.admission, planner.SourcedAdmission) for c in changes):
        version = max(version, EXPORT_SCHEMA_VERSION)
    elif any("search_location" in c.request for c in changes):
        version = max(version, 6)
    elif any("gateway_pool" in c.request for c in changes):
        version = max(version, 5)
    return {"schema_version": 1, **({"cell_export_schema": version} if version != 4 else {}),
            "transport_mode": view.transport, "study_id": plan.study.id, "key": plan.study.key,
            "run_id": plan.run_id, "repetitions": plan.study.repetitions,
            "policy": {"operations": operations, "providers": providers, "budget": view.budget},
            "input_hashes": plan.study.input_hashes, "cells": [asdict(c) for c in view.cells]}


def admit(db, plan, campaign, view, now, fault, *, drafting=False):
    require_dispatch(db, drafting=drafting)
    if view.transport == "direct" and view.budget.get("max_usd") is not None:
        for cell in view.upgrades:
            if snapshot(view.budget["catalog"], cell.request)["entry"] is None:
                raise StudyError(f"Pinned catalog lacks {cell.request['provider']}/{cell.request['model']} "
                                 "for this route. Select a dated budget.price_catalog before activating the capped job.")
    manifest = _manifest(plan, campaign, view)
    encoded = encode(manifest)
    if campaign.revision and encoded == encode(campaign.manifest):
        return
    revision = campaign.revision + 1
    with db:
        db.execute("INSERT INTO revisions VALUES (?, ?, ?, ?)",
                   (revision, view.comparison.spec_digest, planner.digest("manifest", manifest), encoded))
        for cell in view.additions:
            value = encode(asdict(cell))
            db.execute("""INSERT INTO jobs(job_id, coordinate, admitted_revision, active_revision, admitted,
                          active, normal_limit, scheduled_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                       (cell.admission.job_id, encode(asdict(cell.admission.coordinate)), revision, revision,
                        value, value, plan.study.operations.max_attempts, now))
        for cell in view.upgrades:
            db.execute("UPDATE jobs SET active=?, active_revision=? WHERE job_id=?",
                       (encode(asdict(cell)), revision, cell.admission.job_id))
        fault("before_admission_commit")
    fault("after_admission")
