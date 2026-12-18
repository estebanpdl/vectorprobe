from importlib.util import find_spec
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
from vectorprobe.app.text import neutralize_markdown
from tests.support.reader import APP, cell, source, write_pair


class ReaderMarkdownTests(TestCase):
    def test_model_links_and_images_become_inert(self):
        text = (
            'See [**label**](https://example.org/a_(b) "caption (") and [reference][guide].\n'
            '![inline](https://example.org/image) ![ref][guide] ![guide]\n'
            '[![linked](https://example.org/image)](https://example.net/)\n'
            '[guide]: <https://example.org/reference> "Read this"\n'
            '<https://example.org/> www.example.org reader@example.org <img src="remote"> $12'
        )
        safe = neutralize_markdown(text)
        self.assertIn("**label** ⟨example.org⟩", safe)
        self.assertIn("reference ⟨example.org⟩", safe)
        self.assertIn("⟨example.net⟩", safe)
        self.assertEqual(safe.count("&#91;image removed&#93;"), 4)
        self.assertNotIn("/image", safe)
        self.assertNotIn("[guide]", safe)
        self.assertIn("`https://example.org/`", safe)
        self.assertIn("`www.example.org`", safe)
        self.assertNotIn("reader@example", safe)
        self.assertIn(r"\<img", safe)
        self.assertIn(r"\$12", safe)

    def test_bare_links_near_code_or_escapes_stay_inert(self):
        safe = neutralize_markdown(r"A \https://example.org and " + "`text with www.example.org`")
        self.assertNotIn("https://", safe)
        self.assertNotIn("www.example", safe)

    def test_labeled_relative_link_and_unmatched_markup(self):
        self.assertEqual(neutralize_markdown("[chapter](../chapter)"), "chapter")
        self.assertEqual(neutralize_markdown("![ambiguous] [unfinished"), r"!\[ambiguous] \[unfinished")


@skipUnless(find_spec("streamlit"), "requires the app extra")
class ReaderViewTests(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.study = Path(folder.name)

    def _question_cell(self, language, job, **changes):
        fields = dict(language=language, query_id=f"question-{language}", narrative="study-topic",
                      prompt=f"Fixture question in {language}.")
        return cell(job=job, **(fields | changes))

    def _read(self, args, query_params=None):
        from streamlit.testing.v1 import AppTest
        app = AppTest.from_file(str(APP / "reader.py"))
        if query_params:
            app.query_params.update(query_params)
        return self._run_reader(app, args)

    def _run_reader(self, app, args=None):
        args = [str(self.study)] if args is None else args
        with sitecustomize.loopback_tcp(), patch.object(sys, "argv", [str(APP / "reader.py"), *args]):
            app.run()
        self.assertFalse(app.exception)
        return app

    def _headings(self, app):
        return [item.value.removeprefix("### ") for item in app.markdown if item.value.startswith("### ")]

    def _error_messages(self, app):
        return [
            json.loads(element.proto.json)["message"]
            for element in app.get("bidi_component")
            if element.proto.component_name == "provider_error_message"
        ]

    def _secondary_notes(self, app):
        prefix = ":small[:gray["
        return [item.value.removeprefix(prefix).removesuffix("]]")
                for item in app.markdown if item.value.startswith(prefix)]

    def _count_line(self, app):
        line = next(item.value for item in app.markdown if "\u00a0cells · " in item.value)
        self.assertTrue(all(" " not in part for part in line.split(" · ")))
        return line.replace("\u00a0", " ")

    def test_startup_distinguishes_unknown_counts_zero_cells_and_schema_error(self):
        missing = self._read([])
        self.assertIn("No study selected", missing.info[0].value)
        self.assertEqual(self._count_line(missing).count("—"), 7)

        study = str(self.study)
        no_exports = self._read([study])
        self.assertIn("No paired Parquet exports", no_exports.info[0].value)
        self.assertEqual(self._count_line(no_exports).count("0 "), 7)

        from vectorprobe.reporting.export_schema import COLUMNS, SOURCE_COLUMNS
        from vectorprobe.reporting.exports import _arrow_schema
        cells, sources = write_pair(self.study, "study-fixture", [cell()])
        pq.write_table(pa.Table.from_pylist([], schema=_arrow_schema(pa, COLUMNS)), cells)
        pq.write_table(pa.Table.from_pylist([], schema=_arrow_schema(pa, SOURCE_COLUMNS)), sources)
        empty = self._read([study])
        self.assertIn("contain no cells", empty.info[0].value)
        self.assertEqual(self._count_line(empty).count("0 "), 7)

        write_pair(self.study, "study-fixture", [cell(schema_version=3)])
        unknown = self._read([study])
        self.assertEqual(unknown.error[0].value, "This study's exports can't be read.")
        self.assertIn("Unknown export schema", unknown.code[0].value)
        self.assertEqual(unknown.button[0].label, "Reload")
        self.assertEqual(self._count_line(unknown).count("—"), 7)

        cells.write_bytes(b"corrupt fixture")
        error = self._read([study])
        self.assertEqual(error.error[0].value, "This study's exports can't be read.")
        self.assertIn("Could not read the study exports", error.code[0].value)
        self.assertEqual(self._count_line(error).count("—"), 7)

    def test_read_pairs_translations_and_keeps_latest_answered_despite_later_error(self):
        from vectorprobe.app.data import coordinate
        first = self._question_cell("en", "old", answer="Older answer.", source_count=1)
        latest = self._question_cell("en", "new", hour=1, answer="[Latest answer](https://example.org/).",
                                     reasoning_text="Readable reasoning.", cost_kind="reported", cost_usd="0.003413274",
                                     source_count=4)
        failed = self._question_cell("en", "failed", hour=2, answer=None, status="received_error")
        spanish = self._question_cell("es", "spanish", answer="Spanish answer.")
        write_pair(self.study, "study-early", [first, spanish], [source(first, 17)])
        _, latest_sources = write_pair(self.study, "study-latest", [latest])
        title = "Evidence at https://example.org/1"
        media_url = "https://imgs.search.example.org/3"
        pq.write_table(pa.Table.from_pylist([
            source(latest, 1) | {"domain": "example.org", "title": title},
            source(latest, 2) | {"kind": "search_result", "domain": "example.org", "title": "Returned source"},
            source(latest, 3) | {"kind": "media", "domain": "imgs.search.example.org", "url": media_url},
            source(latest, 4) | {"domain": "example.org", "title": "example.org"},
        ]), latest_sources)
        write_pair(self.study, "study-failed", [failed])

        app = self._read([str(self.study)])
        self.assertEqual(app.title[0].value, "Read")
        markdown = "\n".join(item.value for item in app.markdown)
        self.assertNotIn("Older answer.", markdown)
        self.assertIn("Latest answer ⟨example.org⟩.", markdown)
        self.assertIn("Spanish answer.", markdown)
        self.assertIn("Readable reasoning.", markdown)
        self.assertIn("### English", [item.value for item in app.markdown])
        visible_text = [element.value for element in app.text]
        self.assertIn("Cost · 0.003413 USD · reported", visible_text)
        footnotes = f"● 1 · example.org · {title}\n● 4 · example.org"
        self.assertIn(footnotes, visible_text)
        self.assertFalse(any("Returned source" in value for value in visible_text))
        self.assertIn("2 cells · 2 answered · 0 incomplete · 0 errors", self._count_line(app))
        self.assertTrue(self._count_line(app).endswith("2 other takes"))
        self.assertEqual(len(app.sidebar.toggle), 1)
        self.assertIn("Sources · 4 · ● 2 cited · ○ 1 returned · ▧ 1 media",
                      [element.label for element in app.expander])
        table = app.dataframe[0].value
        self.assertEqual(table.columns.tolist(), ["Rank", "Evidence", "Domain", "URL", "Title"])
        self.assertEqual(table["Rank"].tolist(), [1, 4, 2, 3])
        self.assertEqual(table.iloc[3].to_dict(), {
            "Rank": 3, "Evidence": "▧ Media", "Domain": "imgs.search.example.org", "URL": media_url, "Title": "",
        })

        app.session_state[f"read-take-{hash(coordinate(first))}"] = 1
        self._run_reader(app)
        self.assertIn("Older answer.", [item.value for item in app.markdown])
        self.assertIn("● 17 · — · —", [element.value for element in app.text])
        self.assertNotIn(footnotes, [element.value for element in app.text])
        self.assertIn("Sources · 1 · ● 1 cited", [element.label for element in app.expander])
        self.assertEqual(app.dataframe[0].value["URL"].tolist(), ["https://example.org/17"])
        self.assertNotIn("Readable reasoning.", [item.value for item in app.markdown])

    def test_take_pills_keep_campaign_punctuation_and_switch_takes(self):
        from vectorprobe.app.coordinates import take_picker_key
        from vectorprobe.app.data import coordinate

        trial = self._question_cell("en", "trial", answer="Trial answer.")
        stable = self._question_cell("en", "stable", hour=1, answer="Stable answer.")
        write_pair(self.study, "sample-canopy-__trial__", [trial])
        write_pair(self.study, "sample-stable", [stable])

        app = self._read([str(self.study)])
        picker = app.pills(key=take_picker_key(coordinate(stable)))
        self.assertEqual(picker.options, [":green[●] stable", r":green[●] canopy-\_\_trial\_\_"])
        self.assertIn("Stable answer.", [item.value for item in app.markdown])

        picker.set_value(1)
        self._run_reader(app)
        answers = [item.value for item in app.markdown]
        self.assertIn("Trial answer.", answers)
        self.assertNotIn("Stable answer.", answers)

    def test_link_focuses_exact_route_and_selected_repetition(self):
        from vectorprobe.app.coordinates import cell_link, study_questions
        from vectorprobe.app.data import coordinate, load_study
        main = self._question_cell("en", "main", search_requested=False)
        gap = self._question_cell("en", "gap", requested_route="example/no-tag", repetition_index=3,
                                  listed_route_precision=None, status="unsupported", answer=None,
                                  reason="This route does not offer the assigned condition.")
        write_pair(self.study, "study-pair", [gap, main])
        question = study_questions(load_study(self.study))[0]
        link = cell_link(coordinate(gap), question)
        self.assertEqual(link["axis"], "search")
        app = self._read([str(self.study)], link)
        self.assertEqual(app.selectbox(key="model").value, link["model"])
        notes = self._secondary_notes(app)
        self.assertTrue(any("precision unknown" in note for note in notes))
        self.assertTrue(any(note.startswith("Repetition 3") for note in notes))
        self.assertIn(gap["reason"], [item.value for item in app.text])

    def test_read_resolves_repetition_query_values(self):
        write_pair(self.study, "study-repetitions", [
            cell(job="first", repetition_index=1),
            cell(job="second", repetition_index=2),
        ])
        for query_value, expected in (
            ("2", [2]), ("99", [1]), ("unknown", [1]), (["1", "2"], [1, 2]), ("", []),
        ):
            with self.subTest(query_value=query_value):
                app = self._read([str(self.study)], {"rep": query_value})
                self.assertEqual(app.pills(key="rep").value, expected)

    def test_read_resets_stale_repetition_state_before_binding(self):
        from streamlit.testing.v1 import AppTest

        write_pair(self.study, "study-repetitions", [
            cell(job="first", repetition_index=1),
            cell(job="second", repetition_index=2),
        ])
        for stale_value, expected in ((2, [1]), ("2", [1]), ([99], [1]), ([2, 99], [2])):
            with self.subTest(stale_value=stale_value):
                app = AppTest.from_file(str(APP / "reader.py"))
                app.session_state["rep"] = stale_value
                self._run_reader(app)
                self.assertEqual(app.pills(key="rep").value, expected)

    def test_read_shows_reported_error_shapes_and_field_sources(self):
        from vectorprobe.evidence.provider_errors import ERROR_FIELDS

        message = (
            '    server detail\nroot cause\n'
            '<img src="https://example.org/p.png"> · [help](https://example.org/)\n\n'
        )
        defaults = dict.fromkeys(ERROR_FIELDS) | dict(
            schema_version=7, search_location_profile=None, search_location_requested=None,
            search_location_reported=None, search_location_evidence=None,
        )
        code_path = "$.error.code"
        message_path = "$.error.message"
        upstream_path = "$.error.metadata.provider_error_code"
        provider_path = "$.error.metadata.provider_name"
        shapes = (
            (403, {"provider_error_code": (code_path, 403)}, "HTTP 403"),
            (403, {"provider_error_code": (code_path, 403),
                   "upstream_error_code": (upstream_path, "data_inspection_failed"),
                   "upstream_provider": (provider_path, "Alibaba")},
             "HTTP 403 · data_inspection_failed (Alibaba)"),
            (200, {"provider_error_code": (code_path, "image_content_policy_violation"),
                   "provider_error_type": ("$.error_type", "content_policy_violation")},
             "HTTP 200 · content_policy_violation · image_content_policy_violation"),
            (429, {"provider_error_code": (code_path, 429), "upstream_provider": (provider_path, "Alibaba")},
             "HTTP 429 · upstream provider Alibaba"),
        )
        rows = []
        for rep, (status, fields, _) in enumerate(shapes, 1):
            reported = fields | {"provider_error_message": (message_path, message)}
            evidence = {name: {"path": path, "value": value} for name, (path, value) in reported.items()}
            values = {name: str(value) for name, (_, value) in reported.items()}
            values["provider_error_evidence"] = json.dumps(evidence)
            for language in ("en", "es"):
                rows.append(self._question_cell(
                    language, f"{language}-error-{rep}", **(defaults | values), search_requested=False,
                    repetition_index=rep, status="received_error", answer=None,
                    http_status=status, attempt_count=1, error_class="terminal",
                    reason="Inferred explanation", error_message="SDK message",
                ))
        write_pair(self.study, "study-errors", rows)

        for rep, (status, fields, summary) in enumerate(shapes, 1):
            with self.subTest(rep=rep):
                app = self._read([str(self.study)], {"rep": str(rep)})
                self.assertIn("The provider returned an error.", self._secondary_notes(app))
                text = [item.value for item in app.text]
                self.assertIn(summary, text)
                self.assertIn("Attempts · 1", text)
                self.assertEqual(self._error_messages(app), [message, message])
                details = next(item for item in app.expander if item.label == "Error field sources")
                origins = [item.value for item in details.text]
                self.assertEqual(len(origins), len(fields) + 2)
                self.assertIn(f"http_status · {status}", origins)
                self.assertIn(f"provider_error_message · {message_path}", origins)
                for name, (path, value) in fields.items():
                    self.assertIn(f"{name} · {path} · {value}", origins)
                for omitted in ("received_error", "terminal", "Inferred explanation", "SDK message"):
                    self.assertNotIn(omitted, "\n".join(text))
                self.assertFalse(any(message in item.value for item in app.markdown))

    def test_legacy_error_keeps_the_recorded_message_and_http_status(self):
        message = "    Recorded error.\r\nDetails\r\n\r\n"
        write_pair(self.study, "study-old-error", [
            self._question_cell("en", "legacy", status="received_error", answer=None, http_status=429,
                                error_message=message, error_class="transient"),
        ])
        app = self._read([str(self.study)])
        text = [item.value for item in app.text]
        self.assertIn("HTTP 429", text)
        self.assertEqual(self._error_messages(app), [message])
        self.assertIn("http_status · 429", text)
        self.assertIn("error_message", text)
        self.assertTrue(all("transient" not in value and "provider_error_code" not in value for value in text))

    def test_coverage_error_details_follow_the_repetition_to_open(self):
        from streamlit.testing.v1 import AppTest

        message = "    upstream detail\nroot cause\n\n"
        write_pair(self.study, "study-error", [
            self._question_cell("en", "answer", repetition_index=1, http_status=None,
                                upstream_error_code=None, upstream_provider=None, error_message=None),
            self._question_cell("en", "error", repetition_index=2, status="received_error", answer=None,
                                http_status=403, upstream_error_code="data_inspection_failed",
                                upstream_provider="Alibaba", error_message=message),
        ])
        app = AppTest.from_string(f"""
from pathlib import Path
import streamlit as st
from vectorprobe.app.data import load_study
from vectorprobe.app.views.coverage import show
show(load_study(Path({str(self.study)!r})), lambda link: st.text(link["rep"]), True)
""")
        with sitecustomize.loopback_tcp():
            app.run()
            app.segmented_control(key="coverage-rep-0").set_value(2).run()
        self.assertEqual(app.dataframe[0].value.iloc[0]["EN +/+"], "●✕")
        # AppTest has no cell selection action. Send the same positional state as the ledger.
        state = app._tree.get_widget_states()
        widget = state.widgets.add()
        widget.id = app.dataframe[0].proto.id
        widget.string_value = json.dumps({"selection": {"cells": [[0, "EN +/+"]]}})
        with sitecustomize.loopback_tcp():
            app._run(widget_state=state)
        self.assertFalse(app.exception)
        self.assertFalse(any(item.value == "2" for item in app.text))
        self.assertIn("HTTP 403 · data_inspection_failed (Alibaba)", [item.value for item in app.text])
        self.assertEqual(self._error_messages(app), [message])
        self.assertIn("Repetition 2", next(item.value for item in app.text if "sample/model" in item.value))
        self.assertEqual(app.button(key="coverage-open-error").label, "Open in Read")

    def test_coverage_keeps_distinct_routes_severity_and_additional_takes(self):
        from streamlit.testing.v1 import AppTest
        english = self._question_cell("en", "initial", reasoning_condition="provider_default")
        spanish = self._question_cell("es", "second", status="incomplete", answer=None)
        retry = self._question_cell("en", "retry", status="received_error", answer=None, reasoning_condition="provider_default")
        sibling = self._question_cell("en", "sibling", requested_route="example/no-tag",
                                      listed_route_precision=None, status="unsupported", answer=None)
        write_pair(self.study, "study-initial", [english, spanish])
        write_pair(self.study, "study-retries", [retry, sibling])
        app = AppTest.from_string(f"""
import os
from pathlib import Path
from vectorprobe.app.data import load_study
from vectorprobe.app.views.coverage import show
show(load_study(Path({str(self.study)!r})), lambda link: None, True)
""")
        with sitecustomize.loopback_tcp():
            app.run()
        self.assertFalse(app.exception)
        frame = app.dataframe[0].value
        self.assertEqual(len(frame), 2)
        self.assertEqual(frame.iloc[0]["Model / route"], "sample/model @ example/no-tag")
        self.assertEqual(frame.iloc[0]["Precision"], "unknown")
        self.assertEqual(frame.iloc[1]["Precision"], "fp8")
        self.assertIn("–", frame.iloc[0]["EN +/+"])
        self.assertIn("● +1 †", frame.iloc[1]["EN +/default"])
        self.assertIn("◐", frame.iloc[1]["ES +/+"])
        self.assertIn("·", frame.iloc[0]["ES +/+"])
        self.assertEqual(list(frame.columns[2:]), ["EN +/default", "EN +/+", "ES +/default", "ES +/+"])
        self.assertIn("3 cells · 1 answered · 1 incomplete · 0 errors", self._count_line(app))
        with sitecustomize.loopback_tcp():
            app.sidebar.multiselect[0].set_value(["openrouter:sample/model@sample/fp8"]).run()
        self.assertFalse(app.exception)
        self.assertIn("3 cells · 1 answered · 1 incomplete · 0 errors", self._count_line(app))
        self.assertIn("1 cell hidden by this filter.", self._secondary_notes(app))

    def test_one_language_compares_search_in_study_order(self):
        write_pair(self.study, "study-order", [
            self._question_cell("es", "off", planned_order=2, search_requested=False),
            self._question_cell("es", "on", planned_order=1, status="unsupported", answer=None),
        ])
        app = self._read([str(self.study)])
        compare = app.segmented_control(key="axis")
        self.assertEqual(compare.options, ["search"])
        self.assertEqual(compare.value, "search")
        self.assertEqual(self._headings(app), ["Search on", "Search off"])
        self.assertTrue(any(note.startswith("Not comparable here: Language (Spanish only)")
                            for note in self._secondary_notes(app)))

    def test_three_languages_use_bound_distinct_sides_in_study_order(self):
        write_pair(self.study, "study-first", [
            self._question_cell("fr", "fr", planned_order=2),
            self._question_cell("es", "es", planned_order=1),
        ])
        write_pair(self.study, "study-second", [
            self._question_cell("en", "en", planned_order=0),
            self._question_cell("es", "es-retry", planned_order=3, hour=1),
        ])
        app = self._read([str(self.study)])
        self.assertEqual(app.segmented_control(key="lang").value, "es")
        self.assertEqual(app.selectbox(key="vs-lang").value, "fr")
        self.assertEqual(self._headings(app), ["Spanish", "fr"])

        linked = self._read([str(self.study)], {"lang": "fr", "vs-lang": "es"})
        self.assertEqual(self._headings(linked), ["fr", "Spanish"])
        linked.segmented_control(key="lang").set_value("es")
        self._run_reader(linked)
        self.assertNotIn("es", linked.selectbox(key="vs-lang").options)
        self.assertEqual(self._headings(linked), ["Spanish", "fr"])

    def test_three_reasoning_arms_keep_the_held_value_when_comparing(self):
        arms = ("on", "deliberate", "off")
        write_pair(self.study, "study-arms", [
            self._question_cell(language, f"{language}-{arm}", reasoning_condition=arm)
            for language in ("en", "es") for arm in arms
        ])
        app = self._read([str(self.study)], {"axis": "reasoning"})
        self.assertEqual(self._headings(app), ["Reasoning on", "Reasoning deliberate"])
        app.segmented_control(key="axis").set_value("language")
        self._run_reader(app)
        app.segmented_control(key="reasoning").set_value("off")
        self._run_reader(app)
        app.segmented_control(key="axis").set_value("reasoning")
        self._run_reader(app)
        self.assertEqual(app.segmented_control(key="reasoning").value, "off")
        self.assertEqual(app.selectbox(key="vs-reasoning").value, "on")
        self.assertEqual(self._headings(app), ["Reasoning off", "Reasoning on"])
        linked = self._read([str(self.study)], {"axis": "reasoning", "reasoning": "off", "vs-reasoning": "deliberate"})
        self.assertEqual(self._headings(linked), ["Reasoning off", "Reasoning deliberate"])
        linked.segmented_control(key="axis").set_value("language")
        self._run_reader(linked)
        linked.segmented_control(key="axis").set_value("reasoning")
        self._run_reader(linked)
        self.assertEqual(self._headings(linked), ["Reasoning off", "Reasoning on"])
        fixed = self._read([str(self.study)], {"axis": "language", "lang": "es"})
        fixed.segmented_control(key="axis").set_value("reasoning")
        self._run_reader(fixed)
        self.assertEqual(fixed.segmented_control(key="lang").value, "en")

    def test_single_valued_axes_show_one_answer(self):
        write_pair(self.study, "study-single", [self._question_cell("en", "only", answer="The only answer.")])
        app = self._read([str(self.study)])
        self.assertFalse(app.segmented_control)
        self.assertEqual(self._headings(app), ["English"])
        self.assertIn("The only answer.", [item.value for item in app.markdown])
        notes = self._secondary_notes(app)
        self.assertIn("Nothing to compare: this question has one value on every axis.", notes)
        self.assertFalse(any("No comparison" in note for note in notes))

    def test_study_exclusions_are_visible_only_when_present(self):
        row = self._question_cell("en", "excluded", status="skipped", answer=None, attempt_count=0)
        write_pair(self.study, "study-excluded", [row])
        app = self._read([str(self.study)])
        self.assertIn("1 skipped by study", self._count_line(app))
        self.assertIn("**:gray[–] Skipped by study**", [item.value for item in app.markdown])
        self.assertIn("Attempts · 0", [item.value for item in app.text])

    def test_first_admission_sets_question_language_and_route_defaults(self):
        write_pair(self.study, "study-questions", [
            self._question_cell("en", "other", narrative="a later question", planned_order=4),
            self._question_cell("en", "english", requested_model="z/model", planned_order=2),
            self._question_cell("es", "alternate", requested_model="a/model", planned_order=3),
            self._question_cell("es", "spanish", requested_model="z/model", planned_order=1,
                                status="unsupported", answer=None),
        ])
        app = self._read([str(self.study)])
        self.assertTrue(app.selectbox(key="question").value.startswith("study-topic"))
        self.assertEqual(app.selectbox(key="model").value, "openrouter:z/model@sample/fp8")
        self.assertEqual(self._headings(app), ["Spanish", "English"])
        self.assertTrue(any(item.value == "**:gray[–] Not sent · unsupported**" for item in app.markdown))

    def test_deep_link_overrides_defaults_and_invalid_values_fall_back(self):
        from vectorprobe.app.coordinates import study_questions
        from vectorprobe.app.data import load_study

        rows = [self._question_cell("en", "different", narrative="first question", planned_order=1),
                self._question_cell("en", "default", requested_model="z/model", planned_order=2),
                self._question_cell("fr", "third", requested_model="m/model", planned_order=3)]
        for order, model in enumerate(("a/model", "z/model"), 4):
            rows.append(self._question_cell("es", model, requested_model=model, planned_order=order,
                                            search_requested=False, reasoning_condition="off", repetition_index=3,
                                            answer=f"Linked answer from {model}."))
        write_pair(self.study, "study-link", rows)
        question = study_questions(load_study(self.study))[1].label()
        link = {"question": question, "axis": "model", "model": "openrouter:a/model@sample/fp8",
                "vs": "openrouter:z/model@sample/fp8", "lang": "es", "search": "off", "reasoning": "off", "rep": "3"}
        app = self._read([str(self.study)], link)
        self.assertEqual(self._headings(app), ["a/model", "z/model"])
        self.assertEqual(app.pills(key="rep").value, [3])
        self.assertEqual([item.value for item in app.markdown if item.value.startswith("Linked answer")],
                         ["Linked answer from a/model.", "Linked answer from z/model."])

        invalid = dict.fromkeys(("axis", "model", "lang", "vs-lang", "search", "reasoning", "rep"), "invalid")
        fallback = self._read([str(self.study)], invalid | {"question": question})
        self.assertEqual(fallback.segmented_control(key="axis").value, "language")
        self.assertEqual(fallback.selectbox(key="model").value, "openrouter:z/model@sample/fp8")
        self.assertEqual(fallback.segmented_control(key="search").value, "on")
        self.assertEqual(fallback.segmented_control(key="reasoning").value, "on")
        self.assertEqual(fallback.pills(key="rep").value, [1])
        self.assertEqual(self._headings(fallback), ["English", "fr"])

    def test_saved_question_link_accepts_the_previous_label_order(self):
        write_pair(self.study, "study-saved-link", [
            self._question_cell("en", "initial", narrative="First question", planned_order=1,
                                answer="An unrelated answer."),
            self._question_cell("es", "target-es", narrative="Target question", planned_order=2,
                                answer="The saved Spanish answer.", repetition_index=2),
            self._question_cell("en", "target-en", narrative="Target question", planned_order=3,
                                answer="The saved English answer.", repetition_index=2),
        ])
        saved = "Target question · EN question-en / ES question-es"
        current = "Target question · ES question-es / EN question-en"
        app = self._read([str(self.study)], {"question": saved, "axis": "language", "rep": "2"})
        for _ in range(2):
            self.assertEqual(app.selectbox(key="question").value, current)
            self.assertEqual(self._headings(app), ["Spanish", "English"])
            self.assertEqual(app.pills(key="rep").value, [2])
            self.assertEqual([item.value for item in app.markdown if item.value.startswith("The saved")],
                             ["The saved Spanish answer.", "The saved English answer."])
            self._run_reader(app)

    def test_coverage_uses_only_observed_search_values(self):
        from streamlit.testing.v1 import AppTest

        write_pair(self.study, "study-conditions", [
            self._question_cell(language, f"{language}-{arm}", search_requested=False, reasoning_condition=arm)
            for language in ("es", "en") for arm in ("on", "off")
        ])
        app = AppTest.from_string(f"""
from pathlib import Path
from vectorprobe.app.data import load_study
from vectorprobe.app.views.coverage import show
show(load_study(Path({str(self.study)!r})), lambda link: None, True)
""")
        with sitecustomize.loopback_tcp():
            app.run()
        self.assertFalse(app.exception)
        self.assertEqual(list(app.dataframe[0].value.columns[2:]), ["ES −/+", "ES −/−", "EN −/+", "EN −/−"])

    @skipUnless(os.environ.get("VECTORPROBE_READER_REFERENCE_STUDY"), "requires the reference study export folder")
    def test_reference_study_counts_and_ledger(self):
        from streamlit.testing.v1 import AppTest
        path = os.environ["VECTORPROBE_READER_REFERENCE_STUDY"]
        expected = ("648 cells · 416 answered · 5 incomplete · 17 errors · 48 not sent (unverified)"
                    " · 162 not sent (unsupported) · 86 other takes")
        read = self._read([path])
        self.assertEqual(self._count_line(read), expected)
        self.assertEqual(self._headings(read), ["English", "Spanish"])
        self.assertIn(":small[Language]", [item.value for item in read.markdown])
        self.assertEqual(read.selectbox(key="model").value, "anthropic:claude-haiku-5-5")
        self.assertEqual(read.segmented_control(key="search").value, "off")
        self.assertEqual(read.segmented_control(key="reasoning").value, "off")
        self.assertEqual(read.pills(key="rep").value, [1])
        coverage = AppTest.from_string(f"""
from pathlib import Path
from vectorprobe.app.data import load_study
from vectorprobe.app.views.coverage import show
show(load_study(Path({path!r})), lambda link: None, True)
""")
        with sitecustomize.loopback_tcp():
            coverage.run()
        self.assertFalse(coverage.exception)
        self.assertEqual(self._count_line(coverage), expected)
        ledger = coverage.dataframe[0].value
        self.assertEqual(ledger.shape, (27, 14))
        self.assertEqual(ledger["Precision"].eq("unknown").sum(), 10)
        self.assertEqual(ledger["Precision"].eq("").sum(), 13)
        self.assertEqual(ledger.loc[ledger["Model / route"].str.endswith("@ baseten/fp32"), "Precision"].tolist(),
                         ["fp32"])
        glyphs = "●◐✕?–"
        present = 0
        for column in ledger.columns[2:]:
            for value in ledger[column]:
                present += sum(char in glyphs for char in value)
                self.assertEqual(sum(char in glyphs + "·" for char in value), 3)
        self.assertEqual(present, 648)
