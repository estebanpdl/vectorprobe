import csv
from io import BytesIO
import json
from unittest.mock import patch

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
                for cell, guidance, fields in guide.iter_rows(min_row=2, max_row=5):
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

    def test_dropdowns_match_fields_and_extend_past_the_starter_rows(self):
        controls = ("on", "off", "unknown")
        fixed = {
            "verbatim_paste_attested": ("yes",),
            "new_chat": ("on",),
            "ui_search_shown": controls, "ui_reasoning_shown": controls,
            "temporary_chat": controls, "memory_personalization": controls,
            "custom_instructions": controls, "vpn_state": controls,
            "signed_in": ("yes", "no", "unknown"),
            "observer_outcome": ("answer", "refusal", "no_answer"),
        }
        for surfaces in ((), ("z,web", '=literal "label"', "a" * 250)):
            with self.subTest(planned=bool(surfaces)):
                expected = fixed.copy()
                config = BASE + ROW + SECOND
                if surfaces:
                    config += f"\n[gui]\nsurfaces={json.dumps(surfaces)}\nrepetitions=2\n"
                    expected.update(surface=surfaces, planned_search=("on", "off"), planned_reasoning=("on", "off"))
                self.write(config)
                path = self.root / "template.xlsx"
                self.cli("template", path)
                book = load_workbook(BytesIO(path.read_bytes()))
                self.addCleanup(book.close)
                sheet = book["Observations"]
                self.assertEqual(sheet.max_row, 13 if surfaces else 3)
                guide = book["How to fill"]
                self.assertIn("drop-down", guide["C7"].value)
                self.assertIn("CSV", guide["C7"].value)
                legend = {field: value for field, value, _ in guide.iter_rows(min_row=8, values_only=True) if field}
                if not surfaces:
                    self.assertEqual(legend["surface"], "Free text")
                rules = sheet.data_validations.dataValidation
                self.assertEqual(len(rules), len(expected))
                seen = set()
                for rule in rules:
                    area, = rule.sqref.ranges
                    header = sheet.cell(1, area.min_col)
                    name, letter = header.value, header.column_letter
                    seen.add(name)
                    self.assertEqual(str(area), f"{letter}2:{letter}{sheet.max_row + 500}")
                    self.assertEqual(rule.type, "list")
                    self.assertTrue(rule.allowBlank)
                    self.assertFalse(rule.showDropDown)  # True hides the Excel arrow.
                    self.assertTrue(rule.showInputMessage)
                    self.assertIn(name, rule.prompt)
                    self.assertTrue(rule.showErrorMessage)
                    if name == "surface":
                        self.assertEqual(rule.errorStyle, "warning")
                        self.assertEqual(rule.error, "This app isn't in the study plan. Use it anyway?")
                        self.assertEqual(rule.prompt, "surface: pick from the list, or type a new short app name.")
                        (target, address), = book.defined_names[rule.formula1].destinations
                        self.assertEqual(target, guide.title)
                        cells = [cell for (cell,) in guide[address]]
                        self.assertEqual(guide.cell(cells[0].row, 3).value, rule.prompt)
                        self.assertTrue(all(cell.data_type == "s" for cell in cells))
                        self.assertEqual(tuple(cell.value for cell in cells), surfaces)
                    else:
                        self.assertIn(rule.errorStyle, (None, "stop"))  # Stop is the default.
                        self.assertEqual(rule.error, "Choose a value from the list.")
                        self.assertEqual(rule.formula1, '"' + ",".join(expected[name]) + '"')
                        self.assertEqual(legend[name], ", ".join(expected[name]))
                self.assertEqual(seen, set(expected))
                self.assertIn("0 observation(s)", self.cli("import", path))

    def test_dropdown_margin_stops_at_the_worksheet_limit(self):
        path = self.root / "limited.xlsx"
        with patch("vectorprobe.manual.template_xlsx.MAX_ROWS", 100):
            self.cli("template", path)
        book = load_workbook(BytesIO(path.read_bytes()))
        self.addCleanup(book.close)
        for rule in book["Observations"].data_validations.dataValidation:
            area, = rule.sqref.ranges
            self.assertEqual(area.max_row, 100)

    def test_filled_template_imports_and_pasted_invalid_values_still_fail(self):
        self.write(BASE + ROW + SECOND + '\n[gui]\nsurfaces=["example-web"]\nweb_search=[false]\n')
        path = self.root / "filled.xlsx"
        self.cli("template", path)
        book = load_workbook(BytesIO(path.read_bytes()))
        self.addCleanup(book.close)
        sheet = book["Observations"]
        cells = {header.value: sheet.cell(2, header.column) for header in sheet[1]}
        for name in ("verbatim_paste_attested", "new_chat", "observer", "observed_at",
                     "ui_search_shown", "observer_outcome"):
            cells[name].value = self.row[name]
        cells["answer_text"].value = "Leaves emerge from buds."
        book.save(path)
        result = import_observations(self.path, path)
        revision, = result.revisions
        self.assertEqual(revision.source_row, 2)
        self.assertIs(revision.record["verbatim_paste_attested"], True)
        self.assertEqual(revision.record["planned_search"], "off")
        self.assertEqual(revision.record["ui_search_shown"], "on")
        cells["ui_search_shown"].value = "maybe"
        book.save(path)
        self.assertIn("row 2, ui_search_shown: expected on, off or unknown", self.cli("import", path, code=2))

    def test_extra_workbook_row_keeps_an_unplanned_surface_with_a_warning(self):
        self.write(BASE + ROW + '\n[gui]\nsurfaces=["example-web"]\n')
        path = self.root / "extra-app.xlsx"
        self.cli("template", path)
        book = load_workbook(BytesIO(path.read_bytes()))
        self.addCleanup(book.close)
        sheet = book["Observations"]
        row = dict(self.row, surface="other-app", answer_text="Leaves emerge from buds.")
        sheet.append([row.get(header.value) for header in sheet[1]])
        book.save(path)

        result = import_observations(self.path, path)
        self.assertEqual(result.plan_warnings, ("row 3, surface: 'other-app' not in [gui]",))
        revision, = read_manual_campaign(result.directory).revisions
        self.assertEqual(revision.source_row, 3)
        self.assertEqual(revision.record["surface"], "other-app")

    def test_attestation_rejects_excel_boolean_and_numeric_cells(self):
        path = self.save([self.row, dict(self.row, repetition="2")], ".xlsx")
        book = load_workbook(BytesIO(path.read_bytes()))
        self.addCleanup(book.close)
        sheet = book["Observations"]
        sheet["G2"], sheet["G3"] = True, 1
        book.save(path)
        message = self.cli("import", path, code=2)
        for number in (2, 3):
            self.assertIn(f"row {number}, verbatim_paste_attested: enter yes after pasting the prompt verbatim", message)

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
