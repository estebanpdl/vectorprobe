import csv
from hashlib import sha256
import json
import os
from unittest.mock import patch
from zipfile import ZipFile

from tests.support import BASE, ROW, SECOND
from vectorprobe.configuration.schema import StudyError
from vectorprobe.manual import evidence
from vectorprobe.manual.intake import prepare_import
from vectorprobe.manual.records import NOTICE, starter
from vectorprobe.manual.tabular import read_table
from .support import ManualCase


class ManualIntakeTests(ManualCase):

    def prepare(self, path):
        self.study_config.output.mkdir(parents=True, exist_ok=True)
        return prepare_import(self.study_config, path, staging_parent=self.study_config.output)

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
            with self.prepare(path) as batch:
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

    def test_verbatim_paste_requires_exact_lowercase_yes(self):
        rows = [dict(self.row, verbatim_paste_attested=value, repetition=str(i))
                for i, value in enumerate(("", "true", "TRUE", "Yes", "YES", "yes ", "no", "1"), 1)]
        for suffix in (".csv", ".xlsx"):
            with self.subTest(suffix=suffix):
                message = self.cli("import", self.save(rows, suffix), code=2)
                for number in range(2, len(rows) + 2):
                    self.assertIn(f"row {number}, verbatim_paste_attested: enter yes after pasting the prompt verbatim",
                                  message)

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
            with self.prepare(self.save([row])) as batch:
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
        self.write(BASE + ROW + SECOND)
        value = "🌱" * 150000
        with self.prepare(self.save([dict(self.row, answer_text=value)])) as batch:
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
        for declaration in ("ev/capture.bin", '["ev/capture.bin"]',
                            json.dumps([{"path": "ev/capture.bin", "sha256": digest}])):
            row = dict(self.row, evidence_files=declaration)
            path = self.save([row])
            self.assertIn("verified 1 attachment", self.cli("import", path))
            with self.prepare(path) as batch:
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

    def test_template_creates_and_reports_study_evidence_folder(self):
        sheets = self.root / "sheets"
        sheets.mkdir()
        folder = self.root / "ev"
        for suffix in (".xlsx", ".csv"):
            output = self.cli("template", sheets / ("observations" + suffix))
            self.assertIn(str(folder), output)
            self.assertTrue(folder.is_dir())
            self.assertFalse((sheets / "ev").exists())
            if os.name == "posix":
                self.assertEqual(folder.stat().st_mode & 0o077, 0)
        saved = folder / "keep.png"
        saved.write_bytes(b"original")
        self.cli("template", sheets / "again.xlsx")
        self.assertEqual(saved.read_bytes(), b"original")

    def test_template_refuses_git_study_and_destination_before_publication(self):
        original_study = self.path
        for marker in ("directory", "file"):
            with self.subTest(marker=marker):
                repo = self.root / marker
                nested = repo / "nested"
                nested.mkdir(parents=True)
                if marker == "directory":
                    (repo / ".git").mkdir()
                else:
                    (repo / ".git").write_text("gitdir: metadata", encoding="utf-8")
                self.path = nested / "study.toml"
                self.write(BASE + ROW)
                outside = self.root / "previous.xlsx"
                outside.write_bytes(b"previous")
                self.assertIn("outside the Git repository", self.cli("template", outside, code=2))
                self.assertEqual(outside.read_bytes(), b"previous")
                self.assertFalse((nested / "ev").exists())
                self.path = original_study
                self.assertIn("outside the Git repository", self.cli("template", nested / "sheet.csv", code=2))
                self.assertFalse((nested / "sheet.csv").exists())
                self.assertFalse((self.root / "ev").exists())

    def test_plain_evidence_paths_use_the_same_verified_copies_as_json(self):
        folder = self.root / "ev"
        folder.mkdir()
        files = {"a.png": b"first", "second view.png": b"second"}
        for name, content in files.items():
            (folder / name).write_bytes(content)
        entries = [{"path": "ev/" + name, "sha256": sha256(content).hexdigest()} for name, content in files.items()]
        path = self.save([dict(self.row, evidence_files=" ev/a.png;  ev/second view.png ")])
        self.assertIn("verified 2 attachment(s)", self.cli("import", path))
        with self.prepare(path) as batch:
            pointers = batch.rows[0].record["evidence_files"]
            self.assertEqual([(p["path"], p["sha256"]) for p in pointers],
                             [(e["path"], e["sha256"]) for e in entries])
        equivalent = self.save([dict(self.row, evidence_files=json.dumps(entries))], ".xlsx")
        self.assertIn("Already imported", self.cli("import", equivalent))
        for raw in ("ev/a.png; ../study.toml", "ev/a.png; ev/a.png", '["ev/a.png", ""]'):
            with self.subTest(raw=raw):
                path = self.save([dict(self.row, evidence_files=raw)])
                self.assertIn("row 2, evidence_files", self.cli("import", path, code=2))

    def test_plain_evidence_list_skips_empty_segments(self):
        folder = self.root / "ev"
        folder.mkdir()
        for name in ("a.png", "b.png"):
            (folder / name).write_bytes(name.encode())
        cases = (("ev/a.png;", ["ev/a.png"]),
                 ("ev/a.png;;ev/b.png", ["ev/a.png", "ev/b.png"]),
                 ("ev/a.png;  ; ev/b.png; ", ["ev/a.png", "ev/b.png"]))
        for raw, expected in cases:
            with self.subTest(raw=raw):
                path = self.save([dict(self.row, evidence_files=raw)], ".xlsx")
                with self.prepare(path) as batch:
                    files = batch.rows[0].record["evidence_files"]
                    self.assertEqual([entry["path"] for entry in files], expected)

    def test_invalid_evidence_format_names_both_supported_forms(self):
        invalid = ("a.png", "./ev/a.png", "[invalid]", '{"path":"ev/a.png"}')
        rows = [dict(self.row, evidence_files=raw, repetition=str(i)) for i, raw in enumerate(invalid, 1)]
        message = self.cli("import", self.save(rows), code=2)
        for number in range(2, len(rows) + 2):
            self.assertIn(f"row {number}, evidence_files: expected ev/ paths separated by semicolons, or a JSON list",
                          message)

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
        self.assertEqual(list((self.root / "observations").rglob("journal.sqlite")), [])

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
