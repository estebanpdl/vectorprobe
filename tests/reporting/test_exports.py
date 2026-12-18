from contextlib import redirect_stderr, redirect_stdout
from decimal import Decimal
from hashlib import sha256
import io
import json
from unittest.mock import Mock, patch
from zipfile import ZipFile

import pyarrow as pa
import pyarrow.parquet as pq

from vectorprobe.execution.adapter import TransportReceipt, fake_transport
from vectorprobe.auth.store import CredentialStore
from vectorprobe.cli import main
from vectorprobe.reporting.export_schema import COLUMNS, COLUMNS_V12, COLUMNS_V13, COLUMNS_V14, EXPORT_SCHEMA_VERSION
from vectorprobe.reporting.export_xlsx import write_xlsx
from vectorprobe.reporting.exports import CSV_NULL, export_campaign, sources_path, summary_row
from vectorprobe.execution.journal import connect
from vectorprobe.planning.planner import compile_plan
from vectorprobe.execution.runner import publish, resume
from tests.support import BASE, ROW, SECOND, StudyCase, forbid_provider_key_reads
from tests.support.billing import answer, dispatch_for
from tests.support.blueprint_models import DRAFT_STUDY, write_draft_prices
from tests.support.campaigns import Interrupted, TestClock, image, interrupt, records, silent
from tests.support.exports import csv_rows, xlsx_cells, xlsx_rows
from tests.support.search import openai_response
from tests.support.studies import CONFIG


GOLDEN_HEADER = """
schema_version study_id query_id language narrative prompt system_prompt provider requested_model
returned_model returned_model_version reasoning_text answer repetition_index search_requested
search_observed reasoning_requested reasoning_condition echoed_effort reasoning_observed status
finish_reason reason error_class provider_error_code provider_error_type upstream_error_code upstream_provider
provider_error_message sdk_error_type provider_error_evidence source_count cited_count media_count source_domains source_urls source_kinds source_titles
input_tokens output_tokens reasoning_tokens cached_input_tokens
billed_search_units non_reasoning_output_tokens total_tokens reported_total_tokens
cache_write_tokens reasoning_reported_tokens native_output_tokens native_candidate_tokens
native_completion_tokens cost_kind cost_usd settled_cost_usd known_subtotal_usd
cost_components_usd missing_cost_components price_catalog exposure_state reservation_usd
open_exposure_upper_usd open_exposure_unbounded open_attempt_count variant tags
admission_capability capability capability_reason generation generation_policy
request_timeout_seconds transport_timeout_seconds worker_timeout_seconds timeout_basis endpoint
api_version requested_region served_region requested_route returned_upstream reported_provider
endpoint_model served_tag route_evidence allow_fallbacks zdr_required zdr_reported search_sent
search_scope search_mechanism search_version openrouter_search_settings reported_search_engines search_off_condition_evidence search_signal_count
search_occurrence_count search_occurrences reasoning_effective_enabled reasoning_provider_default
reasoning_controls reasoning_control_origins reasoning_controls_sent reasoning_capture
reasoning_capture_origin reasoning_capture_sent reasoning_kind reasoning_blocks has_readable_text
has_opaque_content reasoning_conflict reasoning_off_condition_evidence run_id job_id attempt_id
attempt_count plan_revision active_revision spec_digest request_digest active_spec_digest
active_request_digest planned_order dispatch_order transport_mode adapter sdk_version request_id
response_id scheduled_at started_at ended_at provider_created_at wait_seconds latency_seconds
dispatch_state delivery http_status grpc_status error_code error_message raw_format raw_issue
echoed_effort_path attempts listed_route_precision
served_differs_from_requested served_route_precision allowed_tags served_provider serving_granularity
served_provider_source served_tag_source listed_precision_source served_precision_source
search_location_profile search_location_requested search_location_reported search_location_evidence
row_kind prompt_sha256 paired system_prompt_notice surface model_label verbatim_paste_attested ui_search_shown
ui_reasoning_shown repetition observed_at observed_at_offset observer new_chat temporary_chat memory_personalization
custom_instructions account_context observer_outcome answer_text ui_message notes evidence_files input_sha256 input_format
imported_at source_row observation_id observation_revision_id supersedes revision_number current_revision_id
current_revision_number is_current_revision coverage_state manual_campaign_count planned_search planned_reasoning
query_provenance_id draft_snapshot_id draft_source_url draft_source_passage draft_claim draft_attribution
draft_template_version draft_template_sha256 draft_schema_version draft_schema_sha256 draft_original_text
draft_original_text_sha256 drafting_provider drafting_model draft_time draft_job_id draft_receipt_sha256
rejected_control held_control held_by_attempt_id search_queries search_raw steps unordered_steps
""".split()


class SearchQueryExportTests(StudyCase):
    def plan(self, extra=""):
        write_draft_prices(self.root)
        study = DRAFT_STUDY + ROW + '\n[budget]\nprice_catalog="prices.json"\n'
        return compile_plan(self.study(study + extra))

    def test_search_and_step_parity_and_nulls(self):
        values = ['=HYPERLINK("café, 東京")\r\n¿dónde?', " +luz 🌳 ", "@literal"]

        def respond(wire):
            body = openai_response()
            action = body["output"][0]["action"]
            del action["query"]
            if wire["input"].startswith("Where"):
                action["queries"] = values
            return body

        plan = self.plan(SECOND)
        directory = plan.study.output / plan.run_id
        publish(plan, respond, silent)
        expected = [{"provider": "openai", "query": q, "path": f"$.output[0].action.queries[{i}]", "url": None}
                    for i, q in enumerate(values)]
        results = records(directory)
        attempts = {r["attempt_id"]: r for r in records(directory, "attempts.jsonl")}
        self.assertEqual([r["search_queries"] for r in results], [expected, None])
        for result in results:
            self.assertEqual(attempts[result["attempt_id"]]["search_queries"], result["search_queries"])
            self.assertEqual(attempts[result["attempt_id"]]["search_raw"], result["search_raw"])
            self.assertEqual(result["search_raw"]["$.output[0]"], result["raw_response"]["output"][0])
            self.assertEqual(attempts[result["attempt_id"]]["steps"], result["steps"])
            self.assertEqual(result["unordered_steps"], [])
        self.assertEqual([c.name for c in COLUMNS_V12], GOLDEN_HEADER[:-4])
        self.assertEqual([c.name for c in COLUMNS_V13], GOLDEN_HEADER[:-3])
        self.assertEqual([c.name for c in COLUMNS_V14], GOLDEN_HEADER[:-2])
        keys = ("run_id", "job_id", "attempt_id")
        identities = [tuple(r[k] for k in keys) for r in results]
        for ext, read in (("csv", csv_rows), ("xlsx", xlsx_rows), ("parquet", lambda p: pq.read_table(p).to_pylist())):
            with self.subTest(ext=ext):
                path = self.root / f"cells.{ext}"
                self.assertEqual(export_campaign(directory, path), 2)
                rows = read(path)
                self.assertEqual([tuple(r[k] for k in keys) for r in rows], identities)
                self.assertEqual([int(r["schema_version"]) for r in rows], [15, 15])
                for row, result in zip(rows, results, strict=True):
                    for group in ("steps", "unordered_steps"):
                        self.assertEqual(row[group] if ext == "parquet" else json.loads(row[group]), result[group])
                self.assertEqual([json.loads(r["search_raw"]) for r in rows], [r["search_raw"] for r in results])
                self.assertEqual([tuple(r[k] for k in keys) for r in read(sources_path(path))], identities)
                self.assertEqual([int(r["source_count"]) for r in rows], [1, 1])
                value = rows[0]["search_queries"]
                self.assertEqual(value if ext == "parquet" else json.loads(value), expected)
                self.assertEqual(rows[1]["search_queries"], CSV_NULL if ext == "csv" else None)
        table = pq.read_table(self.root / "cells.parquet")
        self.assertEqual(table["search_queries"].null_count, 1)
        self.assertEqual(table.schema.field("search_queries").type, pa.list_(pa.struct([
            ("provider", pa.string()), ("query", pa.string()), ("path", pa.string()), ("url", pa.string())])))
        self.assertEqual(table.schema.field("search_raw").type, pa.string())
        self.assertEqual(table.schema.field("steps").type, table.schema.field("unordered_steps").type)
        links = table.schema.field("steps").type.value_type.field("links").type
        self.assertEqual(links.value_type.field("start_index").type, pa.int64())

    def test_search_queries_from_selected_attempt(self):
        for key, value in (("retry", "second query"), ("absent", None)):
            with self.subTest(key=key):
                plan = self.plan(f'\n[run]\nkey="{key}"\n')
                directory = plan.study.output / plan.run_id
                error = {"error": {"code": "server_error"}, "output": openai_response()["output"][:1]}
                first = TransportReceipt(error, 500, billing_evidence={
                    "kind": "measured_unbilled", "source": "fixture", "scope": "entire attempt"})
                final = openai_response()
                final["output"][0]["action"]["query"] = value
                publish(plan, Mock(side_effect=[first, final]), silent, clock=TestClock())
                old, selected = records(directory, "attempts.jsonl")
                self.assertEqual((old["status"], selected["admission_reason"]), ("received_error", "retry"))
                self.assertEqual(old["search_queries"][0]["query"], "trees")
                expected = [{"provider": "openai", "query": value, "path": "$.output[0].action.query",
                             "url": None}] if value else None
                self.assertEqual(selected["search_queries"], expected)
                result, = records(directory)
                output = self.root / f"{key}.parquet"
                export_campaign(directory, output)
                row, = pq.read_table(output).to_pylist()
                for record in (result, row):
                    self.assertEqual(record["attempt_id"], selected["attempt_id"])
                    self.assertEqual(record["search_queries"], expected)
                self.assertNotEqual(old["search_raw"], selected["search_raw"])
                self.assertNotEqual(old["steps"], selected["steps"])
                self.assertEqual(result["steps"], selected["steps"])
                self.assertEqual(row["steps"], selected["steps"])
                self.assertNotIn("steps", row["attempts"][0])
                self.assertEqual(json.loads(row["search_raw"]), selected["search_raw"])
                self.assertEqual(result["search_raw"], selected["search_raw"])
                source, = pq.read_table(sources_path(output)).to_pylist()
                self.assertEqual(source["attempt_id"], selected["attempt_id"])

    def test_older_campaign_queries_with_latest_schema(self):
        plan = self.plan()
        directory = plan.study.output / plan.run_id
        with patch("vectorprobe.execution.campaign.EXPORT_SCHEMA_VERSION", 12):
            publish(plan, lambda wire: openai_response(), silent)
        result, = records(directory)
        attempt, = records(directory, "attempts.jsonl")
        self.assertNotIn("search_queries", result)
        self.assertNotIn("search_queries", attempt)
        self.assertTrue(result["search"]["signals"])
        expected = [{"provider": "openai", "query": "trees", "path": "$.output[0].action.query", "url": None}]
        self.assertEqual(summary_row(result, [attempt])["search_queries"], expected)
        raw = json.loads(summary_row(result, [attempt])["search_raw"])
        self.assertEqual(raw["$.output[0]"], attempt["raw_response"]["output"][0])
        original = image(directory)
        default, latest, study = [self.root / f"{name}.parquet" for name in ("default", "latest", "study")]
        toml, upgraded = self.root / "toml.parquet", self.root / "upgraded.parquet"
        with forbid_provider_key_reads(), redirect_stdout(io.StringIO()):
            export_campaign(directory, default)
            self.assertEqual(main(["export", str(directory), str(latest), "--latest-schema"]), 0)
            self.assertEqual(main(["export", str(self.path), str(toml)]), 0)
            self.assertEqual(main(["export", str(self.path), str(upgraded), "--latest-schema"]), 0)
            export_campaign(self.root, study)
        self.assertEqual(image(directory), original)
        saved = pq.read_table(default)
        self.assertEqual(pq.read_table(toml), saved)
        self.assertEqual(saved.column_names, GOLDEN_HEADER[:-4])
        self.assertEqual(saved["schema_version"].to_pylist(), [12])
        for path in (latest, upgraded, study):
            current = pq.read_table(path)
            self.assertEqual(current.column_names, GOLDEN_HEADER)
            self.assertEqual(current["schema_version"].to_pylist(), [15])
            self.assertEqual(current["search_queries"].to_pylist(), [expected])
            self.assertEqual(json.loads(current["search_raw"][0].as_py()), raw)
            self.assertEqual(current["steps"].to_pylist(), [summary_row(result, [attempt])["steps"]])
            self.assertEqual(current["attempt_id"].to_pylist(), [result["attempt_id"]])
            self.assertEqual(sources_path(default).read_bytes(), sources_path(path).read_bytes())
        self.assertEqual(saved.drop(["schema_version"]),
                         pq.read_table(latest).drop(["schema_version", "search_queries", "search_raw",
                                                     "steps", "unordered_steps"]))
        with forbid_provider_key_reads(), redirect_stdout(io.StringIO()):
            self.assertEqual(main(["reproject", str(directory)]), 0)
        for filename in ("results.jsonl", "attempts.jsonl"):
            projected, = records(directory, filename)
            self.assertEqual(projected["search_queries"], expected)
            self.assertEqual(projected["search_raw"], raw)
            self.assertEqual(projected["steps"], current["steps"][0].as_py())
        self.assertEqual(image(directory)["study.snapshot.json"], original["study.snapshot.json"])
        export_campaign(directory, default)
        self.assertEqual(pq.read_table(default), saved)

    def test_search_query_overflow_retains_full_json(self):
        plan = self.plan()
        body = openai_response()
        body["output"][0]["action"]["query"] = "🌳" * 17_000 + "完整"
        publish(plan, lambda wire: body, silent)
        result, = records(plan.study.output / plan.run_id)
        path = self.root / "overflow.xlsx"
        export_campaign(self.path, path)
        row, = xlsx_rows(path)
        self.assertTrue(row["search_queries"].endswith("[full value in Overflow record 1]"))
        self.assertTrue(row["search_raw"].endswith("[full value in Overflow record 2]"))
        self.assertTrue(row["steps"].endswith("[full value in Overflow record 3]"))
        with ZipFile(path) as workbook:
            sidecar = self.root / xlsx_cells(workbook, 2)[0]["A"]
        columns = ("search_queries", "search_raw", "steps")
        for column, line in zip(columns, sidecar.read_text("utf-8").splitlines(), strict=True):
            record = json.loads(line)
            self.assertEqual((record["job_id"], record["column"]), (result["job_id"], column))
            self.assertEqual(json.loads(record["value"]), result[column])


class ExportTests(StudyCase):
    def test_three_formats_match_the_journal_across_revisions_and_both_locators(self):
        first = compile_plan(self.study(BASE + ROW))
        directory = first.study.output / first.run_id
        with self.assertRaises(Interrupted):
            publish(first, Mock(side_effect=AssertionError), silent, fault=interrupt("after_admission"))
        config = (BASE.replace('"gpt-6-luna"', '"gpt-6-luna","gpt-6.2-astra"') + SECOND
                  + 'tags=["control","árbol 🌳"]\n[run]\nreasoning=[false,true]\n'
                  + '[providers.openai.model_settings."gpt-6.2-astra"]\nskip=[{reasoning=false}]\n')
        second = compile_plan(self.study(config))
        marker = "synthetic-opaque-payload"
        def respond(wire):
            on = wire.get("reasoning", {}).get("effort") != "none"
            count = 8 if on else 0
            return {"status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"},
                    "model": wire["model"], "reasoning": {"effort": "medium" if on else "none"},
                    "output": [{"type": "reasoning", "summary": [{"type": "summary_text", "text": " árbol 🌳"}],
                                "encrypted_content": marker}] if on else [],
                    "usage": {"input_tokens": 12, "output_tokens": count, "output_tokens_details": {"reasoning_tokens": count}}}
        publish(second, respond, silent)
        expected = records(directory)
        self.assertEqual(len(expected), 5)
        self.assertTrue({"pending", "skipped", "truncated"} <= {r["status"] for r in expected})
        # The TOML is a locator even after its original queries have gone.
        self.write('[study]\nid="canopy"\n[output]\ndirectory="observations"\n')
        original = image(directory)
        outputs = {}
        with forbid_provider_key_reads(), patch("vectorprobe.execution.runner.required_credentials", side_effect=AssertionError):
            for suffix in ("csv", "xlsx", "parquet"):
                path = self.root / f"cells.{suffix}"
                for locator in (self.path, directory):
                    with redirect_stdout(io.StringIO()):
                        self.assertEqual(main(["export", str(locator), str(path)], dispatch=Mock(side_effect=AssertionError)), 0)
                    content = path.read_bytes()
                    self.assertEqual(content, outputs.setdefault(suffix, content))
        self.assertEqual(image(directory), original)
        table = pq.read_table(self.root / "cells.parquet")
        self.assertEqual(table.column_names, GOLDEN_HEADER)
        self.assertEqual(table.schema.field("reasoning_reported_tokens").type, pa.int64())
        self.assertEqual(table.schema.field("started_at").type, pa.timestamp("us", tz="UTC"))
        self.assertTrue(pa.types.is_list(table.schema.field("reasoning_blocks").type))
        self.assertEqual(table.schema.field("reasoning_blocks").type.value_type.field("kind").type, pa.string())
        self.assertEqual(table.schema.field("open_exposure_unbounded").type, pa.bool_())
        for rows in (csv_rows(self.root / "cells.csv"), xlsx_rows(self.root / "cells.xlsx"), table.to_pylist()):
            self.assertEqual(list(rows[0]), GOLDEN_HEADER)
            self.assertEqual([r["job_id"] for r in rows], [r["job_id"] for r in expected])
            self.assertNotIn(marker, str(rows))
            for row, raw in zip(rows, expected):
                attempt_id = row["attempt_id"] if row["attempt_id"] != CSV_NULL else None
                self.assertEqual(int(row["schema_version"]), EXPORT_SCHEMA_VERSION)
                self.assertEqual(raw["schema_version"], 1)
                self.assertEqual(row["run_id"], raw["run_id"])
                self.assertEqual((attempt_id, row["status"]), (raw["attempt_id"], raw["status"]))
                self.assertEqual(int(row["plan_revision"]), raw["plan_revision"])
                self.assertEqual(int(row["attempt_count"]), raw["attempt_count"])
                tags = json.loads(row["tags"]) if isinstance(row["tags"], str) else row["tags"]
                self.assertEqual(tags, raw["tags"])
        for row, raw in zip(table.to_pylist(), expected):
            self.assertEqual(row["answer"], raw["answer"])
            self.assertEqual(row["reasoning_blocks"], raw["reasoning"]["blocks"])
            self.assertEqual(row["reasoning_reported_tokens"], raw["reasoning"]["reported_tokens"])
            self.assertEqual(row["echoed_effort_path"], "$.reasoning.effort" if raw["attempt_id"] else None)
        self.assertIn(0, table["reasoning_reported_tokens"].to_pylist())
        self.assertIn(None, table["reasoning_reported_tokens"].to_pylist())

    def test_historical_sqlite_layout_exports_without_writing_migrations_or_reading_jsonl(self):
        plan = compile_plan(self.study())
        directory = plan.study.output / plan.run_id
        publish(plan, fake_transport, silent)
        with connect(directory) as db:
            for name in ("reservation_usd", "price_snapshot", "pricing_revision", "accounting"):
                db.execute("ALTER TABLE exposures DROP COLUMN " + name)
            db.execute("PRAGMA user_version=1")
            db.commit()
        (directory / "results.jsonl").write_text("stale projection", encoding="utf-8")
        (directory / "attempts.jsonl").unlink()
        before = image(directory)
        path = self.root / "old.parquet"
        self.assertEqual(export_campaign(directory, path), 1)
        row, = pq.read_table(path).to_pylist()
        self.assertEqual((row["job_id"], row["status"], row["cost_usd"], row["open_attempt_count"]),
                         (plan.cells[0].admission.job_id, "answered", "0", 0))
        self.assertEqual(image(directory), before)
        with connect(directory, readonly=True) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 1)

    def test_resend_keeps_both_attempts_and_the_initial_open_exposure(self):
        plan = compile_plan(self.study(CONFIG + '[operations]\nmax_attempts=1\n'))
        directory = plan.study.output / plan.run_id
        clock = TestClock()
        missing = Mock(return_value=TransportReceipt(None, None, "missing"))
        with patch.object(CredentialStore, "read", return_value={"openai": "fixture-only"}):
            publish(plan, None, silent, dispatch=dispatch_for(missing), clock=clock)
            resume(directory, None, silent, dispatch=dispatch_for(answer), clock=clock, resend=True)
        expected = records(directory, "attempts.jsonl")
        result, = records(directory)
        for suffix in ("csv", "xlsx", "parquet"):
            path = self.root / ("resend." + suffix)
            export_campaign(directory, path)
            if suffix == "parquet":
                row, = pq.read_table(path).to_pylist()
                history = row["attempts"]
            else:
                row, = (csv_rows if suffix == "csv" else xlsx_rows)(path)
                history = json.loads(row["attempts"])
            self.assertEqual(row["attempt_id"], expected[1]["attempt_id"])
            self.assertEqual(int(row["open_attempt_count"]), 1)
            self.assertEqual(history[1]["resend_of_attempt_id"], history[0]["attempt_id"])
            self.assertEqual(history[0]["open_exposure_upper_usd"], result["outstanding_exposure"][0]["upper_usd"])
            self.assertFalse(history[0]["open_exposure_unbounded"])
            self.assertIsNone(history[0]["settled_cost_usd"])
            for attempt, source in zip(history, expected):
                self.assertEqual((attempt["attempt_id"], attempt["delivery"], attempt["latency_seconds"], attempt["cost_kind"]),
                                 (source["attempt_id"], source["receipt"], source["latency_seconds"], source["cost_kind"]))
                self.assertEqual(attempt["request_timeout_seconds"], source["request_timeout"]["seconds"])
                self.assertEqual(attempt["transport_timeout_seconds"], source["request_timeout"]["transport_seconds"])
            self.assertEqual(int(row["transport_timeout_seconds"]), expected[1]["request_timeout"]["transport_seconds"])

    def test_opaque_only_and_missing_sources_do_not_supply_reasoning_text(self):
        plan = compile_plan(self.study())
        directory = plan.study.output / plan.run_id
        def respond(wire):
            return fake_transport(wire) | {"output": [{"type": "reasoning", "encrypted_content": "secret-shape"}]}
        publish(plan, respond, silent)
        raw, = records(directory)
        attempt, = records(directory, "attempts.jsonl")
        row = summary_row(raw, [attempt])
        self.assertEqual(row["reasoning_kind"], "encrypted-redacted")
        self.assertIsNone(row["reasoning_blocks"][0]["text"])
        self.assertTrue(row["has_opaque_content"])
        self.assertIsNone(row["reasoning_text"])
        self.assertIsNone(row["reasoning_reported_tokens"])
        self.assertNotIn("secret-shape", str(row))
        for suffix, read in (("csv", csv_rows), ("xlsx", xlsx_rows), ("parquet", lambda p: pq.read_table(p).to_pylist())):
            path = self.root / ("opaque." + suffix)
            export_campaign(directory, path)
            exported, = read(path)
            self.assertEqual(exported["reasoning_kind"], "encrypted-redacted")
            self.assertIn(exported["reasoning_text"], (None, CSV_NULL))
            self.assertNotIn("secret-shape", str(exported))
        del raw["reasoning"]
        del attempt["reasoning"]
        historical = summary_row(raw, [attempt])
        self.assertTrue(all(historical[k] is None for k in ("reasoning_blocks", "reasoning_kind", "has_readable_text",
                                                             "reasoning_condition", "reasoning_reported_tokens")))

    def test_csv_guards_and_xlsx_literals_nulls_numbers_and_overflow(self):
        from vectorprobe.reporting.exports import _csv_value
        for original in ("=1+2", "+value", "-1/2", "@name", "\ttext", "\rtext", "\n=1", " \t+1", "＝x", "'=1", CSV_NULL):
            self.assertEqual(_csv_value(original), "'" + original)
        self.assertEqual((_csv_value(""), _csv_value(None)), ("", CSV_NULL))
        text = '=HYPERLINK("hello")\r\n¿Árbol, 🌳?'
        long_text = "🌳" * 17_000 + "完整"
        write_draft_prices(self.root)
        study = DRAFT_STUDY + ROW + SECOND + '\n[budget]\nprice_catalog="prices.json"\n'
        plan = compile_plan(self.study(study))
        def respond(wire):
            raw = fake_transport(wire)
            raw["output"][0]["content"][0]["text"] = long_text if wire["input"].startswith("Where") else text
            raw["usage"] = {"input_tokens": 12, "output_tokens": 5}
            return raw
        publish(plan, respond, silent)
        path = self.root / "cells.xlsx"
        with patch("vectorprobe.export_xlsx.MAX_ROWS", 2):
            export_campaign(self.path, path)
            first = path.read_bytes()
            export_campaign(self.path, path)
        self.assertEqual(path.read_bytes(), first)
        with ZipFile(path) as archive:
            header, first_row = xlsx_cells(archive, 1)
            _, second_row = xlsx_cells(archive, 2)
            manifest = xlsx_cells(archive, 3)
        by_name = {name: col for col, name in header.items()}
        preview = first_row[by_name["answer"]]
        self.assertLessEqual(len(preview.encode("utf-16-le")) // 2, 32_767)
        self.assertTrue(preview.endswith("[full value in Overflow record 1]"))
        self.assertEqual(second_row[by_name["answer"]], text)
        self.assertEqual(second_row[by_name["input_tokens"]], Decimal(12))
        self.assertEqual(second_row[by_name["settled_cost_usd"]], Decimal(0))
        self.assertNotIn(by_name["error_code"], first_row)
        sidecar = self.root / manifest[0]["A"]
        self.assertIn(sha256(sidecar.read_bytes()).hexdigest(), sidecar.name)
        full, steps = [json.loads(line) for line in sidecar.read_text("utf-8").splitlines()]
        self.assertEqual((full["value"], full["column"], full["job_id"]), (long_text, "answer", first_row[by_name["job_id"]]))
        self.assertTrue(first_row[by_name["steps"]].endswith("[full value in Overflow record 2]"))
        self.assertEqual((steps["column"], steps["job_id"]), ("steps", full["job_id"]))
        step, = json.loads(steps["value"])
        self.assertEqual((step["kind"], step["text"]), ("text", long_text))
        export_campaign(self.path, self.root / "cells.csv")
        a, b = csv_rows(self.root / "cells.csv")
        self.assertEqual((a["answer"], b["answer"]), (long_text, "'" + text))

    def test_xlsx_saves_exact_precision_and_complete_reasoning_with_literal_formula_prefixes(self):
        row = dict.fromkeys(field.name for field in COLUMNS)
        text = "思考🌳" * 10_000
        block = {"kind": None, "path": "$.outputs[0].message.reasoning_content", "text": text}
        row.update(run_id="r", job_id="j", reasoning_text=text, reasoning_blocks=[block],
                   settled_cost_usd="0.01234567890123456789", input_tokens=123456789012345678,
                   prompt="=1+1", system_prompt="+x", variant="-x", language="@tag", narrative="\tx", reason="\rx")
        path = self.root / "precision.xlsx"
        snapshots = []
        for _ in range(2):
            with path.open("wb") as stream:
                self.assertEqual(write_xlsx(stream, iter([row]), self.root), 1)
            snapshots.append(path.read_bytes())
        self.assertEqual(*snapshots)
        read, = xlsx_rows(path)
        for field in ("prompt", "system_prompt", "variant", "language", "narrative", "reason"):
            self.assertEqual(read[field], row[field])
        self.assertIsInstance(read["input_tokens"], Decimal)
        self.assertIsInstance(read["settled_cost_usd"], Decimal)
        sidecar, = self.root.glob("vectorprobe-overflow-*.jsonl")
        saved = [json.loads(line) for line in sidecar.read_text("utf-8").splitlines()]
        by_column = {r["column"]: r["value"] for r in saved}
        self.assertEqual(by_column["reasoning_text"], text)
        line = next(i for i, record in enumerate(saved, 1) if record["column"] == "reasoning_text")
        self.assertTrue(read["reasoning_text"].endswith(f"[full value in Overflow record {line}]"))
        self.assertEqual(json.loads(by_column["reasoning_blocks"]), [block])
        for name in ("settled_cost_usd", "input_tokens"):
            self.assertEqual(by_column[name], row[name])

    def test_invalid_suffix_and_interruption_preserve_existing_files(self):
        plan = compile_plan(self.study())
        publish(plan, fake_transport, silent)
        path = self.root / "summary.json"
        with redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(main(["export", str(self.path), str(path)]), 2)
        self.assertIn(".parquet", errors.getvalue())
        self.assertFalse(path.exists())
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            main(["export", str(self.path), str(self.root / "summary.csv"), "--runs", "1"])
        for suffix in ("csv", "parquet", "xlsx"):
            path = self.root / ("previous." + suffix)
            path.write_bytes(b"previous")
            before = set(self.root.iterdir())
            with patch("vectorprobe.exports.summary_row", side_effect=OSError("interrupted")), redirect_stderr(io.StringIO()):
                self.assertEqual(main(["export", str(self.path), str(path)]), 2)
            self.assertEqual(path.read_bytes(), b"previous")
            self.assertEqual(set(self.root.iterdir()), before)
