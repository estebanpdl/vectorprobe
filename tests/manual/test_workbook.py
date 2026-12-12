import csv
from io import BytesIO

from openpyxl import load_workbook

from tests.support import BASE, ROW, SECOND
from vectorprobe.manual.journal import read_manual_campaign
from vectorprobe.manual.publication import import_observations
from .support import ManualCase


COLUMNS = (
    "query_id narrative language prompt_sha256 prompt_text surface verbatim_paste_attested model_label "
    "planned_search planned_reasoning ui_search_shown ui_reasoning_shown repetition observed_at observer "
    "new_chat temporary_chat memory_personalization custom_instructions account_plan signed_in ui_language "
    "coarse_location vpn_state observer_outcome answer_text ui_message sources notes evidence_files supersedes "
    "instructions system_prompt_notice"
).split()


class ManualWorkbookTests(ManualCase):
    def test_csv_and_xlsx_layout_with_and_without_a_plan(self):
        (self.root / "extra.csv").write_text("id,text,language,narrative\nq3,More?,en,=Growth\n", encoding="utf-8")
        study = BASE + ROW + 'narrative="Canopy"\n' + SECOND + '\n[[queries.files]]\nid="extra"\npath="extra.csv"\n'
        for planned in (False, True):
            with self.subTest(planned=planned):
                self.write(study + ('\n[gui]\nsurfaces=["example-web"]\n' if planned else ""))
                csv_path, xlsx_path = self.root / "sheet.csv", self.root / "sheet.xlsx"
                self.cli("template", csv_path)
                self.cli("template", xlsx_path)
                with csv_path.open(encoding="utf-8", newline="") as stream:
                    reader = csv.DictReader(stream)
                    columns = COLUMNS if planned else [f for f in COLUMNS if f not in ("planned_search", "planned_reasoning")]
                    self.assertEqual(reader.fieldnames, columns)
                    self.assertEqual([row["narrative"] for row in reader], ["Canopy", "", "=Growth"])

                book = load_workbook(BytesIO(xlsx_path.read_bytes()))
                self.addCleanup(book.close)
                sheet = book["Observations"]
                self.assertEqual([c.value for c in sheet[1]], columns)
                self.assertEqual(sheet.freeze_panes, "G2")
                self.assertEqual([sheet.cell(r, 2).value for r in (2, 3, 4)], ["Canopy", None, "=Growth"])
                self.assertEqual(sheet["B4"].data_type, "s")
                self.assertTrue(all(dim.height is None for dim in sheet.row_dimensions.values()))
                guide = book["How to fill"]
                groups = {}
                for cell, guidance, fields in list(guide.rows)[1:]:
                    self.assertTrue(guidance.value)
                    groups[cell.value] = (cell.fill.fgColor.rgb, fields.value.split(", "))
                self.assertEqual(set(groups), {"Pre-filled study values", "Required observer fields",
                                                "Optional context", "Evidence and corrections"})
                self.assertEqual(len({fill for fill, _ in groups.values()}), 4)
                by_field = {field: fill for fill, fields in groups.values() for field in fields}
                self.assertEqual(set(by_field), set(columns))
                for field in ("surface", "repetition"):
                    group = "Pre-filled study values" if planned else "Required observer fields"
                    self.assertIn(field, groups[group][1])
                for field, group in (("narrative", "Pre-filled study values"), ("observed_at", "Required observer fields"),
                                     ("notes", "Optional context"), ("evidence_files", "Evidence and corrections")):
                    self.assertIn(field, groups[group][1])
                for cell in sheet[1]:
                    self.assertTrue(cell.font.bold)
                    self.assertEqual(cell.alignment.horizontal, "center")
                    self.assertTrue(cell.alignment.wrap_text)
                    self.assertEqual(cell.fill.patternType, "solid")
                    self.assertEqual(cell.fill.fgColor.rgb, by_field[cell.value])
                    if cell.value in ("prompt_text", "answer_text", "ui_message", "sources", "notes"):
                        dim = next(d for d in sheet.column_dimensions.values() if d.min <= cell.column <= d.max)
                        self.assertGreaterEqual(dim.width, 50)
                        for row in (2, 3, 4):
                            entry = sheet.cell(row, cell.column)
                            self.assertTrue(entry.alignment.wrap_text)
                            self.assertEqual(entry.number_format, "@")
                self.assertIn("0 observation(s)", self.cli("import", xlsx_path))

    def test_narrative_must_match_and_never_enters_the_observation(self):
        self.write(BASE + ROW + 'narrative="Canopy"\n' + SECOND)
        row = dict(self.row, narrative="Canopy")
        path = self.root / "legacy.csv"
        self.cli("template", path)
        with path.open(encoding="utf-8", newline="") as stream:
            columns = [name for name in next(csv.reader(stream)) if name != "narrative"]
        with path.open("w", encoding="utf-8", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=columns)
            writer.writeheader()
            writer.writerow({name: row.get(name, "") for name in columns})
        original = import_observations(self.path, path)
        for suffix in (".csv", ".xlsx"):
            with self.subTest(suffix=suffix):
                result = import_observations(self.path, self.save([row], suffix))
                self.assertTrue(result.replay)
                self.assertEqual(result.revisions[0].revision_id, original.revisions[0].revision_id)
                self.assertNotIn("narrative", result.revisions[0].record)
                invalid = [dict(row, narrative=""), dict(self.rows[1], narrative="Added label")]
                message = self.cli("import", self.save(invalid, suffix), code=2)
                for number in (2, 3):
                    self.assertIn(f"row {number}, narrative: does not match", message)
        snapshot = read_manual_campaign(original.directory).manifest["study_snapshot"]
        self.assertEqual([q["narrative"] for q in snapshot["queries"]], ["Canopy", None])
