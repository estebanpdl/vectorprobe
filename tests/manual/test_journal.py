from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager, redirect_stderr
from dataclasses import replace
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import mkdtemp
from threading import Barrier
from unittest.mock import patch

import xlsxwriter
from xlsxwriter.utility import xl_col_to_name

from tests.support import BASE, ROW, SECOND, forbid_provider_key_reads
from vectorprobe.cli import main
from vectorprobe.configuration.schema import StudyError
from vectorprobe.execution.campaign import admit
from vectorprobe.execution.journal import writer_lock
from vectorprobe.execution.runner import publish
from vectorprobe.manual.evidence import STAGING_PREFIX, evidence_availability
from vectorprobe.manual.journal import namespace, published_campaigns, read_manual_campaign, write_journal
from vectorprobe.manual.publication import History, import_observations
from vectorprobe.manual.tabular import HEADERS
from vectorprobe.planning.planner import compile_plan
from .support import ManualCase


class ManualJournalTests(ManualCase):
    def submit(self, *rows, suffix=".csv"):
        return import_observations(self.path, self.save(rows, suffix))

    def manual_root(self):
        return namespace(self.study_config.output, self.study_config.id)

    def campaigns(self):
        return list(published_campaigns(self.manual_root(), self.study_config.id))

    def test_journal_keeps_input_provenance_and_replays_equivalent_batches(self):
        second = dict(self.row, **self.rows[1])
        folder = self.root / "ev"
        folder.mkdir()
        (folder / "one").write_bytes(b"alpha")
        (folder / "two").write_bytes(b"beta")
        row = dict(self.row, evidence_files='["ev/one","ev/two"]')
        path = self.save([self.rows[0], row, second])
        original_hash = sha256(path.read_bytes()).hexdigest()
        admitted = import_observations(self.path, path)
        journal = admitted.directory / "journal.sqlite"
        original_bytes = journal.read_bytes()
        saved = read_manual_campaign(admitted.directory)
        self.assertEqual(saved.manifest["transport"], "manual")
        self.assertEqual(saved.manifest["study_id"], self.study_config.id)
        self.assertEqual(saved.manifest["input_sha256"], original_hash)
        self.assertEqual(saved.manifest["input_format"], "csv")
        self.assertEqual([q["query_id"] for q in saved.manifest["study_snapshot"]["queries"]], ["q1", "q2"])
        self.assertEqual([r.source_row for r in saved.revisions], [3, 4])
        self.assertEqual(saved.revisions, admitted.revisions)
        with closing(sqlite3.connect(journal)) as db:
            tables = {name for name, in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertEqual(tables, {"manual_campaign", "manual_observations"})
        alternate = dict(row, evidence_files=json.dumps([
            {"path": "ev/two", "sha256": sha256(b"beta").hexdigest()}, {"path": "ev/one"}]))
        replay = self.submit(second, alternate, suffix=".xlsx")
        self.assertTrue(replay.replay)
        self.assertEqual(replay.directory, admitted.directory)
        self.assertEqual(replay.revisions, saved.revisions)
        self.assertEqual(journal.read_bytes(), original_bytes)
        self.assertEqual(len(self.campaigns()), 1)
        output = self.cli("import", path)
        self.assertIn("import.summary.json", output)
        self.assertNotIn(saved.revisions[0].revision_id, output)
        detail = json.loads((admitted.directory / "import.summary.json").read_bytes())
        self.assertEqual(detail["revisions"][0]["revision_id"], saved.revisions[0].revision_id)
        self.assertTrue(detail["replay"])

    def test_corrections_follow_the_chain_and_preserve_each_evidence_copy(self):
        folder = self.root / "ev"
        folder.mkdir()
        file = folder / "capture"
        file.write_bytes(b"earlier")
        row = dict(self.row, model_label="Label one", evidence_files='["ev/capture"]')
        first = self.submit(row)
        first_revision, = first.revisions
        old_db = (first.directory / "journal.sqlite").read_bytes()
        file.write_bytes(b"corrected")
        corrected = dict(row, supersedes=first_revision.revision_id, model_label="Label two",
                         ui_search_shown="off", ui_reasoning_shown="on")
        second = self.submit(corrected)
        second_revision, = second.revisions
        third = self.submit(dict(corrected, supersedes=second_revision.revision_id, notes="second correction"))
        latest, = third.revisions
        self.assertEqual({first_revision.observation_id, second_revision.observation_id}, {latest.observation_id})
        self.assertEqual(len({first_revision.revision_id, second_revision.revision_id, latest.revision_id}), 3)
        self.assertEqual(latest.supersedes, second_revision.revision_id)
        self.assertEqual(second_revision.supersedes, first_revision.revision_id)
        self.assertEqual(set(History(self.campaigns()).current), {latest.revision_id})
        for campaign, value in ((first, b"earlier"), (second, b"corrected")):
            ref, = campaign.revisions[0].record["evidence_files"]
            self.assertEqual((campaign.directory / ref["stored_path"]).read_bytes(), value)
        self.assertEqual((first.directory / "journal.sqlite").read_bytes(), old_db)
        self.assertTrue(self.submit(corrected).replay)
        self.assertEqual(len(self.campaigns()), 3)

    def test_cross_batch_rejections_leave_all_prior_rows_intact(self):
        first = self.submit(self.row)
        revision_id = first.revisions[0].revision_id
        other = dict(self.row, repetition="2")
        for invalid, reason in (
            (self.row, "unchanged observation carried"),
            (dict(self.row, answer_text="another answer"), "coordinates already belong"),
            (dict(self.row, supersedes=revision_id), "unchanged observation"),
            (dict(self.row, supersedes="b" * 64), "no prior manual revision"),
        ):
            with self.subTest(reason=reason), self.assertRaisesRegex(StudyError, "row 3, .*" + reason):
                self.submit(other, invalid)
        fixed = dict(self.row, supersedes=revision_id, model_label="Another label")
        self.submit(fixed)
        with self.assertRaisesRegex(StudyError, "no longer current"):
            self.submit(other, dict(fixed, notes="stale correction"))
        with self.assertRaisesRegex(StudyError, "unchanged observation carried"):
            self.submit(other, self.row)
        self.assertEqual(len(self.campaigns()), 2)
        self.assertEqual(len(History(self.campaigns()).current), 1)
        self.assertTrue(self.submit(self.row).replay)

    def test_conflicting_and_swapped_coordinates_are_checked_as_a_batch(self):
        a, b = dict(self.row, model_label="A"), dict(self.row, model_label="B")
        first = self.submit(a, b)
        ar, br = first.revisions
        change_a = dict(a, supersedes=ar.revision_id, model_label="B", notes="corrected A")
        change_b = dict(b, supersedes=br.revision_id, model_label="A", notes="corrected B")
        with self.assertRaisesRegex(StudyError, "coordinates already belong"):
            self.submit(change_a)
        with self.assertRaisesRegex(StudyError, "coordinates already belong"):
            self.submit(change_a, dict(a, notes="separate observation"))
        corrected = self.submit(change_b, change_a)
        self.assertEqual([r.observation_id for r in corrected.revisions], [br.observation_id, ar.observation_id])
        self.assertEqual(len(History(self.campaigns()).by_coordinate), 2)

    def test_study_scopes_are_separate_with_a_shared_output_root(self):
        path = self.save([self.row])
        first = import_observations(self.path, path)
        other = self.study((BASE + ROW + SECOND).replace('"canopy"', '"orchard"'))
        second = import_observations(other.source_path, path)
        self.assertNotEqual(first.directory.parent, second.directory.parent)
        self.assertNotEqual(first.directory.name, second.directory.name)
        self.assertNotEqual(first.revisions[0].observation_id, second.revisions[0].observation_id)
        with self.assertRaisesRegex(StudyError, "no prior manual revision"):
            import_observations(other.source_path, self.save([dict(self.row, supersedes=first.revisions[0].revision_id)]))

    def test_replay_checks_retained_evidence_and_respects_unavailability(self):
        folder = self.root / "ev"
        folder.mkdir()
        (folder / "item").write_bytes(b"original")
        row = dict(self.row, evidence_files='["ev/item"]')
        first = self.submit(row)
        ref, = first.revisions[0].record["evidence_files"]
        retained = first.directory / ref["stored_path"]
        retained.write_bytes(b"altered")
        with self.assertRaisesRegex(StudyError, "retained evidence SHA-256 mismatch"):
            self.submit(row)
        retained.unlink()
        replay = self.submit(row)
        self.assertEqual(replay.unavailable, 1)
        self.assertFalse(retained.exists())
        self.assertEqual(evidence_availability(first.directory, ref), "unavailable")
        self.assertEqual(len(self.campaigns()), 1)

    def test_process_exit_before_rename_recovers_without_partial_campaigns(self):
        ev = self.root / "ev"
        ev.mkdir()
        (ev / "capture").write_bytes(b"synthetic")
        path = self.save([dict(self.row, evidence_files='["ev/capture"]')])
        script = """
import os, sys
from pathlib import Path
from unittest.mock import patch
from vectorprobe.manual import publication
write = publication.write_journal
def stop(*args):
    write(*args)
    os._exit(73)
with patch.object(publication, "write_journal", stop):
    publication.import_observations(Path(sys.argv[1]), Path(sys.argv[2]))
"""
        child = subprocess.run([sys.executable, "-c", script, str(self.path), str(path)],
                               cwd=self.root, capture_output=True, timeout=30)
        self.assertEqual(child.returncode, 73, child.stderr)
        self.assertEqual(self.campaigns(), [])
        abandoned, = self.manual_root().glob(STAGING_PREFIX + "*")
        self.assertTrue((abandoned / "journal.sqlite").is_file())
        self.assertTrue((abandoned / "evidence").is_dir())
        recovered = import_observations(self.path, path)
        self.assertFalse(abandoned.exists())
        self.assertEqual(len(self.campaigns()), 1)
        self.assertTrue((recovered.directory / recovered.revisions[0].record["evidence_files"][0]["stored_path"]).is_file())

    def test_import_loads_the_current_study_while_holding_the_lock(self):
        @contextmanager
        def change_study(root, **kwargs):
            with writer_lock(root, **kwargs):
                self.write((BASE + ROW + SECOND).replace("Where do leaves emerge?", "A revised question"))
                yield
        with patch("vectorprobe.manual.publication.writer_lock", change_study):
            with self.assertRaisesRegex(StudyError, "prompt_text: substantive"):
                self.submit(self.row)
        self.assertEqual(self.campaigns(), [])

    def test_publication_checks_source_and_copy_again_after_writing_sqlite(self):
        ev = self.root / "ev"
        ev.mkdir()
        source = ev / "item"
        for staged in (False, True):
            source.write_bytes(b"original")
            def change(stage, study, run_id, batch, suffix, revisions):
                write_journal(stage, study, run_id, batch, suffix, revisions)
                pointer, = revisions[0].record["evidence_files"]
                target = stage / pointer["stored_path"] if staged else source
                target.write_bytes(b"changed")
            with self.subTest(staged=staged), patch("vectorprobe.manual.publication.write_journal", change):
                with self.assertRaisesRegex(StudyError, "row 2, evidence_files"):
                    self.submit(dict(self.row, evidence_files='["ev/item"]'))
            self.assertEqual(self.campaigns(), [])

    def test_interruption_after_rename_replays_the_committed_campaign(self):
        root = self.manual_root()
        def stop(directory):
            if directory == root:
                raise KeyboardInterrupt
        with patch("vectorprobe.manual.publication.sync_directory", side_effect=stop):
            with self.assertRaises(KeyboardInterrupt):
                self.submit(self.row)
        self.assertTrue(self.submit(self.row).replay)
        self.assertEqual(len(self.campaigns()), 1)

    def test_concurrent_replays_and_competing_corrections(self):
        def together(paths):
            gate = Barrier(2)
            def start(path):
                gate.wait(timeout=10)
                try:
                    return import_observations(self.path, path)
                except StudyError as exc:
                    return str(exc)
            with ThreadPoolExecutor(max_workers=2) as pool:
                return list(pool.map(start, paths))

        path = self.save([self.row])
        both = together([path, path])
        self.assertEqual({r.replay for r in both}, {False, True})
        self.assertEqual(both[0].directory, both[1].directory)
        old = both[0].revisions[0]
        files = []
        for i in (1, 2):
            correction = dict(self.row, supersedes=old.revision_id, notes=f"correction {i}")
            files.append(self.save([correction]).rename(self.root / f"correction{i}.csv"))
        results = together(files)
        [error] = [r for r in results if isinstance(r, str)]
        self.assertIn("no longer current", error)
        [winner] = [r for r in results if not isinstance(r, str)]
        self.assertEqual(winner.revisions[0].observation_id, old.observation_id)
        self.assertEqual(len(self.campaigns()), 2)
        self.assertEqual(set(History(self.campaigns()).current), {winner.revisions[0].revision_id})

    def test_import_preserves_reserved_paths_in_investigator_evidence(self):
        ev = self.root / "ev"
        ev.mkdir()
        old = Path(mkdtemp(prefix=STAGING_PREFIX, dir=ev))
        copies = old / "evidence"
        copies.mkdir()
        captured = copies / sha256(b"old").hexdigest()
        captured.write_bytes(b"old")
        unrelated = ev / (STAGING_PREFIX + "reserved")
        unrelated.mkdir()
        keeper = unrelated / "keep.txt"
        keeper.write_text("preserve", encoding="utf-8")
        for path in (captured, keeper):
            ref = path.relative_to(self.root).as_posix()
            with self.assertRaisesRegex(StudyError, "staging or reserved"):
                self.submit(dict(self.row, evidence_files=json.dumps([ref])))
        self.assertEqual(captured.read_bytes(), b"old")
        self.assertEqual(keeper.read_text("utf-8"), "preserve")
        self.assertEqual(self.campaigns(), [])

    def test_dispatch_entry_points_reject_a_manual_journal_before_writes(self):
        manual = self.submit(self.row).directory
        journal = manual / "journal.sqlite"
        before = journal.read_bytes()
        original_files = set(manual.iterdir())
        with forbid_provider_key_reads():
            for command in ("run", "validate", "estimate", "resume", "reconcile"):
                error = StringIO()
                with redirect_stderr(error):
                    self.assertEqual(main([command, str(manual)]), 2)
                self.assertIn("dispatch campaign is required", error.getvalue())
            error = StringIO()
            with redirect_stderr(error):
                self.assertEqual(main(["reconcile", str(manual), "--billing-evidence", str(self.root / "missing")]), 2)
            self.assertIn("dispatch campaign is required", error.getvalue())
            plan = replace(compile_plan(self.study_config), run_id=manual.name,
                           study=replace(self.study_config, output=manual.parent))
            with self.assertRaisesRegex(StudyError, "dispatch campaign"):
                publish(plan, self.fail, self.fail)
            with closing(sqlite3.connect(f"{journal.as_uri()}?mode=ro", uri=True)) as db:
                with self.assertRaisesRegex(StudyError, "dispatch campaign"):
                    admit(db, None, None, None, None, None)
        self.assertEqual(set(manual.iterdir()), original_files)
        self.assertEqual(journal.read_bytes(), before)

    def test_automatic_hyperlink_diagnostic_names_the_sheet_and_cell(self):
        path = self.root / "linked.xlsx"
        with xlsxwriter.Workbook(path, {"in_memory": True}) as book:
            sheet = book.add_worksheet("Observations")
            sheet.write_row(0, 0, HEADERS)
            for i, key in enumerate(HEADERS):
                sheet.write_string(1, i, self.row.get(key, ""))
            col = HEADERS.index("notes")
            sheet.write(1, col, "https://example.test/")
        message = self.cli("import", path, code=2)
        self.assertIn(f"Observations!{xl_col_to_name(col)}2", message)
        self.assertIn("Remove the hyperlink", message)
        self.assertEqual(self.campaigns(), [])
