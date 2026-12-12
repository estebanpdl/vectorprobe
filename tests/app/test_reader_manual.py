from importlib.util import find_spec
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
from unittest.mock import patch

from tests.network_guard import sitecustomize
from tests.support.reader import APP
from tests.support import BASE, ROW
from vectorprobe.manual.records import NOTICE
from vectorprobe.reporting.export_schema import EXPORT_SCHEMA_VERSION
from vectorprobe.reporting.exports import export_campaign
from .manual_fixtures import (
    MESSAGE, MODEL_LABEL, MOVED_SURFACE, NOTES, OLDER_PROMPT, SECOND_SURFACE, SURFACE, TOPIC, build_studies,
)


@skipUnless(find_spec("streamlit"), "requires the app extra")
class ReaderManualTests(TestCase):
    @classmethod
    def setUpClass(cls):
        folder = TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        cls.studies = build_studies(Path(folder.name))

    def setUp(self):
        self.study = "mixed"

    def _run(self, app):
        with sitecustomize.loopback_tcp(), patch.object(sys, "argv", [str(APP / "reader.py"), str(self.studies[self.study])]):
            app.run()
        self.assertFalse(app.exception)
        return app

    def _read(self, study="mixed", **params):
        from streamlit.testing.v1 import AppTest
        self.study = study
        app = AppTest.from_file(str(APP / "reader.py"))
        app.query_params.update(params)
        return self._run(app)

    def _page(self, app, title):
        # Callable navigation pages require the registered hash in AppTest.
        app._page_hash = next(key for key, page in app._registered_pages.items() if page.get("url_pathname") == title.lower())
        self._run(app)
        self.assertEqual(app.title[0].value, title)
        return app

    def _markdown(self, app):
        return "\n".join(element.value for element in app.markdown).replace("\u00a0", " ")

    def _revision(self, app, label):
        return next(pill for pill in app.pills if pill.label == "Revision" and any(label in opt for opt in pill.options))

    def test_manual_axis_is_offered_only_for_observed_questions(self):
        api = self._read("api-only")
        self.assertNotIn("manual", api.segmented_control(key="axis").options)
        self.assertNotIn("Manual ·", self._markdown(api))
        self.assertIn("Answer words", self._markdown(api))

        mixed = self._read()
        self.assertIn("manual", mixed.segmented_control(key="axis").options)
        for query in ("EN q3", "EN q4"):
            with self.subTest(query=query):
                question = mixed.selectbox(key="question")
                question.set_value(query)
                self._run(mixed)
                self.assertFalse(any(control.label == "Compare" for control in mixed.segmented_control))

    def test_planned_surface_opens_in_coverage_before_the_first_import(self):
        with TemporaryDirectory() as temporary:
            folder = Path(temporary)
            (folder / "study.toml").write_text(BASE + ROW + '\n[gui]\nsurfaces=["browser"]\n', encoding="utf-8")
            (folder / "exports").mkdir()
            export_campaign(folder, folder / "exports" / "plan.parquet")
            with patch.dict(self.studies, planned=folder):
                app = self._read("planned")
                self.assertIn("0 current observations", self._markdown(app))
                self._page(app, "Coverage")
                self.assertIn("not observed", app.button(key="manual-coverage-browser-en-q1").label)

    def test_api_and_manual_controls_and_repetitions_are_independent(self):
        app = self._read(axis="manual")
        self.assertEqual(app.selectbox(key="surface").value, SURFACE)
        self.assertEqual(app.pills(key="rep").label, "API repetitions")
        self.assertEqual(app.pills(key="mrep").label, "Manual repetitions")
        self.assertIn("Saved API answer for the leaf question.", self._markdown(app))
        self.assertIn("Observer outcome · Answer", self._markdown(app))

        app.segmented_control(key="ui-search").set_value("off")
        self._run(app)
        self.assertEqual(app.segmented_control(key="search").value, "on")
        self.assertEqual(app.pills(key="rep").value, [1])
        self.assertEqual(app.pills(key="mrep").value, [2])
        self.assertIn("Observer outcome · Refusal", self._markdown(app))
        self.assertIn("Model label not shown", self._markdown(app))
        self.assertIn("**Refusal (observer)**", self._markdown(app))
        self.assertEqual(app.code[0].value, "  Browser refused.  ")

        app.segmented_control(key="search").set_value("off")
        self._run(app)
        self.assertIn("API search-off answer.", self._markdown(app))
        self.assertEqual(app.segmented_control(key="ui-search").value, "off")
        self.assertEqual(app.pills(key="mrep").value, [2])
        self.assertIn("Observer outcome · Refusal", self._markdown(app))
        self.assertNotIn(NOTICE, self._markdown(app))

        app.segmented_control(key="ui-reasoning").set_value("off")
        self._run(app)
        self.assertIn("No manual observation matches these UI filters.", [message.value for message in app.info])
        self.assertIn("API search-off answer.", self._markdown(app))

    def test_card_fields_and_literal_text(self):
        app = self._read(axis="manual")
        markdown = self._markdown(app)
        self.assertNotIn("Answer words", markdown)
        self.assertFalse(any("Cited domains" in item.label for item in app.expander))
        self.assertIn("API · 6 cells", markdown)
        self.assertIn("Manual · 4 current observations · 3 surfaces · 2 earlier revisions", markdown)
        self.assertIn(f"Schemas 7, {EXPORT_SCHEMA_VERSION}", markdown)
        self.assertIn("Planned search off · Planned reasoning on", markdown)
        self.assertEqual(markdown.count(NOTICE), 1)
        self.assertIn(MODEL_LABEL.replace("<", r"\<").replace(">", r"\>"), markdown)
        self.assertIn("UI search on · UI reasoning unknown", markdown)
        self.assertIn("New chat on · Temporary chat off · Memory unknown · Custom instructions off", markdown)
        answer = next(item for item in app.markdown if "=Collected answer." in item.value)
        self.assertFalse(answer.proto.allow_html)
        self.assertIn(r"\<b>x", answer.value)
        self.assertIn("`https://example.test/a`", answer.value)
        self.assertNotIn("[a](", answer.value)
        self.assertEqual([code.value for code in app.code], [MESSAGE, NOTES])
        sources = next(item for item in app.expander if item.label == "Sources as shown · 2")
        self.assertEqual(sources.text[0].value,
                         "1 ·  <b>x</b>  · https://example.test/a · citation\n2 · Only a source label")
        self.assertIn("Labels and kinds as shown in the browser.", self._markdown(sources))
        self.assertIn("Evidence · 2 files", markdown)
        texts = "\n".join(item.value for item in app.text)
        for line in (
            "panel.png · available", "ev/expired-panel.png · unavailable", "Observed · 2025-04-05 15:20:30 UTC · entered with offset -05:00",
            "Observer · observer-example", "Plan Research · Signed in yes · UI language en · Coarse location Region example · VPN off",
            "Revision 2 of 2", "Observation ID · ", "Revision ID · ", "Imported · ", " · csv",
            "Source row · ", " · SHA-256 ", "Stored path · manual/",
        ):
            self.assertIn(line, texts)

    def test_exact_hashes_and_selected_api_take_control_pairing(self):
        app = self._read(axis="manual", mrep=["1", "2", "3"], rep=["1", "2"])
        unpaired, = [item for item in app.expander if item.label.startswith("Not paired")]
        self.assertEqual(unpaired.label, "Not paired · 1 observation recorded with a different prompt text")
        self.assertIn(OLDER_PROMPT, self._markdown(unpaired))
        self.assertIn("Observation from the older prompt.", self._markdown(unpaired))
        self.assertIn("Second API repetition.", self._markdown(app))
        self.assertNotIn("Answer words", self._markdown(app))
        self.assertFalse(any(item.label.startswith("Cited domains") for item in app.expander))

        app = self._read(axis="manual")
        take = next(pill for pill in app.pills if pill.label == "Take")
        take.set_value(1)
        self._run(app)
        markdown = self._markdown(app)
        self.assertIn("API answer to the older prompt.", markdown)
        self.assertIn("No paired manual observation for this prompt.", markdown)
        unpaired = next(item for item in app.expander if item.label.startswith("Not paired"))
        self.assertIn("=Collected answer.", self._markdown(unpaired))
        self.assertNotIn(NOTICE, markdown)

    def test_revision_audit_uses_selected_fields_and_handles_a_moved_coordinate(self):
        from vectorprobe.app.data import load_study

        study = load_study(self.studies["mixed"])
        app = self._read(axis="manual", mrep=["1", "2"])
        picker = self._revision(app, "Rev 1 · superseded")
        self.assertIn("Rev 2 · current", picker.options)
        first, = (take for take in study.manual.current.values() if take.cell["model_label"] == MODEL_LABEL)
        first_history = study.manual.history[first.cell["observation_id"]]
        app.pills(key=f"manual-revision-{first.cell['observation_id']}").set_value(
            first_history[1].cell["observation_revision_id"],
        )
        self._run(app)
        self.assertIn("Superseded by revision 2. Shown for audit.", self._markdown(app))
        self.assertIn("Earlier answer.", self._markdown(app))
        self.assertIn("1 · Earlier source", [item.value for item in app.text])
        self.assertNotIn(MESSAGE, [item.value for item in app.code])

        moved, = (take for take in study.manual.current.values() if take.cell["observer_outcome"] == "refusal")
        moved_history = study.manual.history[moved.cell["observation_id"]]
        picker = app.pills(key=f"manual-revision-{moved.cell['observation_id']}")
        self.assertIn(f"Rev 1 · superseded · {MOVED_SURFACE} · ES q2", picker.options)
        picker.set_value(moved_history[1].cell["observation_revision_id"])
        self._run(app)
        unpaired, = [item for item in app.expander if item.label.startswith("Not paired")]
        self.assertIn("Answer in the former location.", self._markdown(unpaired))
        self.assertIn("Superseded by revision 2. Shown for audit.", self._markdown(unpaired))

    def test_manual_only_and_archived_revision(self):
        app = self._read("manual-only", lang="en")
        self.assertEqual(app.title[0].value, "Read")
        markdown = self._markdown(app)
        self.assertIn("No API exports in this study folder.", markdown)
        self.assertIn("Observer outcome · Answer", markdown)
        self.assertNotIn("contain no cells", markdown)
        self.assertFalse(any(picker.label == "Compare" for picker in app.segmented_control))
        self.assertFalse(any(picker.key == "rep" for picker in app.pills))
        for title in ("Read", "Coverage", "Sources"):
            with self.subTest(page=title):
                if title != "Read":
                    self._page(app, title)
                markdown = self._markdown(app)
                self.assertIn("Manual · 4 current observations", markdown)
                self.assertNotIn("API ·", markdown)
                self.assertNotIn("0 cells ·", markdown)

        archived = self._read("archived", lang="en")
        markdown = self._markdown(archived)
        self.assertIn("Revision 1 of 2. The current revision isn't in these exports.", markdown)
        self.assertIn("Earlier answer.", markdown)

    def test_coverage_matches_export_and_opens_a_not_observed_coordinate(self):
        from vectorprobe.app.data import load_study

        app = self._page(self._read(), "Coverage")
        self.assertIn("Select a cell to open it in Read.", self._markdown(app))
        coverage = load_study(self.studies["mixed"]).manual.coverage
        for (surface, query, lang), status in coverage.items():
            if query not in ("q1", "q2"):
                continue
            element = app.button(key=f"manual-coverage-{surface}-{lang}-{query}")
            self.assertEqual(element.label, ":gray[not observed]" if status == "not observed" else status)
        app.sidebar.selectbox(key="coverage-language-0").set_value("es")
        self._run(app)
        self.assertFalse(any("-en-q1" in (button.key or "") for button in app.button))
        app.button(key=f"manual-coverage-{SURFACE}-es-q2").click()
        self._run(app)
        self.assertEqual(app.title[0].value, "Read")
        self.assertEqual(app.segmented_control(key="axis").value, "manual")
        self.assertEqual(app.segmented_control(key="lang").value, "es")
        self.assertEqual(app.selectbox(key="surface").value, SURFACE)
        self.assertIn("No manual observation for this prompt.", [message.value for message in app.info])
        self.assertIn(f"{SURFACE} · not observed", self._markdown(app))

    def test_declared_question_deep_link_and_manual_only_coverage(self):
        app = self._read(axis="manual", question="EN q3", lang="en", surface=SURFACE)
        self.assertIn("No manual observation for this prompt.", [message.value for message in app.info])
        self.assertFalse(any(picker.label == "Compare" for picker in app.segmented_control))
        app.sidebar.toggle[0].set_value(False)
        self._run(app)
        self.assertEqual(app.selectbox(key="surface").value, SURFACE)
        self.assertIn("No manual observation for this prompt.", [message.value for message in app.info])
        app = self._page(self._read("manual-only"), "Coverage")
        self.assertEqual([heading.value for heading in app.header if heading.value.startswith("Manual")],
                         ["Manual coverage"])
        self.assertFalse(app.dataframe)
        self.assertEqual(app.button(key=f"manual-coverage-{SECOND_SURFACE}-es-q2").label, "observed")

    def test_manually_observed_prompt_with_no_selected_api_row(self):
        app = self._read(axis="manual", lang="es", search="off", surface=SECOND_SURFACE)
        markdown = self._markdown(app)
        self.assertIn("**No export row**", markdown)
        self.assertIn("Observer outcome · No answer", markdown)
        self.assertIn("**No answer (observer)**", markdown)
        self.assertFalse(any(item.label.startswith("Not paired") for item in app.expander))

    def test_manual_only_shows_changed_prompt_with_its_repetition(self):
        app = self._read("manual-only", lang="en", surface=SURFACE, mrep=["3"])
        recorded = f"**Recorded prompt**\n\n{OLDER_PROMPT}"
        self.assertIn(recorded, self._markdown(app))
        self.assertIn("Observation from the older prompt.", self._markdown(app))

        app.pills(key="mrep").set_value([1, 3])
        self._run(app)
        markdown = [item.value for item in app.markdown]
        self.assertEqual([item for item in markdown if item.startswith("**Recorded prompt**")], [recorded])
        self.assertEqual(markdown[markdown.index("Observation from the older prompt.") - 1], recorded)
        self.assertTrue(any(item.startswith("=Collected answer.") for item in markdown))

    def test_paired_historical_api_and_manual_takes_each_show_their_prompt(self):
        app = self._read(axis="manual", lang="en", surface=SURFACE, rep=["1", "2"], mrep=["1", "3"])
        next(pill for pill in app.pills if pill.label == "Take").set_value(1)
        self._run(app)
        markdown = [item.value for item in app.markdown]
        recorded = f"**Recorded prompt**\n\n{OLDER_PROMPT}"
        self.assertEqual([item for item in markdown if item.startswith("**Recorded prompt**")], [recorded, recorded])
        for answer in ("API answer to the older prompt.", "Observation from the older prompt."):
            self.assertEqual(markdown[markdown.index(answer) - 1], recorded)
        self.assertIn("Second API repetition.", markdown)
        self.assertFalse(any(item.label.startswith("Not paired") for item in app.expander))

    def test_manual_coverage_only_question_opens_the_requested_surface(self):
        question = "EN q3"
        prompt_panel = "**English** · q3\n\nPrompt text was not exported."
        linked = self._read("manual-only", axis="manual", question=question, lang="en", surface=SURFACE)
        self.assertEqual(linked.selectbox(key="question").value, question)
        self.assertIn(prompt_panel, self._markdown(linked))
        self.assertEqual(linked.selectbox(key="surface").value, SURFACE)
        self.assertIn("No manual observation for this prompt.", [item.value for item in linked.info])

        coverage = self._page(self._read("manual-only"), "Coverage")
        coverage.selectbox(key="coverage-question").set_value(question)
        self._run(coverage)
        for surface in (SURFACE, SECOND_SURFACE, MOVED_SURFACE):
            button = coverage.button(key=f"manual-coverage-{surface}-en-q3")
            self.assertEqual(button.label, ":gray[not observed]")
        coverage.button(key=f"manual-coverage-{MOVED_SURFACE}-en-q3").click()
        self._run(coverage)
        self.assertEqual(coverage.title[0].value, "Read")
        self.assertEqual(coverage.selectbox(key="question").value, question)
        self.assertIn(prompt_panel, self._markdown(coverage))
        self.assertEqual(coverage.selectbox(key="surface").value, MOVED_SURFACE)
        self.assertIn("No manual observation for this prompt.", [item.value for item in coverage.info])

    def test_saved_api_question_link_survives_a_manual_translation(self):
        saved = f"{TOPIC} · EN q1"
        before = self._read("english-api", question=saved)
        self.assertEqual(before.selectbox(key="question").value, saved)
        after = self._read("english-mixed", question=saved)
        self.assertEqual(after.selectbox(key="question").value, f"{saved} / ES q2")
        self.assertIn("Where do leaves emerge?", self._markdown(after))

    def test_unresolved_saved_question_waits_for_selection(self):
        app = self._read("english-mixed", question=f"{TOPIC} · EN q1 / FR q5")
        picker = app.selectbox(key="question-resolve-link")
        self.assertIsNone(picker.value)
        self.assertNotIn("**Study question**", self._markdown(app))
        label = f"{TOPIC} · EN q1 / ES q2"
        picker.set_value(label)
        self._run(app)
        self.assertEqual(app.selectbox(key="question").value, label)
        self.assertIn("Where do leaves emerge?", self._markdown(app))

    def test_sparse_api_coverage_uses_only_api_queries(self):
        app = self._page(self._read("english-mixed"), "Coverage")
        app.selectbox(key="coverage-question").set_value(f"{TOPIC} · EN q1 / ES q2")
        self._run(app)
        self.assertEqual(list(app.dataframe[0].value.columns), ["Model / route", "Precision", "EN +/+"])
        spanish = f"manual-coverage-{SECOND_SURFACE}-es-q2"
        self.assertEqual(app.button(key=spanish).label, "observed")
        next(picker for picker in app.sidebar.selectbox if picker.label == "Language").set_value("es")
        self._run(app)
        self.assertFalse(app.dataframe)
        self.assertEqual(app.button(key=spanish).label, "observed")
