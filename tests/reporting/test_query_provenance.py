import csv
from dataclasses import replace
from hashlib import sha256
from importlib.util import find_spec
import json
from unittest import TestCase, skipUnless
from unittest.mock import patch

import pyarrow as pa
import pyarrow.parquet as pq

from tests.manual.support import ManualCase
from tests.support import ROW, StudyCase
from tests.support.blueprint_models import DRAFT_MODEL, DRAFT_STUDY
from tests.support.campaigns import Interrupted, interrupt, records, silent
from tests.support.exports import csv_rows, xlsx_rows
from vectorprobe.blueprint.draft_review import COLUMNS as REVIEW_COLUMNS, candidate_records
from vectorprobe.configuration.schema import StudyError
from vectorprobe.execution.adapter import fake_transport
from vectorprobe.execution.campaign import preview, verify_cell
from vectorprobe.execution.runner import publish, resume
from vectorprobe.manual.publication import import_observations
from vectorprobe.manual.records import starter
from vectorprobe.model_metadata.identity import drafting_model_matches
from vectorprobe.planning.planner import compile_plan, digest
from vectorprobe.reporting.export_schema import COLUMNS_BY_VERSION, PROVENANCE_COLUMNS
from vectorprobe.reporting.exports import CSV_NULL, export_campaign, sources_path


FILE = '\n[[queries.files]]\nid="review"\npath="review.csv"\n'
EDITED = "¿Qué anotó el jardín?"
TIME = "2025-04-03T14:12:11.123456+00:00"


def reviewed_pair(root, *, when=TIME):
    # Build the review handoff from a synthetic candidate and receipt, with no drafting job.
    source = dict(occurrence_id="1" * 64, snapshot_id="2" * 64, template_sha256="3" * 64,
                  schema_sha256="4" * 64, schema_version=1, template_version="1.0.0",
                  claim="Three blossoms opened.", attribution="Garden log", source_passage="Three opened today.")
    candidate = dict(text="What opened today?", language="es", variant="neutral", provenance=source)
    receipt = dict(provider="openai", model=DRAFT_MODEL, draft_time=when, attempt_id="5" * 64,
                   receipt_sha256="6" * 64, response_sha256="7" * 64, draft_job="8" * 64)
    original, key, fact = next(candidate_records({"source_text_sha256": "9" * 64}, "https://garden.test/log",
                                                  receipt, [candidate]))
    manifest = dict(version=1, draft_job=receipt["draft_job"], provenance={key: fact})
    path = root / "review.csv"
    path.with_suffix(".manifest.json").write_text(json.dumps(manifest | {
        "manifest_sha256": digest("draft-manifest", manifest)}), encoding="utf-8")
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, REVIEW_COLUMNS)
        writer.writeheader()
        writer.writerow(original | {"text": EDITED})
    return original["id"], key, fact


class IdentityTests(TestCase):
    def test_requested_and_received_identifiers_are_independent_and_literal(self):
        fact = dict(provider="mistral", model="example-01")
        cases = (
            ("mistral", "EXAMPLE-01", None, None, (True, None)),
            ("mistral", "example", "example-01", None, (False, True)),
            ("mistral", "example-01", "example-01-latest", None, (True, False)),
            ("openrouter", "mistralai/example-01", "example-01", None, (True, None)),
            ("openrouter", "mistralai/example-01", "other/example-01", None, (True, False)),
            ("openrouter", "other/example-01", "MistralAI/example-01", None, (False, True)),
            ("mistral", "example-01", None, "build-012", (True, None)),
            ("mistral", "example-01", None, "example-01", (True, True)),
            ("mistral", "", "unknown", None, (None, None)),
            (None, "example-01", "example-01", None, (None, None)),
        )
        for provider, requested, returned, version, expected in cases:
            with self.subTest(provider=provider, requested=requested, returned=returned, version=version):
                self.assertEqual(drafting_model_matches(fact, provider, requested, returned, version), expected)
        self.assertEqual(drafting_model_matches({}, "mistral", "example-01", "example-01", None), (None, None))


class QueryJournalTests(StudyCase):
    def test_pending_and_received_rows_retain_source_after_inputs_are_gone(self):
        query_id, key, fact = reviewed_pair(self.root)
        config = DRAFT_STUDY + ROW + FILE
        plan = compile_plan(self.study(config))
        directory = plan.study.output / plan.run_id
        with self.assertRaises(Interrupted):
            publish(plan, fake_transport, silent, fault=interrupt("after_admission"))
        pending = self.root / "pending.csv"
        export_campaign(directory, pending)
        waiting = next(r for r in csv_rows(pending) if r["query_id"] == query_id)
        self.assertEqual((waiting["drafting_model_matches_requested"], waiting["drafting_model_matches_returned"]),
                         ("true", CSV_NULL))

        def respond(wire):
            self.assertNotIn(fact["source_passage"], json.dumps(wire))
            self.assertNotIn(key, json.dumps(wire))
            return fake_transport(wire) | {"model": "different-returned-id"}

        self.assertEqual(preview(compile_plan(self.study(config))).comparison.matched, 2)
        (self.root / "review.manifest.json").unlink()
        (self.root / "review.csv").unlink()
        _, counts = resume(directory, respond, silent)
        self.assertEqual(counts, {"answered": 2})
        raw = next(r for r in records(directory) if r["query_id"] == query_id)
        self.assertEqual((raw["effective_request"]["prompt"], raw["provenance_id"], raw["provenance"]),
                         (EDITED, key, fact))
        self.assertNotIn("provenance", raw["effective_request"])
        for suffix, read in (("csv", csv_rows), ("xlsx", xlsx_rows), ("parquet", lambda p: pq.read_table(p).to_pylist())):
            with self.subTest(suffix=suffix):
                path = self.root / ("cells." + suffix)
                export_campaign(directory, path)
                plain, sourced = read(path)
                empty = CSV_NULL if suffix == "csv" else None
                self.assertTrue(all(plain[c.name] == empty for c in PROVENANCE_COLUMNS))
                self.assertEqual((sourced["prompt"], sourced["draft_original_text"]), (EDITED, fact["original_text"]))
                self.assertEqual(sourced["prompt_sha256"], sha256(EDITED.encode()).hexdigest())
                self.assertEqual(sourced["query_provenance_id"], key)
                self.assertEqual(sourced["draft_snapshot_id"], fact["snapshot_id"])
                self.assertEqual(sourced["draft_source_passage"], fact["source_passage"])
                self.assertEqual(sourced["draft_time"].isoformat() if suffix == "parquet" else sourced["draft_time"], TIME)
                expected = ("true", "false") if suffix == "csv" else (True, False)
                self.assertEqual((sourced["drafting_model_matches_requested"], sourced["drafting_model_matches_returned"]), expected)
                self.assertEqual(read(sources_path(path)), [])
        schema = pq.read_schema(self.root / "cells.parquet")
        self.assertEqual(schema.field("draft_time").type, pa.timestamp("us", tz="UTC"))
        self.assertEqual(schema.field("drafting_model_matches_returned").type, pa.bool_())

    def test_overlap_cannot_gain_or_lose_provenance_and_disjoint_growth_upgrades(self):
        query_id, key, _ = reviewed_pair(self.root)
        plain = f'\n[[queries.inline]]\nid="{query_id}"\nlanguage="es"\nvariant="neutral"\ntext="{EDITED}"\n'
        for initial, changed, run_key in ((plain, FILE, "attach"), (FILE, plain, "detach")):
            config = DRAFT_STUDY + f'\n[run]\nkey="{run_key}"\n'
            publish(compile_plan(self.study(config + initial)), fake_transport, silent)
            with self.assertRaisesRegex(StudyError, "changed overlapping cell"):
                preview(compile_plan(self.study(config + changed)))
        with patch("vectorprobe.execution.campaign.EXPORT_SCHEMA_VERSION", 9):
            plan = compile_plan(self.study(DRAFT_STUDY + ROW))
            publish(plan, fake_transport, silent)
        directory = plan.study.output / plan.run_id
        historical, = records(directory)
        publish(compile_plan(self.study(DRAFT_STUDY + ROW + FILE)), fake_transport, silent)
        path = self.root / "expanded.csv"
        export_campaign(directory, path)
        old, new = csv_rows(path)
        self.assertEqual((old["schema_version"], old["job_id"], old["query_provenance_id"]),
                         ("10", historical["job_id"], CSV_NULL))
        self.assertEqual((new["schema_version"], new["query_provenance_id"]), ("10", key))

    def test_review_requires_a_utc_draft_time(self):
        for malformed in ("not a date", "2025-04-03T11:00:00"):
            reviewed_pair(self.root, when=malformed)
            with self.subTest(malformed=malformed), self.assertRaises(StudyError):
                self.study(DRAFT_STUDY + FILE)

    def test_journal_refuses_substituted_source_evidence_for_an_admitted_query(self):
        reviewed_pair(self.root)
        cell, = compile_plan(self.study(DRAFT_STUDY + FILE)).cells
        altered = cell.admission.provenance | {"claim": "Different claim"}
        with self.assertRaisesRegex(StudyError, "Saved query provenance mismatch"):
            verify_cell(replace(cell, admission=replace(cell.admission, provenance=altered)), active=False)

    @skipUnless(find_spec("streamlit"), "requires the app extra")
    def test_reader_and_latest_export_leave_historical_schemas_unknown(self):
        from vectorprobe.app.data import load_study

        exports = self.root / "exports"
        exports.mkdir()
        for version in range(4, 10):
            plan = compile_plan(self.study(DRAFT_STUDY + ROW + f'\n[run]\nkey="v{version}"\n'))
            with patch("vectorprobe.execution.campaign.EXPORT_SCHEMA_VERSION", version):
                publish(plan, fake_transport, silent)
            directory = plan.study.output / plan.run_id
            path = exports / f"v{version}.parquet"
            export_campaign(directory, path)
            self.assertEqual(pq.read_schema(path).names, [c.name for c in COLUMNS_BY_VERSION[version]])
            current = self.root / "latest.csv"
            export_campaign(directory, current, latest_schema=True)
            row, = csv_rows(current)
            self.assertTrue(all(row[c.name] == CSV_NULL for c in PROVENANCE_COLUMNS))
        cells = [t.cell for group in load_study(self.root).takes.values() for t in group]
        self.assertEqual({c["schema_version"] for c in cells}, set(range(4, 10)))
        self.assertTrue(all(c[field.name] is None for c in cells for field in PROVENANCE_COLUMNS))


class ManualQueryTests(ManualCase):
    @skipUnless(find_spec("streamlit"), "requires the app extra")
    def test_manual_import_freezes_the_source_and_reader_keeps_screen_model_unknown(self):
        from vectorprobe.app.data import load_study

        _, key, fact = reviewed_pair(self.root)
        study = self.study(DRAFT_STUDY + FILE)
        sheet = self.save([self.row | starter(study.queries[0]) | {"model_label": fact["model"]}])
        imported = import_observations(self.path, sheet)
        self.assertTrue(import_observations(self.path, sheet).replay)
        revision, = imported.revisions
        self.assertEqual((revision.record["provenance"], revision.record["prompt_text"]), (fact, EDITED))
        (self.root / "review.manifest.json").unlink()
        (self.root / "review.csv").unlink()
        folder = self.root / "exports"
        folder.mkdir()
        path = folder / "manual.parquet"
        export_campaign(imported.directory, path)
        row = load_study(self.root).manual.current[revision.observation_id].cell
        self.assertEqual((row["query_provenance_id"], row["draft_source_url"]), (key, fact["named_url"]))
        self.assertEqual((row["model_label"], row["drafting_model_matches_requested"], row["drafting_model_matches_returned"]),
                         (fact["model"], None, None))
        coverage, = [r for r in pq.read_table(path).to_pylist() if r["row_kind"] == "manual_coverage"]
        self.assertTrue(all(coverage[c.name] is None for c in PROVENANCE_COLUMNS))
