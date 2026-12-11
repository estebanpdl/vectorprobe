from contextlib import redirect_stderr, redirect_stdout
import csv
from hashlib import sha256
from io import StringIO
import json
import os
from unittest.mock import patch
from zipfile import ZipFile

import xlsxwriter

from tests.support import BASE, ROW, SECOND, StudyCase, forbid_provider_key_reads
from vectorprobe.cli import main
from vectorprobe.configuration.schema import StudyError
from vectorprobe.manual import evidence
from vectorprobe.manual.intake import prepare_import
from vectorprobe.manual.records import NOTICE, starter
from vectorprobe.manual.tabular import HEADERS, read_table


class ManualIntakeTests(StudyCase):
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

    def test_templates_use_study_queries_literal_text_and_conditional_notice(self):
        query = "=Question?\r\n雪 🌱\n_x000D_ x005F_"
        for system in ("", 'system_prompt="Follow the study instructions."'):
            config = BASE.replace("id = \"canopy\"", 'id = "canopy"\n' + system)
            config += ROW.replace('"Where do leaves emerge?"', json.dumps(query, ensure_ascii=False)) + SECOND
            study = self.study(config)
            for suffix in (".csv", ".xlsx"):
                with self.subTest(system=bool(system), suffix=suffix):
                    path = self.root / ("starter" + suffix)
                    self.assertIn("2 starter row(s)", self.cli("template", path))
                    errors = []
                    rows = [fields for _, fields in read_table(suffix, path.read_bytes(), errors)]
                    self.assertEqual(errors, [])
                    self.assertEqual([r["system_prompt_notice"] for r in rows], [NOTICE if system else ""] * 2)
                    self.assertIn("fresh chat", rows[0]["instructions"])
                    for expected, actual in zip(study.queries, rows, strict=True):
                        self.assertEqual({key: actual[key] for key in starter(expected)}, starter(expected))
                    self.assertIn("0 observation(s)", self.cli("import", path))

    def test_csv_shared_and_inline_xlsx_produce_the_same_record(self):
        records, input_hashes = [], set()
        for suffix, inline in ((".csv", False), (".xlsx", False), (".xlsx", True)):
            row = dict(self.row, model_label="  Visible label  ",
                       answer_text="=literal\r\n雪 🌱\n_x000D_ _x005F_ x005F_",
                       repetition=1 if suffix == ".xlsx" else "1")
            path = self.save([row, self.rows[1]], suffix, inline=inline)
            self.assertIn("1 observation(s)", self.cli("import", path))
            with prepare_import(self.study_config, path) as batch:
                self.assertEqual([r.number for r in batch.rows], [2])
                self.assertEqual(batch.input_sha256, sha256(path.read_bytes()).hexdigest())
                input_hashes.add(batch.input_sha256)
                records.append(batch.rows[0].record)
        self.assertEqual(len(input_hashes), 3)
        self.assertEqual(records[0], records[1])
        self.assertEqual(records[1], records[2])
        record = records[0]
        self.assertEqual(record["observed_at"], "2025-04-05T15:20:30Z")
        self.assertEqual(record["observed_at_offset"], "-05:00")
        self.assertEqual(record["ui_reasoning_shown"], "unknown")
        self.assertEqual(record["model_label"], "  Visible label  ")
        self.assertEqual(record["ui_message"], self.row["ui_message"])
        self.assertEqual(record["answer_text"], row["answer_text"])
        self.assertEqual(record["sources"], [*json.loads(self.row["sources"])[:1], {"label": "Another label"}])
        self.assertEqual(record["account_context"]["signed_in"], "unknown")

    def test_stale_and_mismatched_starters_are_checked_before_skipping(self):
        old = self.save([self.rows[0]])
        self.write((BASE + ROW).replace("leaves", "branches"))
        message = self.cli("import", old, code=2)
        self.assertIn("row 2, prompt_text: substantive", message)
        self.assertIn("row 2, prompt_sha256", message)
        self.write(BASE + ROW + SECOND)
        rows = [dict(self.row, query_id="absent"), dict(self.rows[1], language="en"),
                dict(self.rows[0], prompt_text="Where  do leaves emerge?")]
        message = self.cli("import", self.save(rows), code=2)
        for item in ("row 2, query_id", "row 3, language", "row 4, prompt_text: whitespace-only"):
            self.assertIn(item, message)

    def test_crlf_diagnostic_and_changed_digest_do_not_accept_a_row(self):
        config = (BASE + ROW).replace('"Where do leaves emerge?"', '"line one\\nline two"')
        study = self.study(config)
        source = starter(study.queries[0])
        wrong = "line one\r\nline two"
        row = dict(self.row, **source)
        row.update(prompt_text=wrong, prompt_sha256=sha256(wrong.encode()).hexdigest())
        message = self.cli("import", self.save([row]), code=2)
        self.assertIn("row 2, prompt_text: newline-only", message)
        self.assertIn("row 2, prompt_sha256", message)

    def test_required_fields_controls_structured_values_and_duplicate_rows(self):
        bad = dict(self.row, verbatim_paste_attested="", new_chat="unknown", observed_at="2025-04-05",
                   ui_search_shown="yes", memory_personalization="1", signed_in="maybe", vpn_state="maybe",
                   observer_outcome="blocked", repetition="0", surface="", observer="", supersedes="?",
                   sources='[{"label":"duplicate","label":"key"}]', evidence_files='[{"path":"ev/a","sha256":"bad"}]')
        message = self.cli("import", self.save([bad, self.row, self.row]), code=2)
        for field in ("verbatim_paste_attested", "new_chat", "observed_at", "ui_search_shown",
                      "memory_personalization", "signed_in", "vpn_state", "observer_outcome", "repetition",
                      "surface", "observer", "supersedes", "sources", "evidence_files"):
            self.assertIn(f"row 2, {field}:", message)
        self.assertIn("row 4, repetition: duplicate", message)
        later = dict(self.row, repetition="2", new_chat="off")
        self.assertIn("row 3, new_chat", self.cli("import", self.save([self.row, later]), code=2))
        revision = "a" * 64
        self.assertIn("no prior manual revision", self.cli("import", self.save([dict(self.row, supersedes=revision)]), code=2))

    def test_no_answer_or_refusal_can_have_only_a_verbatim_banner(self):
        for result in ("refusal", "no_answer"):
            row = dict(self.row, observer_outcome=result, answer_text="", model_label="")
            with prepare_import(self.study_config, self.save([row])) as batch:
                data = batch.rows[0].record
                self.assertIsNone(data["model_label"])
                self.assertIsNone(data["answer_text"])
                self.assertEqual(data["ui_message"], self.row["ui_message"])
        row = dict(self.row, answer_text="")
        self.assertIn("answer_text", self.cli("import", self.save([row]), code=2))

    def test_long_text_uses_csv_and_failed_template_preserves_existing_file(self):
        prompt = "🌱" * 17000
        self.study((BASE + ROW).replace("Where do leaves emerge?", prompt))
        xlsx = self.root / "old.xlsx"
        xlsx.write_bytes(b"previous file")
        self.assertIn("use CSV", self.cli("template", xlsx, code=2))
        self.assertEqual(xlsx.read_bytes(), b"previous file")
        csv_path = self.root / "long.csv"
        self.assertIn("1 starter", self.cli("template", csv_path))
        study = self.study_config
        self.write(BASE + ROW + SECOND)
        value = "🌱" * 150000
        with prepare_import(study, self.save([dict(self.row, answer_text=value)])) as batch:
            self.assertEqual(batch.rows[0].record["answer_text"], value)

    def test_long_study_query_file_round_trips_through_the_csv_template(self):
        prompt = "🌱" * 132000 + "\r\nExact text."
        with (self.root / "queries.csv").open("w", encoding="utf-8", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(["id", "language", "text"])
            writer.writerow(["long", "en", prompt])
        self.write(BASE + '\n[[queries.files]]\nid="inputs"\npath="queries.csv"\n')
        template = self.root / "starter.csv"
        self.cli("template", template)
        errors = []
        [(_, fields)] = read_table(".csv", template.read_bytes(), errors)
        self.assertEqual(errors, [])
        self.assertEqual(fields["prompt_text"], prompt)
        self.assertIn("0 observation(s)", self.cli("import", template))

    def test_reject_formula_external_links_malformed_workbook_and_bad_csv(self):
        for options, expected in (({"formula": True}, "Notes, row 1"), ({"external": True}, "external links")):
            with self.subTest(options=options):
                self.assertIn(expected, self.cli("import", self.save([self.row], ".xlsx", **options), code=2))
        path = self.save([self.row], ".xlsx")
        with ZipFile(path, "a") as archive:
            archive.writestr("xl/externalLinks/externalLink1.xml", "<externalLink/>")
        self.assertIn("external workbook links", self.cli("import", path, code=2))
        path.write_bytes(b"invalid")
        self.assertIn("invalid XLSX", self.cli("import", path, code=2))
        path = self.save([self.row])
        path.write_bytes(path.read_bytes().replace(b"obs-A", b"obs-\xff"))
        self.assertIn("row 2, observer", self.cli("import", path, code=2))
        path.write_bytes(b"query_id,query_id\n")
        self.assertIn("row 1", self.cli("import", path, code=2))

    def test_evidence_snapshots_and_later_integrity_preserve_the_pointer(self):
        folder = self.root / "ev"
        folder.mkdir()
        contents = b"synthetic\x00evidence"
        (folder / "capture.bin").write_bytes(contents)
        digest = sha256(contents).hexdigest()
        for declaration in ("ev/capture.bin", {"path": "ev/capture.bin", "sha256": digest}):
            row = dict(self.row, evidence_files=json.dumps([declaration]))
            path = self.save([row])
            self.assertIn("verified 1 attachment", self.cli("import", path))
            with prepare_import(self.study_config, path) as batch:
                pointer, = batch.rows[0].record["evidence_files"]
                copy = batch.directory / pointer["stored_path"]
                self.assertEqual(copy.read_bytes(), contents)
                self.assertEqual(pointer["sha256"], digest)
                self.assertEqual(pointer["path"], "ev/capture.bin")
                self.assertEqual(evidence.evidence_availability(batch.directory, pointer), "available")
                copy.write_bytes(b"other bytes")
                with self.assertRaisesRegex(StudyError, "SHA-256 mismatch"):
                    evidence.evidence_availability(batch.directory, pointer)
                copy.unlink()
                self.assertEqual(evidence.evidence_availability(batch.directory, pointer), "unavailable")
            self.assertEqual(list(folder.iterdir()), [folder / "capture.bin"])

    def test_batch_rejects_missing_changed_and_escaping_attachments(self):
        folder = self.root / "ev"
        folder.mkdir()
        (folder / "valid").write_bytes(b"fixture")
        entries = ["ev/missing", "../outside", "ev/../study.toml", "/ev/file",
                   "C:/ev/file", "ev/file:stream", {"path": "ev/valid", "sha256": "0" * 64}]
        rows = [dict(self.row, repetition=str(i), evidence_files=json.dumps([ref]))
                for i, ref in enumerate(entries, 1)]
        message = self.cli("import", self.save(rows), code=2)
        for i in range(2, len(rows) + 2):
            self.assertIn(f"row {i}, evidence_files", message)
        self.assertEqual(list(folder.iterdir()), [folder / "valid"])
        self.assertFalse((self.root / "observations").exists())

    def test_changed_source_between_copy_and_handoff_rejects_the_batch(self):
        folder = self.root / "ev"
        folder.mkdir()
        source = folder / "item"
        source.write_bytes(b"first")
        original = evidence.copy_evidence

        def change(*args):
            pointer = original(*args)
            source.write_bytes(b"other")
            return pointer

        row = dict(self.row, evidence_files='["ev/item"]')
        with patch("vectorprobe.manual.intake.copy_evidence", side_effect=change):
            self.assertIn("changed during import", self.cli("import", self.save([row]), code=2))
        self.assertEqual(list(folder.iterdir()), [source])

    def test_linked_files_and_repository_evidence_are_rejected(self):
        folder = self.root / "ev"
        folder.mkdir()
        source = self.root / "original"
        source.write_bytes(b"synthetic evidence")
        os.link(source, folder / "linked")
        row = dict(self.row, evidence_files='["ev/linked"]')
        self.assertIn("singly linked", self.cli("import", self.save([row]), code=2))
        (self.root / ".git").mkdir()
        self.assertIn("outside the Git repository", self.cli("import", self.save([row]), code=2))
