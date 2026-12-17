from contextlib import redirect_stdout
from hashlib import sha256
from importlib.util import find_spec
from io import StringIO
import json
from unittest import skipUnless
from unittest.mock import patch

import pyarrow as pa
import pyarrow.parquet as pq

from tests.support import BASE, ROW, SECOND, forbid_provider_key_reads
from tests.support.campaigns import silent
from tests.support.exports import csv_rows, xlsx_rows
from vectorprobe.cli import main
from vectorprobe.configuration.schema import StudyError
from vectorprobe.execution.adapter import fake_transport
from vectorprobe.execution.runner import publish
from vectorprobe.manual.publication import import_observations
from vectorprobe.manual.records import NOTICE
from vectorprobe.planning.planner import compile_plan
from vectorprobe.reporting.export_schema import COLUMNS_V7, COLUMNS_V8, EXPORT_SCHEMA_VERSION, MANUAL_COLUMNS, SOURCE_COLUMNS_V7
from vectorprobe.reporting.exports import CSV_NULL, export_campaign, sources_path
from .support import ManualCase


def parquet_rows(path):
    return pq.read_table(path).to_pylist()


def structured(value):
    return json.loads(value) if isinstance(value, str) else value


def read_rows(read, path):
    result = read(path)
    if read is csv_rows:
        for row in result:
            for name, value in row.items():
                if value == CSV_NULL:
                    row[name] = None
                elif value.startswith("'"):
                    row[name] = value[1:]
    return result


class ManualExportTests(ManualCase):
    def submit(self, *rows):
        return import_observations(self.path, self.save(rows))

    def api(self, key, queries, *, system=None, version=8):
        config = BASE if system is None else BASE.replace("[output]", f"system_prompt={json.dumps(system)}\n[output]")
        plan = compile_plan(self.study(config + queries + f'\n[run]\nkey="{key}"\n'))
        with patch("vectorprobe.execution.campaign.EXPORT_SCHEMA_VERSION", version):
            publish(plan, fake_transport, silent)
        return plan.study.output / plan.run_id

    def test_combined_cli_in_three_formats_keeps_exact_pairs_fields_history_and_coverage(self):
        folder = self.root / "ev"
        folder.mkdir()
        (folder / "screen").write_bytes(b"synthetic image")
        record = dict(self.row, evidence_files='["ev/screen"]', model_label="Model as shown",
                      planned_search="off", planned_reasoning="on")
        refusal = dict(self.row, repetition="2", observer_outcome="refusal", answer_text="", ui_message=" Declined. ")
        other = dict(self.row, **self.rows[1], surface="second-web", observer_outcome="no_answer", answer_text="")
        original = self.submit(record, refusal, other)
        old_id = original.revisions[0].revision_id
        notice = "=GUI notice\r\n  second line 雪  "
        corrected = self.submit(dict(record, supersedes=old_id, ui_message=notice))
        new_id = corrected.revisions[0].revision_id
        ref, = original.revisions[0].record["evidence_files"]
        (original.directory / ref["stored_path"]).unlink()
        with_system = self.api("system", ROW + SECOND, system="Saved instructions")
        no_system = self.api("plain", ROW)
        different = self.api("changed", ROW.replace('emerge?"', 'emerge? "'), system="Saved instructions")
        self.write(BASE + ROW + SECOND)
        common = {"schema_version", "study_id", "query_id", "language", "prompt", "narrative", "variant",
                  "tags", "run_id", "transport_mode", "source_count"}
        api_only = {c.name for c in COLUMNS_V7} - common
        expected_coverage = {("example-web", "q1", "en"): "observed", ("example-web", "q2", "es"): "not observed",
                             ("second-web", "q1", "en"): "not observed", ("second-web", "q2", "es"): "observed"}
        for extension, read in (("csv", csv_rows), ("xlsx", xlsx_rows), ("parquet", parquet_rows)):
            with self.subTest(extension=extension), forbid_provider_key_reads(), redirect_stdout(StringIO()):
                output = self.root / ("combined." + extension)
                self.assertEqual(main(["export", str(self.root), str(output)]), 0)
                rows = read_rows(read, output)
                sources = read_rows(read, sources_path(output))
                self.assertEqual({int(row["schema_version"]) for row in rows}, {EXPORT_SCHEMA_VERSION})
                api = [r for r in rows if r["row_kind"] == "api_cell"]
                gui = {r["observation_revision_id"]: r for r in rows if r["row_kind"] == "manual_observation"}
                coverage = [r for r in rows if r["row_kind"] == "manual_coverage"]
                self.assertEqual((len(api), len(gui), len(coverage)), (4, 4, 4))
                self.assertTrue(all(r["search_queries"] is None for r in [*gui.values(), *coverage]))
                self.assertEqual({(r["surface"], r["query_id"], r["language"]): r["coverage_state"]
                                  for r in coverage}, expected_coverage)
                self.assertTrue(all(r["scheduled_at"] is None and r["observation_id"] is None for r in coverage))
                self.assertTrue(all(r["planned_search"] is None and r["planned_reasoning"] is None for r in coverage))
                for row in gui.values():
                    self.assertEqual({k for k in api_only if row[k] is not None}, set())
                    self.assertEqual(row["transport_mode"], "manual")
                    self.assertEqual(row["system_prompt_notice"], NOTICE)
                for row in api:
                    self.assertTrue(all(row[field.name] is None for field in MANUAL_COLUMNS))
                    self.assertEqual(row["prompt_sha256"], sha256(row["prompt"].encode()).hexdigest())
                    self.assertEqual(str(row["paired"]).lower(), str(row["run_id"] != different.name).lower())
                    self.assertEqual(row["system_prompt_notice"], NOTICE if row["run_id"] == with_system.name else None)
                    self.assertIsNotNone(row["scheduled_at"])
                self.assertIn(no_system.name, {row["run_id"] for row in api})
                old, new = gui[old_id], gui[new_id]
                self.assertEqual(old["current_revision_id"], new_id)
                self.assertEqual(str(old["is_current_revision"]).lower(), "false")
                self.assertEqual(str(new["is_current_revision"]).lower(), "true")
                self.assertEqual(new["supersedes"], old_id)
                self.assertEqual(int(new["revision_number"]), 2)
                self.assertEqual(new["observation_id"], old["observation_id"])
                self.assertEqual(new["ui_message"], notice)
                self.assertEqual(new["answer_text"], record["answer_text"])
                self.assertEqual(new["model_label"], "Model as shown")
                self.assertEqual(new["observed_at_offset"], "-05:00")
                self.assertEqual(new["ui_search_shown"], "on")
                for revision in (old, new):
                    self.assertEqual((revision["planned_search"], revision["planned_reasoning"]), ("off", "on"))
                    self.assertEqual(revision["ui_reasoning_shown"], "unknown")
                self.assertEqual(new["observer_outcome"], "answer")
                self.assertEqual(structured(new["account_context"])["signed_in"], "unknown")
                self.assertEqual(structured(old["evidence_files"])[0]["availability"], "unavailable")
                attachment, = structured(new["evidence_files"])
                self.assertEqual((self.study_config.output / attachment["stored_path"]).read_bytes(), b"synthetic image")
                self.assertEqual((attachment["availability"], attachment["path"], attachment["sha256"]),
                                 ("available", "ev/screen", ref["sha256"]))
                joined = [s for s in sources if s["observation_revision_id"] == new_id]
                self.assertEqual([(int(s["rank"]), s["kind"], s["label"], s["url"]) for s in joined],
                                 [(1, "citation", " As shown ", "https://example.test/a"), (2, None, "Another label", None)])
                self.assertTrue(all(s["run_id"] == corrected.directory.name and s["job_id"] is None for s in joined))

    def test_study_coverage_requires_the_current_declared_prompt(self):
        original = self.submit(self.row, dict(self.row, **self.rows[1]))
        self.write(BASE + ROW.replace('emerge?"', 'emerge? "') + SECOND)
        output = self.root / "coverage.csv"
        for locator, first_state in ((self.root, "not observed"), (self.study_config.output, "observed"),
                                     (original.directory, "observed")):
            with self.subTest(locator=locator):
                export_campaign(locator, output)
                states = {(row["surface"], row["query_id"], row["language"]): row["coverage_state"]
                          for row in csv_rows(output) if row["row_kind"] == "manual_coverage"}
                self.assertEqual(states, {("example-web", "q1", "en"): first_state,
                                          ("example-web", "q2", "es"): "observed"})

    @skipUnless(find_spec("streamlit"), "requires the app extra")
    def test_reader_accepts_schema_eight_without_inventing_gui_instructions(self):
        from vectorprobe.app.data import ExportError, load_study

        revision, = self.submit(self.row).revisions
        folder = self.root / "exports"
        folder.mkdir()
        path = folder / "manual.parquet"
        export_campaign(self.root, path)
        cells = pq.read_table(path).select([column.name for column in COLUMNS_V8])
        pq.write_table(cells, path)
        with self.assertRaisesRegex(ExportError, f"Missing schema {EXPORT_SCHEMA_VERSION} cell columns"):
            load_study(self.root)
        version = cells.schema.get_field_index("schema_version")
        cells = cells.set_column(version, cells.schema.field(version), pa.array([8] * len(cells), type=pa.int64()))
        pq.write_table(cells, path)
        row = load_study(self.root).manual.current[revision.observation_id].cell
        self.assertEqual((row["planned_search"], row["planned_reasoning"]), (None, None))
        self.assertEqual((row["ui_search_shown"], row["ui_reasoning_shown"]), ("on", "unknown"))

    def test_study_export_includes_unvisited_planned_surfaces(self):
        self.write(BASE + ROW + SECOND + '\n[gui]\nsurfaces=["example-web","unused"]\nrepetitions=2\n')
        output = self.root / "coverage.parquet"
        self.assertEqual(export_campaign(self.root, output), 4)
        rows = parquet_rows(output)
        self.assertEqual({(r["surface"], r["query_id"]) for r in rows},
                         {(s, q) for s in ("example-web", "unused") for q in ("q1", "q2")})
        self.assertTrue(all((r["row_kind"], r["coverage_state"], r["manual_campaign_count"])
                            == ("manual_coverage", "not observed", 0) for r in rows))
        published = self.submit(self.row, dict(self.row, surface="unplanned"))
        self.assertEqual(export_campaign(self.root, output), 8)
        coverage = [r for r in parquet_rows(output) if r["row_kind"] == "manual_coverage"]
        self.assertEqual({(r["surface"], r["query_id"]) for r in coverage if r["coverage_state"] == "observed"},
                         {("example-web", "q1"), ("unplanned", "q1")})
        self.assertTrue(all(r["manual_campaign_count"] == 1 for r in coverage))
        export_campaign(published.directory, output)
        self.assertNotIn("unused", {r["surface"] for r in parquet_rows(output)})

    def test_namespace_discovery_and_evidence_failure_preserve_published_pair(self):
        ev = self.root / "ev"
        ev.mkdir()
        (ev / "item").write_bytes(b"original")
        original = self.submit(dict(self.row, evidence_files='["ev/item"]'))
        namespace = original.directory.parent
        for name in (".manual-intake-sample", "incomplete", "a" * 63):
            path = namespace / name
            path.mkdir()
            (path / "journal.sqlite").write_bytes(b"incomplete")
        (namespace / ("f" * 64)).touch()
        output = self.root / "selected.parquet"
        for locator in (original.directory, self.study_config.output, self.root):
            self.assertEqual(export_campaign(locator, output), 3)
        snapshot = output.read_bytes(), sources_path(output).read_bytes()
        journal = original.directory / "journal.sqlite"
        image = journal.read_bytes(), journal.stat().st_mtime_ns
        ref, = original.revisions[0].record["evidence_files"]
        (original.directory / ref["stored_path"]).write_bytes(b"changed")
        with self.assertRaisesRegex(StudyError, "retained evidence SHA-256 mismatch"):
            export_campaign(original.directory, output)
        self.assertEqual(snapshot, (output.read_bytes(), sources_path(output).read_bytes()))
        self.assertEqual(image, (journal.read_bytes(), journal.stat().st_mtime_ns))
        with self.assertRaisesRegex(StudyError, "published manual campaign"):
            export_campaign(namespace / ".manual-intake-sample", output)

    def test_study_directory_is_scoped_and_raw_output_requires_one_study(self):
        own = self.api("one", ROW)
        self.submit(self.row)
        plan = compile_plan(self.study(BASE.replace("canopy", "another") + ROW))
        publish(plan, fake_transport, silent)
        self.submit(self.row)
        self.write(BASE + ROW + SECOND)
        output = self.root / "result.csv"
        export_campaign(self.root, output)
        rows = csv_rows(output)
        self.assertEqual({r["study_id"] for r in rows}, {"canopy"})
        self.assertEqual([r["run_id"] for r in rows if r["row_kind"] == "api_cell"], [own.name])
        with self.assertRaisesRegex(StudyError, "Multiple study IDs"):
            export_campaign(self.study_config.output, output)

    @skipUnless(find_spec("streamlit"), "requires the app extra")
    def test_reader_merges_earlier_exports_with_a_correction_and_saved_api_requests(self):
        from vectorprobe.app.data import load_study

        exports = self.root / "exports"
        exports.mkdir()
        first = self.submit(self.row)
        original = first.revisions[0]
        export_campaign(first.directory, exports / "original.parquet")
        before = load_study(self.root)
        self.assertFalse(before.takes)
        self.assertEqual(before.manual.current[original.observation_id].cell["observation_revision_id"],
                         original.revision_id)
        self.assertEqual(before.manual.coverage["example-web", "q2", "es"], "not observed")
        moved = dict(self.row, **self.rows[1], surface="second-web", ui_reasoning_shown="off",
                     observer_outcome="refusal", answer_text="", ui_message="  Refused.  ",
                     supersedes=original.revision_id)
        corrected = self.submit(moved, dict(self.row, repetition="2", ui_search_shown="off"))
        revision = corrected.revisions[0]
        portable = self.root / "archived" / "exports"
        portable.mkdir(parents=True)
        export_campaign(first.directory, portable / "first.parquet")
        archived = load_study(portable.parent)
        self.assertFalse(archived.manual.current)
        self.assertEqual(archived.manual.history[original.observation_id][0].cell["current_revision_id"],
                         revision.revision_id)
        export_campaign(corrected.directory, corrected.directory / "observations.parquet")
        # Even paired filenames in these folders are outside the published namespace.
        for bad in (corrected.directory.parent / ".manual-intake-dead", corrected.directory.parent / "partial",
                    corrected.directory / "evidence", exports / "manual" / "not-a-digest" / ("f" * 64)):
            bad.mkdir(parents=True, exist_ok=True)
            (bad / "bad.parquet").write_bytes(b"partial")
            (bad / "bad.sources.parquet").write_bytes(b"partial")
        legacy = self.api("legacy", ROW + SECOND, system="Configured", version=7)
        api_path = exports / "old-api.parquet"
        export_campaign(legacy, api_path)
        self.assertEqual(pq.read_schema(api_path).names, [c.name for c in COLUMNS_V7])
        self.assertEqual(pq.read_schema(sources_path(api_path)).names, [c.name for c in SOURCE_COLUMNS_V7])
        plain = self.api("plain", SECOND)
        export_campaign(plain, exports / "plain.parquet")
        wrong = self.api("mismatch", SECOND.replace("brotan?", "brotan? "), system="Configured")
        export_campaign(wrong, exports / "mismatch.parquet")
        changed_id = self.api("other-id", SECOND.replace('id = "q2"', 'id = "another"'), system="Configured")
        export_campaign(changed_id, exports / "other-id.parquet")
        changed_lang = self.api("language", SECOND.replace('"es"', '"en"'), system="Configured")
        export_campaign(changed_lang, exports / "language.parquet")

        def check(data):
            current = data.manual.current[original.observation_id].cell
            self.assertEqual(current["observation_revision_id"], revision.revision_id)
            self.assertEqual(current["transport_mode"], "manual")
            self.assertEqual(current["ui_message"], "  Refused.  ")
            self.assertEqual(current["system_prompt_notice"], NOTICE)
            self.assertEqual(current["observed_at"].isoformat(), "2025-04-05T15:20:30+00:00")
            self.assertEqual(current["account_context"]["plan"], "unknown")
            self.assertEqual(len(data.manual.observations()), 2)
            history = [t.cell for t in data.manual.history[original.observation_id]]
            self.assertEqual([r["is_current_revision"] for r in history], [True, False])
            self.assertEqual([r["current_revision_id"] for r in history], [revision.revision_id] * 2)
            self.assertEqual(len(data.manual.observations(include_history=True)), 3)
            self.assertEqual(data.manual.observations(surface="second-web", ui_search_shown="on",
                                                     ui_reasoning_shown="off")[0].cell, current)
            self.assertEqual([s["label"] for s in data.manual.sources[revision.revision_id]],
                             [" As shown ", "Another label"])
            self.assertEqual(data.manual.coverage, {("example-web", "q1", "en"): "observed",
                                                    ("example-web", "q2", "es"): "not observed",
                                                    ("second-web", "q1", "en"): "not observed",
                                                    ("second-web", "q2", "es"): "observed"})
            api = [t.cell for group in data.takes.values() for t in group]
            self.assertEqual(len(api), 6)
            for row in api:
                self.assertEqual(row["paired"], row["run_id"] in {legacy.name, plain.name})
                self.assertEqual(row["system_prompt_notice"], NOTICE if row["run_id"] == legacy.name else None)
                self.assertTrue(all(row[col.name] is None for col in MANUAL_COLUMNS))

        self.write(BASE + ROW + SECOND)
        check(load_study(self.root))
        export_campaign(self.root, exports / "combined.parquet")
        check(load_study(self.root))

    @skipUnless(find_spec("streamlit"), "requires the app extra")
    def test_reader_rejects_gui_sources_with_wrong_revision_rank_or_run(self):
        from vectorprobe.app.data import ExportError, load_study

        first = self.submit(self.row)
        output = first.directory / "batch.parquet"
        export_campaign(first.directory, output)
        companion = sources_path(output)
        source_table = pq.read_table(companion)
        for field, value in (("run_id", "wrong"), ("observation_revision_id", "x" * 64), ("rank", 2)):
            with self.subTest(field=field):
                rows = source_table.to_pylist()
                rows[0][field] = value
                pq.write_table(pa.Table.from_pylist(rows, schema=source_table.schema), companion)
                with self.assertRaisesRegex(ExportError, "Source"):
                    load_study(self.root)

    def test_manual_xlsx_overflow_points_to_the_exact_revision(self):
        value = "🌱" * 20000
        first = self.submit(dict(self.row, answer_text=value))
        output = self.root / "wide.xlsx"
        export_campaign(first.directory, output)
        sidecar, = self.root.glob("vectorprobe-overflow-*.jsonl")
        saved, = [json.loads(line) for line in sidecar.read_text("utf-8").splitlines()]
        self.assertEqual((saved["column"], saved["value"], saved["observation_revision_id"]),
                         ("answer_text", value, first.revisions[0].revision_id))
