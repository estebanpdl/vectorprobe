from contextlib import redirect_stderr
from importlib.util import find_spec
import io
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
from unittest.mock import patch

import pyarrow as pa
import pyarrow.parquet as pq

from tests.network_guard import sitecustomize
from vectorprobe.cli import main
from vectorprobe.execution.runner import publish
from vectorprobe.planning.planner import compile_plan
from vectorprobe.reporting.exports import export_campaign, summary_row
from tests.support import ROW, STUDY_HEADER, StudyCase
from tests.support.blueprint_models import DRAFT_STUDY, MODELS, write_draft_prices
from tests.support.campaigns import silent
from tests.support.reader import APP, SOURCE_SCHEMA, cell, source, write_pair
from tests.support.search import gemini_response, openai_response


class ReaderLauncherTests(TestCase):
    def test_missing_extra_message_from_cli(self):
        err = io.StringIO()
        with patch("vectorprobe.app.find_spec", return_value=None), redirect_stderr(err):
            self.assertEqual(main(["app", "sample"]), 2)
        self.assertIn('pip install "vectorprobe[app]"', err.getvalue())

    def test_launches_same_interpreter_with_local_config_and_absolute_path(self):
        with TemporaryDirectory() as directory, patch("vectorprobe.app.find_spec", return_value=object()), \
                patch("vectorprobe.app.subprocess.run") as run:
            run.return_value.returncode = 7
            self.assertEqual(main(["app", directory]), 7)
            run.assert_called_once_with([sys.executable, "-m", "streamlit", "run", str(APP / "reader.py"),
                                         "--server.address=127.0.0.1", "--", str(Path(directory).resolve())],
                                        cwd=APP, check=False)

    def test_precision_requires_a_matching_frozen_gateway_endpoint(self):
        def value(provider, route, endpoint):
            req = {"provider": provider, "route": route, "gateway_endpoint": endpoint}
            row = {"provider": provider, "outstanding_exposure": [], "search": {}, "effective_request": req}
            return summary_row(row, [], source_fields={})["listed_route_precision"]

        for precision in ("fp4", "fp8", "fp32"):
            tag = "example/" + precision
            snap = {"tag": tag, "retrieved_at": "2025-01-01T00:00:00Z"}
            self.assertEqual(value("openrouter", tag, snap), precision)
            self.assertIsNone(value("openrouter", "different", snap))
            self.assertIsNone(value("openrouter", tag, {"tag": tag}))
            self.assertIsNone(value("openai", tag, snap))
        for unknown in ("example", "example/us-east-1"):
            self.assertIsNone(value("openrouter", unknown, {"tag": unknown, "retrieved_at": "2025-01-01"}))


@skipUnless(find_spec("streamlit"), "requires the app extra")
class ReaderQueryTests(StudyCase):
    def test_steps_follow_the_selected_coordinate_and_schema(self):
        from vectorprobe.app.data import load_study

        write_draft_prices(self.root)
        config = (DRAFT_STUDY + ROW + 'variant="spring"\n[run]\nweb_search=[true,false]\nrepetitions=2\n'
                  '[budget]\nprice_catalog="prices.json"\n')
        plan = compile_plan(self.study(config))
        responses = iter(("first", "second", "third", "fourth"))

        def reply(wire):
            return {"status": "completed", "output": [
                {"type": "message", "content": [{"type": "output_text", "text": next(responses)}]}]}

        with patch("vectorprobe.execution.campaign.EXPORT_SCHEMA_VERSION", 14):
            publish(plan, reply, silent)
        directory = plan.study.output / plan.run_id
        folder = self.root / "exports"
        folder.mkdir()
        previous = folder / "old.parquet"
        export_campaign(directory, previous)
        self.assertNotIn("steps", pq.read_schema(previous).names)
        legacy = load_study(self.root)
        self.assertEqual(len(legacy.takes), 4)
        for take, in legacy.takes.values():
            self.assertEqual(take.cell["schema_version"], 14)
            self.assertIsNone(take.cell["steps"])
            self.assertIsNone(take.cell["unordered_steps"])
        export_campaign(directory, folder / "new.parquet", latest_schema=True)
        study = load_study(self.root)
        self.assertEqual(study.takes.keys(), legacy.takes.keys())
        self.assertEqual({(c.search_requested, c.repetition) for c in study.takes},
                         {(True, 1), (True, 2), (False, 1), (False, 2)})
        for coordinate, (take,) in study.takes.items():
            self.assertEqual((coordinate.query_id, coordinate.variant, coordinate.model),
                             ("q1", "spring", MODELS["openai"]))
            self.assertEqual(take.cell["schema_version"], 15)
            step, = take.cell["steps"]
            self.assertEqual(step["text"], legacy.takes[coordinate][0].cell["answer"])
            self.assertEqual(take.cell["unordered_steps"], [])

    def reader(self, query_params=None):
        from streamlit.testing.v1 import AppTest

        app = AppTest.from_file(str(APP / "reader.py"))
        if query_params:
            app.query_params.update(query_params)
        with sitecustomize.loopback_tcp(), patch.object(sys, "argv", [str(APP / "reader.py"), str(self.root)]):
            app.run()
        self.assertFalse(app.exception)
        return app

    def test_reader_navigation_includes_anatomy_after_read(self):
        write_pair(self.root, "study-navigation", [cell()])
        app = self.reader()
        links = app.sidebar.get("page_link")
        self.assertEqual([link.proto.label for link in links], ["Read", "Anatomy", "Sources", "Coverage"])

    def test_read_applies_anatomy_coordinate_before_binding_widgets(self):
        write_pair(self.root, "study-navigation", [
            cell(job="first", query_id="q1", planned_order=1),
            cell(job="second", query_id="q2", planned_order=2, search_requested=False),
            cell(job="selected", query_id="q2", planned_order=3, requested_model="chosen",
                 repetition_index=2, answer="The selected take."),
        ])
        params = {f"anatomy-cell-{key}": value for key, value in {
            "question": "EN q2", "model": "openrouter:chosen@sample/fp8",
            "lang": "en", "search": "on", "reasoning": "on", "rep": "2", "axis": "search",
        }.items()}
        app = self.reader(params)
        self.assertIn("The selected take.", [item.value for item in app.markdown])
        self.assertEqual(app.pills(key="rep").value, [2])
        self.assertFalse(any(key.startswith("anatomy-cell-") for key in app.query_params))

    def test_reader_shows_recorded_search_queries(self):
        from vectorprobe.app.data import load_study

        literal = '  *bold* _word_ `tick` <b>¿Árbol?</b> [x](url)  spaced  '
        values = [literal, "luz\n de día", "東京" * 200 + "  "]
        body = openai_response()
        body["output"][0]["action"].update(query=values[0], queries=values)
        write_draft_prices(self.root)
        study = DRAFT_STUDY + ROW + '\n[run]\nweb_search=[true]\n[budget]\nprice_catalog="prices.json"\n'
        plan = compile_plan(self.study(study))
        with patch("vectorprobe.execution.campaign.EXPORT_SCHEMA_VERSION", 12):
            publish(plan, lambda wire: body, silent)
        directory = plan.study.output / plan.run_id
        folder = self.root / "exports"
        folder.mkdir()
        export_campaign(directory, folder / "previous.parquet")
        current = folder / "current.parquet"

        previous = self.reader()
        self.assertNotIn("**Searched for**", [item.value for item in previous.markdown])
        self.assertFalse(any(item.label.startswith("Raw search data") for item in previous.expander))
        export_campaign(directory, current, latest_schema=True)
        app = self.reader()
        markdown = [item.value for item in app.markdown]
        self.assertIn("**Searched for**", markdown)
        self.assertNotIn("**Search links**", markdown)
        expected = (
            f"- `` {literal} ``\n"
            "- ` luz `\\\n  &#8203;`  de día `\n"
            f"- ` {values[2]} `"
        )
        self.assertIn(expected, markdown)
        self.assertFalse(app.code)
        raw, = [item for item in app.expander if item.label == "Raw search data · 5 paths"]
        self.assertFalse(raw.proto.expanded)
        tree, = raw.get("bidi_component")
        self.assertEqual(tree.proto.component_name, "search_raw_tree")
        paths = json.loads(tree.proto.json)["nodes"]
        path = next(node for node in paths if node["key"] == "$.output[0]")
        action = next(node for node in path["children"] if node["key"] == "action")
        queries = next(node for node in action["children"] if node["key"] == "queries")
        self.assertEqual([json.loads(node.get("full_text", node["value"])) for node in queries["children"]], values)
        take, = next(iter(load_study(self.root).takes.values()))
        self.assertEqual(take.cell["schema_version"], 15)
        self.assertEqual(take.cell["steps"][0]["queries"], values)
        self.assertEqual(take.cell["unordered_steps"], [])
        self.assertEqual([q["query"] for q in take.cell["search_queries"]], values)
        table = pq.read_table(current)
        field = table.schema.field("search_queries")
        empty = table.set_column(table.schema.get_field_index(field.name), field, pa.array([None], type=field.type))
        pq.write_table(empty, current)
        self.assertNotIn("**Searched for**", [item.value for item in self.reader().markdown])

    def test_gemini_search_links_and_text_tree_across_schema_upgrade(self):
        body = gemini_response()
        url = "https://search.test/?q=trees&v=2"
        html = f'<a href="{url}" class="chip">trees</a><img src="https://untrusted.test/unsafe">'
        body["candidates"][0]["groundingMetadata"]["searchEntryPoint"] = {"renderedContent": html}
        write_draft_prices(self.root)
        provider = f'[providers.gemini]\nmodels=["{MODELS["gemini"]}"]\n'
        config = STUDY_HEADER + provider + ROW + '\n[run]\nweb_search=[true]\n[budget]\nprice_catalog="prices.json"\n'
        plan = compile_plan(self.study(config))
        with patch("vectorprobe.execution.campaign.EXPORT_SCHEMA_VERSION", 13):
            publish(plan, lambda wire: body, silent)
        directory = plan.study.output / plan.run_id
        folder = self.root / "exports"
        folder.mkdir()
        old = folder / "saved.parquet"
        export_campaign(directory, old)
        saved = pq.read_table(old)
        self.assertEqual(saved["schema_version"].to_pylist(), [13])
        self.assertEqual(saved.schema.field("search_queries").type.value_type.names, ["provider", "query", "path"])
        self.assertNotIn("search_raw", saved.column_names)
        previous = self.reader()
        self.assertIn("- ` trees `\n- ` trees `\n- ` buds `", [item.value for item in previous.markdown])
        self.assertNotIn("**Search links**", [item.value for item in previous.markdown])
        self.assertFalse(any(item.label.startswith("Raw search data") for item in previous.expander))

        current = folder / "current.parquet"
        export_campaign(directory, current, latest_schema=True)
        data, = pq.read_table(current).to_pylist()
        self.assertEqual([q["url"] for q in data["search_queries"]], [url, None, None])
        app = self.reader()
        self.assertIn("**Search links**", [item.value for item in app.markdown])
        destination = url.replace("&", r"\&")
        links, = [item for item in app.markdown if url in item.value]
        self.assertEqual(links.value, f"- [\x60 {url} \x60](<{destination}>)")
        for item in [*app.markdown, *app.get("html")]:
            self.assertNotIn("untrusted.test", str(item.proto))
        raw, = [item for item in app.expander if item.label == "Raw search data · 2 paths"]
        self.assertFalse(raw.proto.expanded)
        tree, = raw.get("bidi_component")
        paths = json.loads(tree.proto.json)["nodes"]
        path = next(node for node in paths if node["key"] == "$.candidates[0].groundingMetadata")
        fields = {node["key"]: node for node in path["children"]}
        rendered, = fields["searchEntryPoint"]["children"]
        self.assertEqual(rendered["key"], "renderedContent")
        self.assertEqual(rendered["value"], json.dumps(html))
        support, = fields["groundingSupports"]["children"]
        segment = next(node for node in support["children"] if node["key"] == "segment")
        self.assertNotIn("text", [node["key"] for node in segment["children"]])
        export_campaign(directory, old)
        self.assertEqual(pq.read_table(old), saved)

    def test_search_on_answer_without_evidence_has_a_secondary_note(self):
        write_draft_prices(self.root)
        config = DRAFT_STUDY + ROW + '\n[run]\nweb_search=[true,false]\n[budget]\nprice_catalog="prices.json"\n'
        plan = compile_plan(self.study(config))
        response = {"status": "completed", "output": [
            {"type": "message", "content": [{"type": "output_text", "text": "Just an answer."}]}]}
        publish(plan, lambda wire: response, silent)
        folder = self.root / "exports"
        folder.mkdir()
        path = folder / "current.parquet"
        export_campaign(plan.study.output / plan.run_id, path)
        self.assertEqual(pq.read_table(path)["search_raw"].null_count, 2)
        app = self.reader()
        self.assertFalse(any(item.label.startswith("Raw search data") for item in app.expander))
        note = ":small[:gray[No raw search data was recorded for this answer.]]"
        self.assertEqual([item.value for item in app.markdown].count(note), 1)
        self.assertNotIn("**Searched for**", [item.value for item in app.markdown])


@skipUnless(find_spec("streamlit"), "requires the app extra")
class ReaderDataTests(TestCase):
    def setUp(self):
        from vectorprobe.app import data
        self.data = data
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.study = Path(folder.name)

    def test_recursive_pairs_latest_answer_sources_and_distinct_coordinates(self):
        original = cell(source_count=2)
        later = cell("retry", "new", "second", 1, reasoning_condition="provider_default", reasoning_requested=None)
        failed = cell("final", "last", "third", 2, status="received_error", answer=None)
        other = cell("other", job="another", requested_route="sample/fp4")
        other_query = cell("original", job="different-question", query_id="question-two")
        paths = write_pair(self.study, "study-main", [original, other_query], [source(original, 2), source(original, 1)])
        write_pair(self.study, "nested/study-main", [later, failed, other])
        write_pair(self.study, "nested/selection-copy", [original], [source(original, 1), source(original, 2)])
        write_pair(self.study, "nested/study-linkage", [original])
        (paths[0].parent / "study-orphan.parquet").touch()
        lock = paths[0].parent / ".vectorprobe-export.lock"
        lock.write_bytes(b"read-only sentinel")
        before = {p: (p.stat().st_size, p.stat().st_mtime_ns) for p in self.study.rglob("*") if p.is_file()}
        result = self.data.load_study(self.study)
        self.assertEqual(result.study_id, "sample")
        self.assertEqual(len(result.campaigns), 3)
        self.assertEqual(len(result.takes), 4)
        takes = result.takes[self.data.coordinate(original)]
        self.assertEqual([t.cell["attempt_id"] for t in takes], ["first", "third"])
        default = self.data.coordinate(later)
        self.assertEqual(default.reasoning_arm, "default")
        self.assertEqual([t.cell["attempt_id"] for t in result.takes[default]], ["second"])
        self.assertEqual([s["rank"] for s in result.sources["study-main", "job"]], [1, 2])
        self.assertEqual(result.sources["nested/study-main", "new"], ())
        self.assertEqual(before, {p: (p.stat().st_size, p.stat().st_mtime_ns)
                                  for p in self.study.rglob("*") if p.is_file()})

    def test_cache_tracks_both_files_and_falls_back_to_latest_gap(self):
        first = cell(status="incomplete", answer=None, source_count=1)
        newer = cell("retry", "new", "second", 1, status="received_error", answer=None)
        cells, sources = write_pair(self.study, "study-main", [first, newer], [source(first, 1)])
        key = self.data.coordinate(first)
        before = self.data.load_study(self.study)
        self.assertEqual(before.takes[key][0].cell["attempt_id"], "second")
        reclassified = dict(first, status="answered", answer="Recovered.")
        previous = cells.stat().st_mtime_ns
        pq.write_table(pa.Table.from_pylist([reclassified, newer]), cells)
        os.utime(cells, ns=(previous + 10_000_000, previous + 10_000_000))
        self.assertEqual(self.data.load_study(self.study).takes[key][0].cell["attempt_id"], "first")
        previous = sources.stat().st_mtime_ns
        updated_source = source(first, 1) | {"kind": "returned"}
        pq.write_table(pa.Table.from_pylist([updated_source], schema=SOURCE_SCHEMA), sources)
        os.utime(sources, ns=(previous + 10_000_000, previous + 10_000_000))
        self.assertEqual(self.data.load_study(self.study).sources["study-main", "job"][0]["kind"], "returned")

    def test_rejects_mixed_versions_and_mismatched_sources(self):
        write_pair(self.study, "study-first", [cell()])
        write_pair(self.study, "deep/study-old", [cell(schema_version=3)])
        with self.assertRaisesRegex(self.data.ExportError, "Unknown export schema"):
            self.data.load_study(self.study)
        write_pair(self.study, "deep/study-old", [cell(source_count=1)], [source(cell(attempt="other"), 1)])
        with self.assertRaisesRegex(self.data.ExportError, "selected attempt"):
            self.data.load_study(self.study)

    def test_early_schema_four_and_single_study_guard(self):
        early = cell()
        del early["listed_route_precision"]
        write_pair(self.study, "study-first", [early])
        result = self.data.load_study(self.study)
        self.assertIsNone(result.takes[self.data.coordinate(early)][0].cell["listed_route_precision"])
        write_pair(self.study, "study-second", [cell(study_id="different")])
        with self.assertRaisesRegex(self.data.ExportError, "more than one study"):
            self.data.load_study(self.study)

    def test_schema_four_and_five_keep_sources_on_their_own_takes(self):
        first = cell(source_count=1)
        second = cell(run="later", attempt="second", hour=1, schema_version=5, source_count=1,
                      served_differs_from_requested=True, served_route_precision="fp4")
        for stem, row in (("study-pinned", first), ("study-fallback", second)):
            write_pair(self.study, stem, [row], [source(row, 1)])
        result = self.data.load_study(self.study)
        new, old = result.takes[self.data.coordinate(first)]
        self.assertEqual((new.cell["served_differs_from_requested"], new.cell["served_route_precision"]), (True, "fp4"))
        for take in (new, old):
            item, = result.sources[take.campaign, take.cell["job_id"]]
            self.assertEqual(item["attempt_id"], take.cell["attempt_id"])

    def test_empty_campaign_requires_a_recognised_cell_schema(self):
        from vectorprobe.reporting.export_schema import COLUMNS, SOURCE_COLUMNS
        from vectorprobe.reporting.exports import _arrow_schema

        cells, sources = write_pair(self.study, "study-empty", [cell()])
        pq.write_table(pa.Table.from_pylist([], schema=_arrow_schema(pa, COLUMNS)), cells)
        pq.write_table(pa.Table.from_pylist([], schema=_arrow_schema(pa, SOURCE_COLUMNS)), sources)
        study = self.data.load_study(self.study)
        self.assertEqual(study.campaigns, ("study-empty",))
        self.assertFalse(study.takes)
        pq.write_table(pa.table({"schema_version": pa.array([], type=pa.int64())}), cells)
        with self.assertRaisesRegex(self.data.ExportError, "Unknown export schema"):
            self.data.load_study(self.study)

    def test_newer_duplicate_exposes_typed_error_evidence_and_legacy_nulls(self):
        from vectorprobe.evidence.provider_errors import ERROR_FIELDS

        old = cell(status="received_error", answer=None, search_requested=False)
        other = cell(job="other", status="pending")
        evidence = {"provider_error_code": {"path": "$.error.code", "value": 403}}
        fields = dict.fromkeys(ERROR_FIELDS) | {"provider_error_code": "403", "provider_error_evidence": json.dumps(evidence)}
        new = old | fields | dict(schema_version=7, search_location_profile=None, search_location_requested=None,
                                  search_location_reported=None, search_location_evidence=None, attempts=[fields])
        write_pair(self.study, "a-historical", [old, other])
        write_pair(self.study, "z-current", [new])
        data = self.data.load_study(self.study)
        take, = data.takes[self.data.coordinate(old)]
        self.assertEqual(take.campaign, "z-current")
        for item in (take.cell, take.cell["attempts"][0]):
            self.assertEqual(item["provider_error_code"], 403)
            self.assertEqual(item["provider_error_evidence"], evidence)
        self.assertTrue(all(data.takes[self.data.coordinate(other)][0].cell[key] is None for key in ERROR_FIELDS))
        old_location = cell(provider="openai", search_mechanism=None)
        refreshed = old_location | {"schema_version": 7, "search_location_profile": None,
                                    "search_location_evidence": '{"disposition":"historical_unverified"}'}
        self.assertEqual(self.data.coordinate(old_location), self.data.coordinate(refreshed))
        del new["provider_error_evidence"]
        write_pair(self.study, "z-current", [new])
        with self.assertRaisesRegex(self.data.ExportError, "Missing provider error"):
            self.data.load_study(self.study)

    def test_three_schema_versions_preserve_location_arms_and_per_take_source_joins(self):
        def current(run, profile, fields, disposition, **changes):
            evidence = {"disposition": disposition, "search_observed": "used", "native_comparison": True}
            return cell(run=run, job=run, attempt=run, hour=2, schema_version=6, source_count=1,
                        search_location_profile=profile, search_location_requested=json.dumps(fields),
                        search_location_reported=None, search_location_evidence=json.dumps(evidence), **changes)

        old = cell(source_count=1)
        middle = cell(run="middle", job="middle", attempt="middle", schema_version=5, source_count=1)
        neutral = current("neutral", "none", {}, "neutral")
        good = current("good", "home", {"country": "CO", "city": "Medellín"}, "localized_request")
        downgrade = current("downgrade", "home", {"city": "Medellín", "country": "CO"}, "excluded_non_native")
        other = current("other", "home", {"country": "NZ"}, "localized_request")
        default = current("default", "home", {"country": "NZ"}, "localized_request", reasoning_condition="provider_default")
        legacy_us = cell(run="us", provider="openai", search_mechanism="web_search", source_count=1)
        new_us = current("modern", "none", {}, "neutral", provider="openai")
        off = current("off", None, None, "unused", search_requested=False)
        for row in (old, middle, neutral, good, downgrade, other, default, legacy_us, new_us, off):
            write_pair(self.study, "study-" + row["run_id"], [row], [source(row, 1)])
        result = self.data.load_study(self.study)
        self.assertEqual(len(result.takes), 7)
        self.assertEqual(len(result.takes[self.data.coordinate(old)]), 3)
        self.assertEqual(len(result.for_location("home")), 3)
        self.assertEqual(len(result.for_location("home")[self.data.coordinate(good)]), 2)
        self.assertEqual([t.cell["run_id"] for t in result.for_location("home", qualified_only=True)[self.data.coordinate(good)]], ["good"])
        self.assertEqual(self.data.coordinate(legacy_us).historical_location, "historical_us_default")
        self.assertEqual(self.data.coordinate(new_us).location_profile, "none")
        self.assertIsNone(self.data.coordinate(off).location_profile)
        self.assertEqual(self.data.coordinate(default).reasoning_arm, "default")
        for takes in result.takes.values():
            for take in takes:
                joined, = result.sources[take.campaign, take.cell["job_id"]]
                self.assertEqual((joined["run_id"], joined["attempt_id"]), (take.cell["run_id"], take.cell["attempt_id"]))

    def test_streamlit_reader_opens_fixture_and_handles_missing_exports(self):
        from streamlit.testing.v1 import AppTest
        with sitecustomize.loopback_tcp(), patch.object(sys, "argv", [str(APP / "reader.py"), str(self.study)]):
            at = AppTest.from_file(str(APP / "reader.py")).run()
            self.assertFalse(at.exception)
            self.assertIn("No paired Parquet exports", at.info[0].value)
            write_pair(self.study, "study-main", [cell()])
            at.run()
            self.assertFalse(at.exception)
            self.assertEqual(at.title[0].value, "Read")
            self.assertIn("sample", [item.value for item in at.sidebar.text])
