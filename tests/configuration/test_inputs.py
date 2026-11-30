import csv
import json

from vectorprobe.configuration.schema import StudyError
from tests.support import BASE, ROW, StudyCase


def file_entry(file_id, filename, language=None):
    source = f'\n[[queries.files]]\nid="{file_id}"\npath="{filename}"\n'
    return source + (f'language="{language}"\n' if language else "")


class InputTests(StudyCase):
    def test_source_order_encodings_and_metadata(self):
        txt = self.root / "prompts.txt"
        txt.write_bytes("\ufeff  Café? \r\n \n\n\tespañol 🌳  \rLast".encode("utf-8"))
        with (self.root / "prompts.csv").open("w", encoding="utf-8-sig", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(["id", "text", "language", "tags", "narrative", "variant"])
            writer.writerow(["csv", '  Hola, "árbol"\r\nsegunda  ', "es", '["a,b","🌳"]', "plants", "control"])
        json_text = " Ω\t\n木 "
        record = {"id": "json", "text": json_text, "language": "en", "tags": []}
        (self.root / "prompts.jsonl").write_text(json.dumps(record, ensure_ascii=False), "utf-8-sig")
        files = (file_entry("lines", txt.name, "en") + file_entry("csv-file", "prompts.csv")
                 + file_entry("json-file", "prompts.jsonl"))
        # TOML declaration order across source types does not move files ahead of inline rows.
        rows = self.study(BASE + files + ROW).queries
        self.assertEqual([q.id for q in rows], ["q1", "lines:1", "lines:4", "lines:5", "csv", "json"])
        self.assertEqual([q.text for q in rows[1:4]], ["  Café? ", "\tespañol 🌳  ", "Last"])
        self.assertEqual(rows[4].text, '  Hola, "árbol"\r\nsegunda  ')
        self.assertEqual((rows[4].tags, rows[4].narrative, rows[4].variant), (("a,b", "🌳"), "plants", "control"))
        self.assertEqual(rows[5].text, json_text)

    def test_csv_and_jsonl_diagnostics(self):
        cases = [
            ("in.csv", "id,text,language,id\n", "in.csv:1:"),
            ("in.csv", "id,text\n", "in.csv:1:"),
            ("in.csv", "id,text,language,extra\n", "in.csv:1:"),
            ("in.csv", "id,text,language\na,four,en,extra\n", "in.csv:2:"),
            ("in.csv", 'id,text,language\na,"two\nlines",en\nb,missing\n', "in.csv:4:"),
            ("in.csv", "id,text,language,tags\na,ok,en,not-json\n", "in.csv:2:"),
            ("in.csv", 'id,text,language\na,"unterminated\n', "in.csv:2:"),
            ("in.jsonl", '{"id":"a","text":"ok","language":"en"}\n\n', "in.jsonl:2:"),
            ("in.jsonl", "[]\n", "in.jsonl:1"),
            ("in.jsonl", '{"id":"a","id":"b","text":"ok","language":"en"}', "duplicate JSON key"),
            ("in.jsonl", '{"id":"q1","text":"ok","language":"en"}', "duplicate query id"),
            ("in.jsonl", '{"id":"a","text":"ok","language":"en","tags":[7]}', "in.jsonl:1.tags"),
        ]
        for name, contents, message in cases:
            with self.subTest(name=name, contents=contents):
                (self.root / name).write_text(contents, "utf-8")
                with self.assertRaisesRegex(StudyError, message):
                    self.study(BASE + ROW + file_entry("f", name))

    def test_file_schema_and_empty_sources(self):
        (self.root / "in.txt").write_text(" \n \n", "utf-8")
        cases = [
            (file_entry("f", "in.txt", "en"), "nonempty query"),
            (file_entry("f", "in.txt", "en") * 2, "duplicate file id"),
            (file_entry("f", "in.txt"), "declared language"),
            (file_entry("f", "in.csv", "en"), "language per row"),
            (file_entry("f", "in.xml"), "expected a TXT"),
            (file_entry("f", "missing.jsonl"), "missing.jsonl"),
        ]
        for spec, message in cases:
            with self.subTest(message=message), self.assertRaisesRegex(StudyError, message):
                self.study(BASE + spec)

    def test_equal_prompts_can_have_different_ids(self):
        rows = self.study(BASE + ROW + ROW.replace('id = "q1"', 'id = "q2"')).queries
        self.assertEqual(rows[0].text, rows[1].text)
        self.assertNotEqual(rows[0].id, rows[1].id)

    def test_invalid_utf8_reports_the_source_row(self):
        (self.root / "bad.txt").write_bytes(b"first\nsecond\ninvalid \xff\n")
        with self.assertRaisesRegex(StudyError, r"bad\.txt:3\.text:.*UTF-8"):
            self.study(BASE + file_entry("f", "bad.txt", "en"))
        (self.root / "bad.jsonl").write_bytes(b'{"id":"q","text":"\\ud800","language":"en"}')
        with self.assertRaisesRegex(StudyError, r"bad\.jsonl:1\.text:.*UTF-8"):
            self.study(BASE + file_entry("f", "bad.jsonl"))
