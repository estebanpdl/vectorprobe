from importlib.util import find_spec
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
from unittest.mock import patch

import pyarrow as pa
import pyarrow.parquet as pq

from tests.network_guard import sitecustomize
from tests.test_reader import APP, cell, source, write_pair
from vectorprobe.app.text import neutralize_markdown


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
        return cell(job=job, language=language, query_id=f"question-{language}", narrative="study-topic",
                    prompt=f"Fixture question in {language}.", **changes)

    def _read(self, args, query_params=None):
        from streamlit.testing.v1 import AppTest
        app = AppTest.from_file(str(APP / "reader.py"))
        if query_params:
            app.query_params.update(query_params)
        with sitecustomize.loopback_tcp(), patch.object(sys, "argv", [str(APP / "reader.py"), *args]):
            app.run()
        self.assertFalse(app.exception)
        return app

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

        from vectorprobe.export_schema import COLUMNS, SOURCE_COLUMNS
        from vectorprobe.exports import _arrow_schema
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
                                     source_count=2)
        failed = self._question_cell("en", "failed", hour=2, answer=None, status="received_error")
        spanish = self._question_cell("es", "spanish", answer="Spanish answer.")
        write_pair(self.study, "study-early", [first, spanish], [source(first, 17)])
        _, latest_sources = write_pair(self.study, "study-latest", [latest])
        title = "Evidence at https://example.org/1"
        pq.write_table(pa.Table.from_pylist([
            source(latest, 1) | {"domain": "example.org", "title": title},
            source(latest, 2) | {"kind": "search_result", "domain": "example.org", "title": "Returned source"},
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
        self.assertIn(f"● 1 · example.org · {title}", visible_text)
        self.assertFalse(any("Returned source" in value for value in visible_text))
        self.assertIn("2 cells · 2 answered · 0 incomplete · 0 errors", self._count_line(app))
        self.assertTrue(self._count_line(app).endswith("2 other takes"))
        self.assertEqual(app.dataframe[0].value["URL"].tolist(), ["https://example.org/1", "https://example.org/2"])

        app.session_state[f"read-take-{hash(coordinate(first))}"] = 1
        with sitecustomize.loopback_tcp(), patch.object(sys, "argv", [str(APP / "reader.py"), str(self.study)]):
            app.run()
        self.assertFalse(app.exception)
        self.assertIn("Older answer.", [item.value for item in app.markdown])
        self.assertIn("● 17 · — · —", [element.value for element in app.text])
        self.assertNotIn(f"● 1 · example.org · {title}", [element.value for element in app.text])
        self.assertEqual(app.dataframe[0].value["URL"].tolist(), ["https://example.org/17"])
        self.assertNotIn("Readable reasoning.", [item.value for item in app.markdown])

    def test_link_focuses_exact_route_and_selected_repetition(self):
        from vectorprobe.app.coordinates import cell_link
        from vectorprobe.app.data import coordinate
        main = self._question_cell("en", "main")
        gap = self._question_cell("en", "gap", requested_route="example/no-tag", repetition_index=3,
                                  listed_route_precision=None, status="unsupported", answer=None,
                                  reason="This route does not offer the assigned condition.")
        write_pair(self.study, "study-pair", [gap, main])
        link = cell_link(coordinate(gap))
        app = self._read([str(self.study)], link)
        self.assertEqual(app.selectbox(key="model").value, link["model"])
        self.assertTrue(any("precision unknown" in item.value for item in app.caption))
        self.assertTrue(any(item.value.startswith("Repetition 3") for item in app.caption))
        self.assertIn(gap["reason"], [item.value for item in app.text])

    def test_coverage_keeps_distinct_routes_severity_and_additional_takes(self):
        from streamlit.testing.v1 import AppTest
        english = self._question_cell("en", "initial", reasoning_condition="provider_default")
        spanish = self._question_cell("es", "second", status="incomplete", answer=None)
        retry = self._question_cell("en", "retry", status="received_error", answer=None)
        sibling = self._question_cell("en", "sibling", requested_route="example/no-tag",
                                      listed_route_precision=None, status="unsupported", answer=None)
        write_pair(self.study, "study-initial", [english, spanish])
        write_pair(self.study, "study-retries", [retry, sibling])
        app = AppTest.from_string(f"""
import os
from pathlib import Path
from vectorprobe.app.data import load_study
from vectorprobe.app.pages.coverage import show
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
        self.assertIn("● +1 †", frame.iloc[1]["EN +/+"])
        self.assertIn("◐", frame.iloc[1]["ES +/+"])
        self.assertIn("·", frame.iloc[1]["EN −/−"])
        self.assertIn("3 cells · 1 answered · 1 incomplete · 0 errors", self._count_line(app))
        with sitecustomize.loopback_tcp():
            app.sidebar.multiselect[0].set_value(["openrouter:sample/model@sample/fp8"]).run()
        self.assertFalse(app.exception)
        self.assertIn("3 cells · 1 answered · 1 incomplete · 0 errors", self._count_line(app))
        self.assertTrue(any("1 cell hidden by this filter" in item.value for item in app.caption))

    @skipUnless(os.environ.get("VECTORPROBE_READER_REFERENCE_STUDY"), "requires the reference study export folder")
    def test_reference_study_counts_and_ledger(self):
        from streamlit.testing.v1 import AppTest
        path = os.environ["VECTORPROBE_READER_REFERENCE_STUDY"]
        expected = ("648 cells · 416 answered · 5 incomplete · 17 errors · 48 not sent (unverified)"
                    " · 162 not sent (unsupported) · 86 other takes")
        read = self._read([path])
        self.assertEqual(self._count_line(read), expected)
        coverage = AppTest.from_string(f"""
from pathlib import Path
from vectorprobe.app.data import load_study
from vectorprobe.app.pages.coverage import show
show(load_study(Path({path!r})), lambda link: None, True)
""")
        with sitecustomize.loopback_tcp():
            coverage.run()
        self.assertFalse(coverage.exception)
        self.assertEqual(self._count_line(coverage), expected)
        ledger = coverage.dataframe[0].value
        self.assertEqual(ledger.shape, (27, 10))
        self.assertEqual(ledger["Precision"].eq("unknown").sum(), 10)
        self.assertEqual(ledger["Precision"].eq("").sum(), 13)
        self.assertEqual(ledger.loc[ledger["Model / route"].str.endswith("@ baseten/fp32"), "Precision"].tolist(),
                         ["fp32"])
        glyphs = "●◐✕?–"
        for column in ledger.columns[2:]:
            for value in ledger[column]:
                self.assertEqual(sum(char in glyphs for char in value), 3)
