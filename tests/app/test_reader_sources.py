from importlib.util import find_spec
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
from unittest.mock import patch

import pyarrow as pa

from tests.network_guard import sitecustomize
from tests.support.reader import APP, SOURCE_SCHEMA, cell, source, write_pair


SOURCE_FIELDS = SOURCE_SCHEMA.append(pa.field("domain", pa.string())).append(pa.field("title", pa.string()))
DOMAIN = "Shared.Example"
UNTRUSTED_TITLE = "[x](http://example.org/link) https://example.org/bare"


def _question_cell(language, job, order, **changes):
    defaults = dict(
        query_id=f"question-{language}", language=language, narrative="Evidence question",
        prompt=f"Fixture question in {language}.", planned_order=order, search_requested=False,
        reasoning_condition="off",
    )
    return cell(job=job, **(defaults | changes))


def _source(row, rank, kind, domain=DOMAIN, title=None):
    return source(row, rank) | {"kind": kind, "domain": domain, "title": title}


@skipUnless(find_spec("streamlit"), "requires the app extra")
class ReaderSourcesTests(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.study = Path(folder.name)

    def _write(self, name, rows, sources=()):
        with patch("tests.support.reader.SOURCE_SCHEMA", SOURCE_FIELDS):
            write_pair(self.study, name, rows, sources)

    def _fixture(self):
        es = _question_cell("es", "spanish", 10, source_count=3)
        fr = _question_cell("fr", "french", 11, search_requested=True, reasoning_condition="on",
                            requested_model="other/model", source_count=1)
        en = _question_cell("en", "english", 12, hour=2, repetition_index=3,
                            source_count=3, answer="The selected source's answer.")
        earlier = dict(en, attempt_id="earlier", job_id="earlier", ended_at=en["scheduled_at"], source_count=1,
                       answer="An earlier take for this cell.")
        other_question = _question_cell("en", "earliest", 1, narrative="First question", source_count=1)
        self._write("study-fixture", [en, fr, es, earlier, other_question], [
            _source(en, 2, "cited", title=UNTRUSTED_TITLE),
            _source(en, 1, "search_result"),
            _source(en, 3, "media", "beta.example"),
            _source(fr, 1, "media"),
            _source(es, 3, "search_result", "alpha.example"),
            _source(es, 2, "search_result"),
            _source(es, 1, "media"),
            _source(earlier, 1, "cited", "earlier.example"),
            _source(other_question, 1, "cited", "other-question.example"),
        ])

    def _run(self, app, selections=None):
        with sitecustomize.loopback_tcp(), patch.object(sys, "argv", [str(APP / "reader.py"), str(self.study)]):
            if selections:
                # AppTest exposes table values but no row-selection action. Send the widget payload it receives.
                state = app._tree.get_widget_states()
                for table, row in selections.items():
                    widget = state.widgets.add()
                    widget.id = app.dataframe[table].proto.id
                    widget.string_value = json.dumps({"selection": {"rows": [row]}})
                app._run(widget_state=state)
            else:
                app.run()
        self.assertFalse(app.exception)
        return app

    def _sources(self, second_question=False, *, app=None):
        from streamlit.testing.v1 import AppTest

        if app is None:
            app = self._run(AppTest.from_file(str(APP / "reader.py")))
        # AppTest's file-based switch_page does not resolve callable navigation pages.
        app._page_hash = next(key for key, page in app._registered_pages.items() if page["url_pathname"] == "sources")
        self._run(app)
        app._page_hash = ""
        self.assertEqual(app.title[0].value, "Sources")
        if second_question:
            picker = app.selectbox(key="sources-question")
            picker.set_value(picker.options[1])
            self._run(app)
        return app

    def _counts(self, app):
        return next(item.value.replace("\u00a0", " ") for item in app.markdown
                    if item.value.startswith("In\u00a0this\u00a0selection"))

    def test_three_languages_count_the_strongest_kind_and_keep_study_order(self):
        self._fixture()
        app = self._sources(second_question=True)
        self.assertEqual(app.segmented_control(key="sources-language-1").options, ["All", "Spanish", "fr", "English"])
        self.assertEqual(app.segmented_control(key="sources-search-1").options, ["All", "off", "on"])
        self.assertEqual(app.pills(key="sources-evidence-1").options, ["Cited", "Returned", "Media"])
        self.assertEqual(self._counts(app),
                         "In this selection · 7 source rows · 1 cited · 3 returned · 3 media · 3 cells · 3 domains")
        ledger = app.dataframe[0].value
        self.assertEqual(list(ledger.columns), ["Domain", "Cells", "● Cited", "○ Returned", "▧ Media",
                                               "ES", "FR", "EN", "Routes"])
        self.assertEqual(list(ledger["Domain"]), [DOMAIN, "alpha.example", "beta.example"])
        self.assertEqual(list(ledger.iloc[0, 1:]), [3, 1, 1, 1, 1, 1, 1, 2])
        self.assertEqual(ledger[["● Cited", "○ Returned", "▧ Media"]].sum(axis=1).tolist(),
                         ledger["Cells"].tolist())
        notes = [item.value for item in app.markdown]
        self.assertIn(":small[:gray[Select a domain to see where it appears.]]", notes)
        self.assertEqual(sum("Gemini grounding URLs are redirects." in note for note in notes), 1)

        app.sidebar.toggle[0].set_value(False)
        self._run(app)
        self.assertEqual(self._counts(app),
                         "In this selection · 7 source rows · 1 cited · 3 returned · 3 media · 3 cells · 3 domains")
        app.segmented_control(key="sources-search-1").set_value(1)
        self._run(app)
        self.assertEqual(self._counts(app),
                         "In this selection · 6 source rows · 1 cited · 3 returned · 2 media · 2 cells · 3 domains")
        app.text_input(key="sources-find-1").set_value("sHaReD")
        self._run(app)
        self.assertEqual(app.dataframe[0].value["Domain"].tolist(), [DOMAIN])
        app.text_input(key="sources-find-1").set_value("absent")
        self._run(app)
        self.assertEqual(app.info[0].value, "No domain contains “absent”.")
        self.assertIn("0 source rows · 0 cited · 0 returned · 0 media · 0 cells · 0 domains", self._counts(app))

    def test_one_language_is_static_and_only_present_kinds_are_offered(self):
        spanish = _question_cell("es", "spanish", 1, source_count=1)
        self._write("study-single", [spanish], [_source(spanish, 1, "media")])
        app = self._sources()
        self.assertFalse(app.segmented_control)
        self.assertIn(":small[Language · Spanish]", [item.value for item in app.markdown])
        self.assertEqual(app.pills(key="sources-evidence-0").options, ["Media"])
        self.assertEqual(list(app.dataframe[0].value.columns),
                         ["Domain", "Cells", "● Cited", "○ Returned", "▧ Media", "Routes"])
        app.pills(key="sources-evidence-0").set_value([])
        self._run(app)
        self.assertEqual(app.info[0].value, "No source rows in this selection.")
        self.assertIn("0 source rows", self._counts(app))

    def test_more_than_four_languages_use_a_multiselect(self):
        languages = ("es", "fr", "en", "uk", "de")
        rows = [_question_cell(language, language, order, source_count=1) for order, language in enumerate(languages)]
        self._write("study-languages", rows, [_source(row, 1, "cited") for row in rows])
        app = self._sources()
        app.multiselect(key="sources-language-0").set_value(["de", "es"])
        self._run(app)
        self.assertEqual(list(app.dataframe[0].value.columns[5:-1]), ["ES", "DE"])
        self.assertEqual(self._counts(app),
                         "In this selection · 2 source rows · 2 cited · 0 returned · 0 media · 2 cells · 1 domain")

    def test_domain_matrix_rows_and_link_to_read(self):
        from streamlit.testing.v1 import AppTest

        self._fixture()
        app = AppTest.from_file(str(APP / "reader.py"))
        app.query_params.update(question="Evidence question · ES question-es / FR question-fr / EN question-en",
                                lang="en", rep="3")
        self._run(app)
        take = next(widget for widget in app.pills if widget.label == "Take")
        take.set_value(1)
        self._run(app)
        self.assertIn("An earlier take for this cell.", [item.value for item in app.markdown])

        self._sources(second_question=True, app=app)
        self._run(app, {0: 0})
        self.assertEqual(app.main.header[0].value, DOMAIN)
        matrix = app.dataframe[1].value.set_index("Model / route")
        self.assertEqual(list(matrix.index), ["other/model @ sample/fp8", "sample/model @ sample/fp8"])
        self.assertEqual(matrix.loc["sample/model @ sample/fp8", ["ES −/−", "FR −/−", "EN −/−"]].tolist(),
                         ["○·", "··", "·●"])
        self.assertEqual(matrix.loc["other/model @ sample/fp8", "FR +/+"], "▧·")
        rows = app.dataframe[2].value
        self.assertEqual(list(rows["Language"]), ["Spanish", "Spanish", "fr", "English", "English"])
        self.assertEqual(list(rows["Rank"]), [1, 2, 1, 1, 2])
        self.assertEqual(list(rows["Evidence"]), ["▧ Media", "○ Returned", "▧ Media", "○ Returned", "● Cited"])
        self.assertEqual(list(rows["Title"]), ["", "", "", "", UNTRUSTED_TITLE])
        self.assertEqual(rows.iloc[4]["URL"], "https://example.org/2")
        columns = json.loads(app.dataframe[2].proto.columns)
        self.assertEqual(columns["Title"]["type_config"]["type"], "text")
        self.assertEqual(columns["URL"]["type_config"]["type"], "text")
        self.assertTrue(app.button(key="sources-open-read").disabled)

        self._run(app, {0: 0, 2: 4})
        self.assertFalse(app.button(key="sources-open-read").disabled)
        app.button(key="sources-open-read").click()
        self._run(app, {0: 0, 2: 4})
        self.assertEqual(app.title[0].value, "Read")
        self.assertEqual(app.segmented_control(key="axis").value, "language")
        self.assertEqual(app.segmented_control(key="lang").value, "en")
        self.assertEqual(app.pills(key="rep").value, [3])
        self.assertIn("The selected source's answer.", [item.value for item in app.markdown])

    def test_selected_source_details_show_the_full_title_and_url_as_text(self):
        self._fixture()
        app = self._sources(second_question=True)
        self._run(app, {0: 0})
        self.assertFalse(app.main.text)

        self._run(app, {0: 0, 2: 4})
        self.assertEqual([item.value for item in app.main.text],
                         [f"Title · {UNTRUSTED_TITLE}\nURL · https://example.org/2"])

    def test_filters_invalidate_positional_domain_and_source_selections(self):
        self._fixture()
        app = self._sources(second_question=True)
        self._run(app, {0: 0})
        self._run(app, {0: 0, 2: 4})
        self.assertFalse(app.button(key="sources-open-read").disabled)
        app.pills(key="sources-evidence-1").set_value(["cited", "search_result"])
        self._run(app)
        self.assertTrue(any("Select a domain to see where it appears." in item.value for item in app.markdown))
        self._run(app, {0: 0})
        self.assertTrue(app.button(key="sources-open-read").disabled)
        self.assertEqual(app.dataframe[2].value["Evidence"].tolist(), ["○ Returned", "○ Returned", "● Cited"])

    def test_no_source_exports_keep_the_question_filters_and_zero_counts(self):
        only = _question_cell("en", "only", 1)
        self._write("study-without-sources", [only])
        app = self._sources()
        self.assertTrue(app.text_input(key="sources-find-0"))
        self.assertEqual(app.info[0].value, "No source rows in this selection.")
        self.assertEqual(self._counts(app),
                         "In this selection · 0 source rows · 0 cited · 0 returned · 0 media · 0 cells · 0 domains")
        self.assertFalse(app.dataframe)

    def test_rows_without_an_exported_domain_do_not_invent_one(self):
        only = _question_cell("en", "only", 1, source_count=2)
        self._write("study-optional-domain", [only], [
            _source(only, 1, "cited", None), _source(only, 2, "unknown", "unclassified.example"),
        ])
        app = self._sources()
        self.assertEqual(app.pills(key="sources-evidence-0").options, ["Cited"])
        self.assertEqual(app.info[0].value, "No domains were exported for these source rows.")
        self.assertEqual(self._counts(app),
                         "In this selection · 1 source row · 1 cited · 0 returned · 0 media · 1 cell · 0 domains")
        self.assertFalse(app.dataframe)
