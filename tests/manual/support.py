from contextlib import redirect_stderr, redirect_stdout
import csv
from io import StringIO
import json

import xlsxwriter

from tests.support import BASE, ROW, SECOND, StudyCase, forbid_provider_key_reads
from vectorprobe.cli import main
from vectorprobe.manual.records import starter
from vectorprobe.manual.tabular import HEADERS


class ManualCase(StudyCase):
    def setUp(self):
        super().setUp()
        self.study_config = self.study(BASE + ROW + SECOND)
        self.rows = [starter(q) for q in self.study_config.queries]
        self.row = dict(self.rows[0], verbatim_paste_attested="yes", surface="example-web",
                        observer="obs-A", new_chat="on", ui_search_shown="on", repetition="1",
                        observed_at="2025-04-05T10:20:30-05:00", observer_outcome="answer",
                        answer_text="=literal answer\r\n雪 🌱", ui_message="  A banner\nLine 2  ",
                        sources=json.dumps([{"kind": "citation", "label": " As shown ", "url": "https://example.test/a"},
                                            "Another label"]), notes="separate note")

    def cli(self, *args, code=0):
        output, error = StringIO(), StringIO()
        with redirect_stdout(output), redirect_stderr(error), forbid_provider_key_reads():
            result = main(["manual", args[0], str(self.path), *map(str, args[1:])])
        self.assertEqual(result, code, error.getvalue())
        return output.getvalue() if code == 0 else error.getvalue()

    def save(self, rows, suffix=".csv", *, inline=False, formula=False, external=False):
        path = self.root / ("collection" + suffix)
        if suffix == ".csv":
            with path.open("w", encoding="utf-8", newline="") as stream:
                writer = csv.DictWriter(stream, fieldnames=HEADERS)
                writer.writeheader()
                writer.writerows(rows)
        else:
            with xlsxwriter.Workbook(path, {"constant_memory": inline, "tmpdir": str(self.root)}) as book:
                sheet = book.add_worksheet("Observations")
                for i, values in enumerate([dict(zip(HEADERS, HEADERS)), *rows]):
                    for j, field in enumerate(HEADERS):
                        if field in values:
                            if type(values[field]) is int:
                                sheet.write_number(i, j, values[field])
                            else:
                                sheet.write_string(i, j, values[field])
                if formula or external:
                    extra = book.add_worksheet("Notes")
                    if formula:
                        extra.write_formula(0, 0, "=1+1")
                    if external:
                        extra.write_url(0, 0, "https://example.test/")
                    extra.hide()
        return path
