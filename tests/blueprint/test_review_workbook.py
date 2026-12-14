"""Exercise spreadsheet review, selection, integrity and round-trip provenance."""

import csv
import json
from pathlib import Path
from shutil import copyfile
from unittest.mock import patch

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font

from tests.support import forbid_provider_key_reads
from tests.support.blueprint_models import DRAFT_STUDY
from vectorprobe.auth import protection
from vectorprobe.blueprint.draft_plan import propose
from vectorprobe.blueprint.draft_review import COLUMNS, MANIFEST
from vectorprobe.blueprint.draft_run import execute
from vectorprobe.blueprint.review_workbook import WORKBOOK
from vectorprobe.configuration.schema import StudyError
from vectorprobe.configuration.study import load_study
from vectorprobe.planning.planner import compile_plan
from .fixtures import PAGE
from .test_draft import DraftCase, response, sdk


class ReviewWorkbookTests(DraftCase):
    def setUp(self):
        super().setUp()
        self.selection = self.folder / "selected.xlsx"
        self.manifest = self.folder / "selected.manifest.json"
        self.study = self.folder / "study.toml"

    def publish(self, *, edit=None, empty=False):
        self.proposal = propose(self.captured(), self.settings)
        self.approve(self.proposal)

        def dispatch(req, credential, **kwargs):
            answer = json.loads(response(req, empty=empty))
            if edit:
                edit(answer["claims"][0])
            return sdk(json.dumps(answer), req)

        result = self.run_draft(self.proposal, dispatch)
        self.directory = Path(result["directory"])
        self.draft = self.directory / WORKBOOK
        return result

    def read(self, path):
        entry = f'\n[[queries.files]]\nid="selected"\npath="{path.as_posix()}"\n'
        self.study.write_text(DRAFT_STUDY + entry, "utf-8")
        with forbid_provider_key_reads():
            return load_study(self.study)

    def save(self, change):
        book = load_workbook(self.draft)
        try:
            change(book["Queries"])
            book.save(self.selection)
        finally:
            book.close()

    def test_draft_matches_csv_and_verified_source_with_manual_styles(self):
        result = self.publish()
        protection.check_private(self.draft)
        with Path(result["draft_csv"]).open(encoding="utf-8", newline="") as stream:
            csv_rows = list(csv.DictReader(stream))
        manifest = json.loads((self.directory / MANIFEST).read_bytes())
        book = load_workbook(self.draft)
        self.addCleanup(book.close)
        self.assertEqual(book.sheetnames, ["Queries", "Review guide"])
        sheet = book["Queries"]
        self.assertEqual(sheet.freeze_panes, "A2")
        self.assertEqual(sheet.max_row, len(csv_rows) + 1)
        headers = [c.value for c in sheet[1]]
        self.assertEqual(headers, [*COLUMNS, "source_passage", "claim", "attribution", "source_url", "source_title"])
        for cell, color in (("A1", "24476A"), ("B1", "116158"), ("G1", "79451F")):
            self.assertTrue(sheet[cell].font.bold)
            self.assertEqual(sheet[cell].fill.fgColor.rgb[-6:], color)
        for cells, row in zip(sheet.iter_rows(min_row=2), csv_rows, strict=True):
            self.assertTrue(all(cell.alignment.wrap_text for cell in cells))
            self.assertTrue(all(cell.hyperlink is None and cell.data_type != "f" for cell in cells))
            values = dict(zip(headers, (cell.value or "" for cell in cells), strict=True))
            facts = manifest["provenance"][row["provenance_id"]]
            self.assertEqual(values, row | dict(source_passage=facts["source_passage"], claim=facts["claim"],
                                                 attribution=facts["attribution"], source_url=PAGE,
                                                 source_title="Spring notebook"))
        self.assertIn("selected.manifest.json", book["Review guide"]["B6"].value)

    def test_selected_workbook_matches_csv_and_preserves_edited_provenance(self):
        result = self.publish()
        for path in (self.draft, self.folder / "review.DRAFT.XLSX"):
            with self.assertRaisesRegex(StudyError, "review the draft"):
                self.read(path)
        copyfile(self.draft, self.selection)
        with self.assertRaisesRegex(StudyError, "selected.manifest.json"):
            self.read(self.selection)
        copyfile(result["manifest"], self.manifest)
        csv_path = self.selection.with_suffix(".csv")
        copyfile(result["draft_csv"], csv_path)
        original = self.read(csv_path)
        loaded = self.read(self.selection)
        self.assertEqual(original.queries, loaded.queries)
        self.assertEqual(compile_plan(original).run_id, compile_plan(loaded).run_id)

        def select(sheet):
            sheet.delete_rows(3, sheet.max_row - 2)
            sheet["B2"] = "  What blossomed?\n🌱  "
            sheet["P9"].font = Font(bold=True)

        self.save(select)
        query, = self.read(self.selection).queries
        self.assertEqual(query.text, "  What blossomed?\n🌱  ")
        self.assertEqual(query.provenance["original_text"], "Which flowers opened?")
        self.assertEqual(query.provenance, original.queries[0].provenance)
        self.manifest.write_text(self.manifest.read_text("utf-8").replace("Which flowers opened?", "Edited"), "utf-8")
        with self.assertRaisesRegex(StudyError, "manifest SHA-256 mismatch"):
            self.read(self.selection)

    def test_identity_and_review_fields_cannot_rebind_a_source(self):
        self.publish()
        copyfile(self.directory / MANIFEST, self.manifest)
        for addr, value, message in (
            ("A2", "different", "mismatched source row"),
            ("C2", "es", "mismatched source row"),
            ("D2", "Changed", "mismatched source row"),
            ("E2", "counter", "mismatched source row"),
            ("F2", "", "provenance_id"),
            ("F2", "0" * 64, "unknown provenance"),
            ("G2", "Edited passage", "differs from the draft manifest"),
            ("J2", "https://different.test", "differs from the draft manifest"),
            ("L2", "extra", "outside the header"),
            ("C1", "id", "unique known columns"),
            ("B2", 25, "literal text"),
            ("B2", "=1+1", "formula cells"),
        ):
            with self.subTest(cell=addr, value=value):
                self.save(lambda sheet: sheet.__setitem__(addr, value))
                with self.assertRaisesRegex(StudyError, message):
                    self.read(self.selection)

    def test_external_links_and_hidden_formulas_are_refused(self):
        self.publish()
        copyfile(self.directory / MANIFEST, self.manifest)

        def formula(sheet):
            notes = sheet.parent["Review guide"]
            notes.sheet_state = "hidden"
            notes["D2"] = "=1+1"

        self.save(formula)
        with self.assertRaisesRegex(StudyError, "formula cells"):
            self.read(self.selection)
        self.save(lambda sheet: setattr(sheet["J2"], "hyperlink", "https://link.test/"))
        with self.assertRaisesRegex(StudyError, "external links"):
            self.read(self.selection)
        self.selection.write_bytes(b"invalid workbook")
        with self.assertRaisesRegex(StudyError, "invalid XLSX workbook"):
            self.read(self.selection)

    def test_stripping_review_columns_cannot_silently_detach_draft_ids(self):
        self.publish()
        self.save(lambda sheet: sheet.delete_cols(6, 6))
        with self.assertRaisesRegex(StudyError, "provenance_id"):
            self.read(self.selection)

    def test_ordinary_queries_use_the_same_fields_and_tag_rules_as_csv(self):
        book = Workbook()
        sheet = book.active
        sheet.append(["id", "language", "text", "tags", "narrative"])
        sheet.append(["ordinary", "en", "  Which flowers?  ", '["garden", "spring"]', "Budburst"])
        book.save(self.selection)
        query, = self.read(self.selection).queries
        self.assertEqual((query.text, query.tags, query.narrative),
                         ("  Which flowers?  ", ("garden", "spring"), "Budburst"))
        sheet["D2"] = "missing brackets"
        book.save(self.selection)
        book.close()
        with self.assertRaisesRegex(StudyError, "invalid JSON in tags"):
            self.read(self.selection)

    def test_literal_prompts_links_and_unicode_round_trip(self):
        literal = "=SUM(A1:A2)\r\n雪 🌱 _x000D_ x005F_"

        def edit(claim):
            claim["prompts"][0]["neutral"] = literal
            claim["attribution"] = None
            claim["claim"] = "https://source.test/review"

        result = self.publish(edit=edit)
        copyfile(self.draft, self.selection)
        copyfile(result["manifest"], self.manifest)
        query = self.read(self.selection).queries[0]
        self.assertEqual(query.text, literal)
        self.assertIsNone(query.provenance["attribution"])
        self.assertEqual(query.provenance["claim"], "https://source.test/review")

    def test_replay_adds_only_a_missing_workbook_and_refuses_mutation(self):
        result = self.publish()
        before = {path.name: path.read_bytes() for path in self.directory.iterdir()}
        self.draft.unlink()
        with forbid_provider_key_reads():
            self.assertEqual(execute(self.proposal, self.approval), result)
            self.assertEqual(before, {path.name: path.read_bytes() for path in self.directory.iterdir()})
            self.draft.write_bytes(b"preserve external edits")
            with self.assertRaisesRegex(StudyError, "published draft workbook differs"):
                execute(self.proposal, self.approval)
            self.assertEqual(self.draft.read_bytes(), b"preserve external edits")

    def test_empty_draft_has_a_header_and_replays(self):
        result = self.publish(empty=True)
        self.assertEqual(result["candidates"], 0)
        book = load_workbook(self.draft)
        self.addCleanup(book.close)
        self.assertEqual(book["Queries"].max_row, 1)
        with forbid_provider_key_reads():
            self.assertEqual(execute(self.proposal, self.approval), result)

    def test_excel_limit_keeps_csv_and_manifest_complete(self):
        with patch("vectorprobe.blueprint.review_workbook.MAX_TEXT_UNITS", 20):
            result = self.publish()
            self.assertFalse(self.draft.exists())
            self.assertGreater(result["candidates"], 0)
            self.assertIn("Which flowers opened?", Path(result["draft_csv"]).read_text("utf-8"))
            self.assertTrue(Path(result["manifest"]).is_file())
            code, out, _ = self.cli("--draft", self.settings, "--approval", self.approval)
            self.assertEqual(code, 0)
            self.assertIn("exceeds Excel limits", out)
            self.assertNotIn(WORKBOOK, out)
