"""Project manual journal history and compare only byte-identical study prompts."""

from hashlib import sha256

from ..manual.evidence import evidence_availability
from ..manual.publication import History
from ..manual.records import NOTICE
from .export_schema import COLUMNS, EXPORT_SCHEMA_VERSION, MANUAL_COLUMNS, PROVENANCE_COLUMNS, SOURCE_COLUMNS, project_fields


def prompt_hash(prompt):
    return sha256(prompt.encode("utf-8")).hexdigest() if isinstance(prompt, str) else None


def prompt_key(row):
    return row["study_id"], row["query_id"], row["language"], row["prompt_sha256"]


class PromptPairs:
    def __init__(self):
        self.manual = set()
        self.api = {}

    def add_api(self, row):
        key = prompt_key(row)
        if key[-1] is not None:
            self.api[key] = self.api.get(key, False) or row.get("system_prompt") is not None

    def annotate(self, row):
        key = prompt_key(row)
        if row["row_kind"] == "manual_observation":
            paired = key in self.api
            system = self.api.get(key)
        else:
            paired = key in self.manual
            system = row.get("system_prompt") is not None
        row["paired"] = paired
        row["system_prompt_notice"] = NOTICE if paired and system else None


class ManualProjection:
    def __init__(self, selection):
        self.campaigns = selection.manual
        self.history = History(self.campaigns)
        self.pairs = PromptPairs()
        self.selected = [c for c in self.campaigns
                         if selection.selected_manual in (None, c.manifest["run_id"])]
        self.declared = set()
        self.surfaces = set(selection.planned_surfaces)
        self.observed = set()
        for campaign in self.campaigns:
            for query in campaign.manifest["study_snapshot"]["queries"]:
                self.declared.add((query["query_id"], query["language"]))
            for revision in campaign.revisions:
                row = revision.record
                self.surfaces.add(row["surface"])
                if revision.revision_id not in self.history.current:
                    continue
                coordinate = row["query_id"], row["language"]
                if selection.declared_prompts is None or selection.declared_prompts.get(coordinate) == row["prompt_sha256"]:
                    self.observed.add((row["surface"], *coordinate))
        for campaign in self.selected:
            for revision in campaign.revisions:
                r = revision.record
                self.pairs.manual.add((campaign.manifest["study_id"], r["query_id"], r["language"], r["prompt_sha256"]))

    def observations(self):
        for campaign in self.selected:
            manifest = campaign.manifest
            queries = {q["query_id"]: q for q in manifest["study_snapshot"]["queries"]}
            for revision in campaign.revisions:
                record = revision.record
                query = queries[record["query_id"]]
                row = dict.fromkeys(field.name for field in COLUMNS)
                row.update(project_fields(record, MANUAL_COLUMNS + PROVENANCE_COLUMNS))
                row.update(self.history.audit_fields(revision))
                row.update(schema_version=EXPORT_SCHEMA_VERSION, row_kind="manual_observation", transport_mode="manual",
                           study_id=manifest["study_id"], run_id=manifest["run_id"], source_row=revision.source_row,
                           query_id=record["query_id"], language=record["language"], prompt=record["prompt_text"],
                           prompt_sha256=record["prompt_sha256"], narrative=query["narrative"], variant=query["variant"],
                           tags=query["tags"], source_count=len(record["sources"]))
                row.update((key, manifest[key]) for key in ("input_sha256", "input_format", "imported_at"))
                # Retained paths are relative to the configured output directory.
                location = campaign.directory.relative_to(campaign.directory.parents[2])
                row["evidence_files"] = [ref | {"stored_path": (location / ref["stored_path"]).as_posix(),
                                                "availability": evidence_availability(campaign.directory, ref)}
                                         for ref in record["evidence_files"]]
                self.pairs.annotate(row)
                keys = {k: row[k] for k in ("study_id", "run_id", "query_id", "language", "observation_revision_id")}
                sources = [project_fields(keys | source | {"rank": rank}, SOURCE_COLUMNS)
                           for rank, source in enumerate(record["sources"], 1)]
                yield row, sources

    def coverage(self, study_id, declared):
        for surface in sorted(self.surfaces):
            for query, language in sorted(declared):
                row = dict.fromkeys(field.name for field in COLUMNS)
                row.update(schema_version=EXPORT_SCHEMA_VERSION, study_id=study_id, transport_mode="manual",
                           row_kind="manual_coverage", surface=surface, query_id=query, language=language,
                           coverage_state="observed" if (surface, query, language) in self.observed else "not observed",
                           manual_campaign_count=len(self.campaigns))
                yield row, ()
