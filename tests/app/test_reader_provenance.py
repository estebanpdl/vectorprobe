"""Exercise question sources through the reader's exported-study entry point."""

from hashlib import sha256
import re
from importlib.util import find_spec
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
from unittest.mock import patch

from tests.network_guard import sitecustomize
from tests.support.reader import APP
from .provenance_fixtures import (
    ATTRIBUTION, CLAIM, DRAFTER, ORIGINAL, OTHER, PASSAGE, SOURCE_URL, SURFACE, UNKNOWN, build_studies,
)


LEAD = "**Same model as the question's drafter**"
CUE = "drafted from garden.test"
NOT_COMPARED = "Drafting model · not compared. Vectorprobe doesn't compare a display label with the drafting model."


def _markdown(block):
    return "\n".join(item.value for item in block.markdown).replace("\u00a0", " ")


def _literal_text(markdown):
    return re.sub(r"(\x60+) (.*?) \1", r"\2", markdown).replace("&#32;", "")


def _source_cards(app):
    return [card for card in app.expander if card.label.startswith("Question source")]


@skipUnless(find_spec("streamlit"), "requires the app extra")
class ReaderProvenanceTests(TestCase):
    @classmethod
    def setUpClass(cls):
        folder = TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        cls.root = Path(folder.name)
        cls.edited, cls.unchanged = build_studies(cls.root)

    def _run(self, app, study):
        with sitecustomize.loopback_tcp(), patch.object(
            sys, "argv", [str(APP / "reader.py"), str(self.root / study)],
        ):
            app.run()
        self.assertFalse(app.exception)
        return app

    def _read(self, study="mixed", **params):
        from streamlit.testing.v1 import AppTest

        app = AppTest.from_file(str(APP / "reader.py"))
        app.query_params.update(params)
        return self._run(app, study)

    def _drafted(self, query_id=None, **params):
        return self._read(question=f"neutral · EN {query_id or self.edited}", **params)

    def test_model_flags_preserve_each_recorded_value(self):
        for model, reported in ((OTHER, "differs"), (UNKNOWN, "unknown")):
            with self.subTest(model=model):
                app = self._drafted(axis="model", model=f"openai:{DRAFTER}", vs=f"openai:{model}")
                lines = [item.value for item in app.markdown if "requested model " in item.value.lower()]
                self.assertEqual(lines, [
                    f"{LEAD}  \nRequested model matches · returned model matches",
                    f":small[:gray[Drafting model · requested model differs · returned model {reported}]]",
                ])
                self.assertEqual(_markdown(app).count(CUE), 1)

    def test_cue_falls_back_for_unparseable_or_conflicting_hosts(self):
        from vectorprobe.app.coordinates import Query, Question
        from vectorprobe.app.data import Coordinate, StudyData, Take
        from vectorprobe.app.question_source import panel_source_cues

        query = Query("en", self.edited)
        key = Coordinate(query.query_id, query.language, "openai", DRAFTER, None, False, "default", 1, "neutral")
        question = Question(None, "neutral", {query: "Fixture prompt"}, (key,))
        row = {"query_id": query.query_id, "language": query.language, "query_provenance_id": "present"}
        for sources in (("https://[invalid", None), ("https://first.test/page", "https://second.test/page")):
            with self.subTest(sources=sources):
                takes = tuple(Take("fixture", row | {"draft_source_url": url}) for url in sources)
                study = StudyData("fixture", ("fixture",), {key: takes}, {})
                self.assertEqual(panel_source_cues(study, question), {query: " · drafted from a source"})

    def test_gap_uses_the_known_requested_model(self):
        app = self._read("pending", question=f"neutral · EN {self.edited}")
        markdown = _markdown(app)
        line = f"{LEAD}  \nRequested model matches · returned model unknown"
        self.assertLess(markdown.index(line), markdown.index("**○ Other outcome · pending**"))
        self.assertEqual(len(_source_cards(app)), 1)

    def test_source_renders_literal_content_and_full_identifiers(self):
        app = self._drafted(axis="model", vs=f"openai:{OTHER}")
        first, second = _source_cards(app)
        self.assertEqual(first.label, "Question source · garden.test")
        self.assertFalse(first.proto.expanded)
        self.assertEqual(first.text[0].value, SOURCE_URL)
        identifiers = first.text[1].value.splitlines()
        key = self.edited.removeprefix("q-")
        expected = {
            "Provenance ID": key, "Snapshot ID": "2" * 64, "Template SHA-256": "3" * 64,
            "Output schema SHA-256": "4" * 64, "Drafted wording SHA-256": sha256(ORIGINAL.encode()).hexdigest(),
            "Drafting job": "8" * 64, "Receipt SHA-256": "6" * 64,
        }
        self.assertEqual(identifiers, [f"{label} · {value}" for label, value in expected.items()])
        self.assertEqual(second.text[1].value, first.text[1].value)
        values = [item.value for item in first.markdown]
        self.assertEqual(values[:2], ["Source page", "Passage"])
        self.assertEqual(
            [_literal_text(line.removeprefix("> ").removesuffix("  ")) for line in values[2].splitlines()],
            PASSAGE.splitlines(),
        )
        self.assertTrue(all(line.startswith("> ") for line in values[2].splitlines()))
        self.assertEqual(values[3], "Claim")
        self.assertEqual(_literal_text(values[4]), f"{CLAIM} · attributed to {ATTRIBUTION}")
        self.assertEqual(values[5], "Drafted wording · edited before the study")
        self.assertEqual(_literal_text(values[6].replace("  \n", "\n")), ORIGINAL)
        self.assertIn(f"openai / {DRAFTER} · drafted 2025-04-03 14:12:11.123456 UTC · template 1.0.0 · output schema 1",
                      values[7])
        for item in first.markdown:
            self.assertFalse(item.proto.allow_html)
        for value in (values[2], values[4], values[6]):
            literal_spans_removed = re.sub(r"(\x60+) .*? \1", "", value)
            for marker in ("<b>", "[a](", "https://"):
                self.assertNotIn(marker, literal_spans_removed)

    def test_unchanged_wording_and_absent_attribution(self):
        app = self._drafted(self.unchanged)
        for source in _source_cards(app):
            markdown = _markdown(source)
            self.assertIn("The study uses the drafted wording unchanged.", markdown)
            self.assertNotIn("Drafted wording · edited", markdown)
            self.assertNotIn("attributed to", markdown)

    def test_manual_label_equal_to_drafter_stays_uncompared(self):
        app = self._drafted(axis="manual", model=f"openai:{DRAFTER}")
        api, manual = _source_cards(app)
        markdown = _markdown(app)
        self.assertIn(f"{DRAFTER} · UI search off", markdown)
        self.assertIn("An observation from the browser.", markdown)
        self.assertEqual(markdown.lower().count("requested model "), 1)
        self.assertNotIn(NOT_COMPARED, _markdown(api))
        self.assertIn(NOT_COMPARED, _markdown(manual))
        self.assertEqual(manual.text[0].value, SOURCE_URL)
        self.assertEqual(manual.text[1].value, api.text[1].value)

        manual_only = self._read("manual-only", question=f"neutral · EN {self.edited}")
        self.assertIn(CUE, _markdown(manual_only))
        self.assertNotIn("requested model ", _markdown(manual_only).lower())
        source, = _source_cards(manual_only)
        self.assertIn(NOT_COMPARED, _markdown(source))

    def test_handwritten_question_and_legacy_study_have_no_provenance_elements(self):
        for study in ("mixed", "legacy"):
            with self.subTest(study=study):
                app = self._read(study, question="EN handwritten")
                markdown = _markdown(app)
                self.assertIn("Who watered the plants?", markdown)
                self.assertNotIn("drafted from", markdown)
                self.assertNotIn("requested model ", markdown.lower())
                self.assertEqual(_source_cards(app), [])

    def test_counts_coverage_and_sources_keep_their_existing_copy(self):
        app = self._drafted()
        expected = "API · 9 cells · 9 answered · 0 incomplete · 0 errors · 0 not sent (unverified) · 0 not sent (unsupported) · 0 other takes"
        for page in ("coverage", "sources"):
            with self.subTest(page=page):
                app._page_hash = next(
                    key for key, registered in app._registered_pages.items() if registered.get("url_pathname") == page
                )
                self._run(app, "mixed")
                app.selectbox(key=f"{page}-question").set_value(f"neutral · EN {self.edited}")
                self._run(app, "mixed")
                markdown = _markdown(app)
                self.assertIn(expected, markdown)
                self.assertIn("Manual · 1 current observations · 1 surfaces", markdown)
                self.assertIn(f"**English** · {self.edited}", markdown)
                self.assertNotIn("drafted from", markdown)
                self.assertNotIn("requested model ", markdown.lower())
                self.assertEqual(_source_cards(app), [])
                if page == "coverage":
                    self.assertIn(f"**EN {self.edited}**", markdown)
                    self.assertEqual(app.button(key=f"manual-coverage-{SURFACE}-en-{self.edited}").label, "observed")
                else:
                    self.assertIn("In this selection · 3 source rows · 3 cited", markdown)
