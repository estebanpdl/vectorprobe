"""Read paired study exports and index the takes available for comparison."""

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
from pathlib import Path
import re
from typing import NamedTuple

import pyarrow as pa
import pyarrow.parquet as pq
import streamlit as st

from ..auth.schema import AuthError
from ..evidence.provider_errors import ERROR_FIELDS, ERROR_VALUES
from ..reporting.export_schema import (
    COLUMNS_BY_VERSION, COLUMNS_V4, EXPORT_SCHEMA_VERSION, MANUAL_COLUMNS, PLANNED_COLUMNS, PROVENANCE_COLUMNS,
)
from ..reporting.manual_projection import prompt_hash
from .export_files import ExportError, ExportPair, Take, discover_exports
from .manual_data import ManualData, ManualIndex


class Coordinate(NamedTuple):
    query_id: str
    language: str
    provider: str
    model: str
    route: str | None
    search_requested: bool
    reasoning_arm: str
    repetition: int
    variant: str | None
    location_profile: str | None = None
    location_fields: tuple = ()
    historical_location: str | None = None


@dataclass
class StudyData:
    study_id: str | None
    campaigns: tuple[str, ...]
    takes: dict[Coordinate, tuple[Take, ...]]
    sources: dict[tuple[str, str], tuple[dict, ...]]
    manual: ManualData = field(default_factory=ManualData)

    def for_location(self, profile, *, qualified_only=False):
        """Filter by requested profile, optionally keeping only observed comparable executions."""
        matching = {key: group for key, group in self.takes.items() if key.location_profile == profile}
        if not qualified_only:
            return matching
        result = {}
        for key, group in matching.items():
            kept = []
            for take in group:
                evidence = _structured(take.cell.get("search_location_evidence")) or {}
                if (evidence.get("disposition") in {"neutral", "localized_request"}
                        and evidence.get("search_observed") == "used"
                        and evidence.get("native_comparison") is not False):
                    kept.append(take)
            if kept:
                result[key] = tuple(kept)
        return result


def _fingerprint(pairs):
    def stamp(path):
        stat = path.stat()
        return stat.st_mtime_ns, stat.st_size

    return tuple((pair, stamp(pair.cells), stamp(pair.sources)) for pair in pairs)


_CELL_KEYS = {"schema_version", "study_id", "run_id", "job_id", "attempt_id", "query_id", "language",
              "provider", "requested_model", "requested_route", "search_requested", "reasoning_condition",
              "repetition_index", "status", "scheduled_at", "ended_at", "source_count"}
_SOURCE_KEYS = {"run_id", "job_id", "attempt_id", "rank", "kind", "url"}


def _read_pair(pair):
    with pq.ParquetFile(pair.cells) as parquet:
        names = set(parquet.schema_arrow.names)
        if "schema_version" not in names or not pa.types.is_integer(parquet.schema_arrow.field("schema_version").type):
            raise ExportError(f"Unknown export schema in {pair.campaign}: expected an integer schema_version.")
        versions = parquet.read(columns=["schema_version"]).column(0).unique().to_pylist()
        if versions and (len(versions) != 1 or versions[0] not in COLUMNS_BY_VERSION):
            raise ExportError(f"Unknown export schema in {pair.campaign}: expected 4 through {EXPORT_SCHEMA_VERSION}, found {versions}.")
        if versions and versions[0] >= 6 and not {"search_location_profile", "search_location_requested",
                                                  "search_location_reported", "search_location_evidence"} <= names:
            raise ExportError(f"Missing search location columns in {pair.campaign}.")
        if versions and versions[0] >= 7 and not set(ERROR_FIELDS) <= names:
            raise ExportError(f"Missing provider error columns in {pair.campaign}.")
        if versions and versions[0] >= 8 and not {c.name for c in COLUMNS_BY_VERSION[versions[0]]} <= names:
            raise ExportError(f"Missing schema {versions[0]} cell columns in {pair.campaign}.")
        if not versions:
            legacy = {column.name for column in COLUMNS_V4}
            schemas = [{column.name for column in cols} for cols in COLUMNS_BY_VERSION.values()]
            if names not in schemas and names != legacy - {"listed_route_precision"}:
                raise ExportError(f"Unknown export schema in empty campaign {pair.campaign}.")
        if missing := sorted(_CELL_KEYS - names):
            raise ExportError(f"Missing cell columns in {pair.campaign}: {', '.join(missing)}.")
        cells = parquet.read().to_pylist()
    with pq.ParquetFile(pair.sources) as parquet:
        expected = _SOURCE_KEYS
        if "row_kind" in names:
            expected = expected | {"observation_revision_id", "label", "study_id", "query_id", "language"}
        if missing := sorted(expected - set(parquet.schema_arrow.names)):
            raise ExportError(f"Missing source columns in {pair.campaign}: {', '.join(missing)}.")
        sources = parquet.read().to_pylist()
    return cells, sources


def _structured(value):
    return json.loads(value) if isinstance(value, str) else value


_HOLD = re.compile(r"([A-Za-z0-9_.:]+) unsupported in campaign attempt ([a-f0-9]{64})")


def _link_legacy_holds(cells):
    """Before schema 12, only a linked hold establishes which sent control was rejected."""
    errors = {(c["run_id"], c["attempt_id"]): c for c in cells if c["status"] == "received_error"}
    for cell in cells:
        if cell["status"] != "unsupported" or cell["attempt_id"] or cell.get("attempt_count"):
            continue
        reason = cell.get("capability_reason") or cell.get("reason")
        match = _HOLD.fullmatch(reason) if isinstance(reason, str) else None
        if not match:
            continue
        control, attempt = match.groups()
        cell["held_control"] = control
        cell["held_by_attempt_id"] = attempt
        if error := errors.get((cell["run_id"], attempt)):
            error["rejected_control"] = control


def _read_error_fields(record):
    evidence = _structured(record.get("provider_error_evidence"))
    record["provider_error_evidence"] = evidence
    for name in ERROR_VALUES:
        # The evidence retains the original JSON type of a numeric or string code.
        record[name] = evidence[name]["value"] if evidence and name in evidence else record.get(name)


def coordinate(cell: dict) -> Coordinate:
    condition = cell["reasoning_condition"]
    arm = "default" if condition == "provider_default" else condition or "unknown"
    profile, fields, historical = None, (), None
    if cell["search_requested"]:
        requested = _structured(cell.get("search_location_requested"))
        evidence = _structured(cell.get("search_location_evidence")) or {}
        fields = tuple(sorted((requested or {}).items()))
        profile = cell.get("search_location_profile")
        if evidence.get("disposition") in ("historical_us_default", "historical_unverified"):
            historical = evidence["disposition"]
        if cell["schema_version"] < 6:
            if cell["provider"] == "openai":
                historical = ("historical_us_default" if cell.get("search_mechanism") == "web_search"
                              else "historical_unverified")
            else:
                profile = "none"
    return Coordinate(cell["query_id"], cell["language"], cell["provider"], cell["requested_model"],
                      cell["requested_route"], cell["search_requested"], arm,
                      cell["repetition_index"], cell.get("variant"), profile, fields, historical)


def _take_order(take):
    cell = take.cell
    stamp = cell["ended_at"] or cell.get("started_at") or cell["scheduled_at"]
    return (cell["status"] == "answered", stamp or datetime.min.replace(tzinfo=timezone.utc),
            cell["run_id"], cell["job_id"], cell["attempt_id"] or "", take.campaign)


@st.cache_data(show_spinner=False, max_entries=4)
def _load(fingerprint):
    study_ids = set()
    by_coordinate = defaultdict(dict)
    by_job = {}
    manual = ManualIndex()
    for pair, cell_stamp, source_stamp in fingerprint:
        cells, sources = _read_pair(pair)
        jobs = {}
        ranked = defaultdict(list)
        gui, gui_sources = [], []
        for cell in cells:
            study_ids.add(cell["study_id"])
            if cell["schema_version"] < 8:
                cell.update(dict.fromkeys(c.name for c in MANUAL_COLUMNS))
                cell.update(row_kind="api_cell", prompt_sha256=prompt_hash(cell.get("prompt")))
            elif cell["schema_version"] == 8:
                cell.update(dict.fromkeys(c.name for c in PLANNED_COLUMNS))
            if cell["schema_version"] < 10:
                cell.update(dict.fromkeys(c.name for c in PROVENANCE_COLUMNS))
            if cell["schema_version"] < 13:
                cell["search_queries"] = None
            if cell["schema_version"] < 14:
                cell["search_raw"] = None
            if cell["schema_version"] < 15:
                cell["steps"] = cell["unordered_steps"] = None
            kind = cell["row_kind"]
            if (cell["schema_version"] >= 8 and kind != "manual_coverage"
                    and cell["prompt_sha256"] != prompt_hash(cell.get("prompt"))):
                raise ExportError(f"Prompt SHA-256 differs from the exported text in {pair.campaign}.")
            if kind in {"manual_observation", "manual_coverage"}:
                if cell.get("transport_mode") != "manual" or cell["job_id"] is not None:
                    raise ExportError(f"Inconsistent manual transport in {pair.campaign}.")
                gui.append(cell)
                continue
            if kind != "api_cell" or cell.get("transport_mode") == "manual" or cell["job_id"] is None:
                raise ExportError(f"Invalid API cell in {pair.campaign}.")
            job = cell["job_id"]
            if job in jobs:
                raise ExportError(f"Duplicate job in {pair.campaign}: {job}.")
            jobs[job] = cell
            cell.setdefault("listed_route_precision", None)
            _read_error_fields(cell)
            for attempt in cell.get("attempts") or ():
                _read_error_fields(attempt)
            key = (cell["run_id"], job, cell["attempt_id"])
            # A journal export and a combined selection can contain the same receipt.
            group = by_coordinate[coordinate(cell)]
            if key not in group or cell["schema_version"] > group[key].cell["schema_version"]:
                group[key] = Take(pair.campaign, cell)
        if cells and cells[0]["schema_version"] < 12:
            _link_legacy_holds(jobs.values())
        for source in sources:
            if source.get("observation_revision_id") is not None:
                gui_sources.append(source)
                continue
            job = source["job_id"]
            cell = jobs.get(job)
            if cell is None or (source["run_id"], source["attempt_id"]) != (cell["run_id"], cell["attempt_id"]):
                raise ExportError(f"Source does not match the selected attempt in {pair.campaign}: {job}.")
            ranked[job].append(source)
        for job, cell in jobs.items():
            items = sorted(ranked[job], key=lambda source: source["rank"])
            if len(items) != (cell["source_count"] or 0):
                raise ExportError(f"Source count differs from the cell table in {pair.campaign}: {job}.")
            by_job[pair.campaign, job] = tuple(items)
        manual.add_pair(pair.campaign, gui, gui_sources, max(cell_stamp[0], source_stamp[0]))
    if len(study_ids) > 1:
        raise ExportError("The exports folder contains more than one study ID.")
    takes = {key: tuple(sorted(group.values(), key=_take_order, reverse=True))
             for key, group in by_coordinate.items()}
    return StudyData(next(iter(study_ids), None), tuple(pair.campaign for pair, _, _ in fingerprint),
                     takes, by_job, manual.finish(takes))


def load_study(study: Path) -> StudyData:
    """Load one study read-only. The first take at a coordinate is the default."""
    try:
        before = _fingerprint(discover_exports(study))
        result = _load(before)
        if _fingerprint(discover_exports(study)) != before:
            raise ExportError("Exports changed while reading. Refresh to read the new files.")
        return result
    except (AuthError, OSError, pa.ArrowException) as exc:
        raise ExportError(f"Could not read the study exports: {exc}") from exc
