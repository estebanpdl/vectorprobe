"""Exercise the offline CLI against saved campaign and private ledger bytes."""

from contextlib import contextmanager, redirect_stderr, redirect_stdout
from hashlib import sha256
from io import StringIO
import json
import os
import shutil
from unittest.mock import Mock, patch

from tests.execution.test_knowledge import DIRECT, answer, reject
from tests.support import StudyCase, forbid_provider_key_reads
from tests.support.blueprint_models import DRAFT_MODEL, write_draft_prices
from tests.support.campaigns import Interrupted, TestClock, interrupt, silent
from vectorprobe.auth import protection
from vectorprobe.auth.store import CredentialStore
from vectorprobe.cli import main
from vectorprobe.evidence.search_evidence import reported_search_queries
from vectorprobe.execution.adapter import fake_transport
from vectorprobe.execution.journal import connect, writer_lock
from vectorprobe.execution.runner import publish
from vectorprobe.knowledge import ledger
from vectorprobe.knowledge.observations import received_view, timestamp
from vectorprobe.planning.planner import compile_plan


def hashes(directory):
    return {p.relative_to(directory): sha256(p.read_bytes()).hexdigest()
            for p in directory.rglob("*") if p.is_file()}


def copy_campaign(source, target, *, ignore=None):
    # copytree alone does not preserve the campaign's private Windows ACL.
    protection.create_private_directory(target)
    return shutil.copytree(source, target, dirs_exist_ok=True, ignore=ignore)


class BackfillTests(StudyCase):
    def setUp(self):
        super().setUp()
        write_draft_prices(self.root)
        self.enterContext(forbid_provider_key_reads())
        self.enterContext(patch.object(CredentialStore, "read", side_effect=AssertionError))
        self.enterContext(patch("vectorprobe.providers.direct.subprocess.run", side_effect=AssertionError))
        self.store = self.root / "target"
        self.file = self.store / "knowledge" / "observations.jsonl"
        os.environ["VECTORPROBE_HOME"] = str(self.store)

    def campaign(self, key="original", *, repetitions=1, when=1000, stop=None, fixture=False, live=False):
        home = self.store if live else self.root / f"original-{key}"
        with patch.object(protection, "home_path", return_value=home), \
                patch.object(CredentialStore, "read", return_value={"openai": "test-only-key"}):
            plan = compile_plan(self.study(DIRECT + f'key="{key}"\nrepetitions={repetitions}\n'))
            clock = TestClock()
            clock.t = when
            reply = answer(plan.cells[0].request)
            if fixture:
                reply["transport_mode"] = "fake"
            dispatch = Mock(return_value=reply)
            if stop:
                with self.assertRaises(Interrupted):
                    publish(plan, fake_transport, silent, clock=clock, dispatch=dispatch, fault=interrupt(stop))
            else:
                publish(plan, fake_transport, silent, clock=clock, dispatch=dispatch)
            return plan.study.output / plan.run_id, ledger.read_attempts()

    def invoke(self, *args, code=0, machine=True):
        argv = ["knowledge", "backfill", *map(str, args)] + (["--json"] if machine else [])
        with redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
            result = main(argv, dispatch=Mock(side_effect=AssertionError))
        self.assertEqual(result, code, err.getvalue())
        if not out.getvalue() and code:
            return err.getvalue()
        self.assertEqual(err.getvalue(), "")
        self.assertNotIn("Offline fixture response", out.getvalue())
        return json.loads(out.getvalue()) if machine else out.getvalue()

    def failed_search(self, key, query, echo):
        plan = compile_plan(self.study(DIRECT + f'key="{key}"\nweb_search=[true]\n'))
        response = reject(dict(code="unsupported_parameter", type="invalid_request_error",
                               message=f'Search failed for "{echo}"'))
        response["raw_response"]["output"] = [dict(id="search", type="web_search_call", status="failed",
                                                   action=dict(type="search", query=query))]
        with patch.object(CredentialStore, "read", return_value={"openai": "test-only-key"}):
            publish(plan, None, silent, clock=TestClock(), dispatch=Mock(return_value=response))
        directory = plan.study.output / plan.run_id
        body = json.loads((directory / "attempts.jsonl").read_bytes())["raw_response"]
        self.assertEqual(reported_search_queries("openai", body)[0]["query"], query)
        self.assertEqual(body["error"], response["raw_response"]["error"])
        return directory

    def test_failed_search_diagnostic_stays_in_receipt_on_write_backfill_and_export(self):
        query = "silverpine brookstone westgate"
        for key, echo in (("full", query), ("partial", "brookstone")):
            with self.subTest(key=key):
                source = self.root / f"source-{key}"
                with patch.object(protection, "home_path", return_value=source):
                    directory = self.failed_search(key, query, echo)
                    live = (source / "knowledge" / "observations.jsonl").read_bytes()
                target = self.root / f"target-{key}"
                with patch.object(protection, "home_path", return_value=target):
                    self.assertEqual(self.invoke(directory)["added"], 1)
                    replay = (target / "knowledge" / "observations.jsonl").read_bytes()
                    exchange = self.root / f"{key}.json"
                    self.assertEqual(ledger.export_file(exchange), 1)
                self.assertEqual(json.loads(live), json.loads(replay))
                self.assertEqual(json.loads(live)["version"], 2)
                view, = json.loads(exchange.read_bytes())["observations"]
                self.assertEqual(view["version"], 1)
                self.assertEqual(view, received_view(json.loads(live)))
                self.assertEqual(view["error"], dict(code="unsupported_parameter", type="invalid_request_error"))
                for raw in (live, replay, exchange.read_bytes()):
                    for word in query.split():
                        self.assertNotIn(word.encode(), raw)

    def test_saved_diagnostics_are_ignored_in_both_versions_and_on_import(self):
        marker = "winterfern"
        directory = self.failed_search("legacy", marker, marker)
        original, = ledger.read_attempts()
        for version, row in ((1, received_view(original)), (2, original)):
            with self.subTest(version=version):
                legacy = row | {"error": row["error"] | {"message": marker}}
                raw = (json.dumps(legacy) + "\n").encode()
                self.file.write_bytes(raw)
                path = self.root / f"saved-{version}.json"
                self.assertEqual(ledger.export_file(path), 1)
                self.assertEqual(self.file.read_bytes(), raw)
                self.assertNotIn(marker.encode(), path.read_bytes())
                self.assertEqual(received_view(legacy), received_view(original))
                self.assertEqual(ledger.import_file(path), 0)
                report = self.invoke(directory)
                self.assertEqual((report["conflicts"], report["upgraded"]), (0, int(version == 1)))
                self.assertEqual(ledger.read_attempts(), [original])

        unsafe = received_view(original) | {"error": dict(message=marker, code=marker, type=marker)}
        payload = json.loads(path.read_bytes()) | {"observations": [unsafe]}
        path.write_text(json.dumps(payload), encoding="utf-8")
        destination = self.root / "imported"
        with patch.object(protection, "home_path", return_value=destination):
            self.assertEqual(ledger.import_file(path), 1)
            self.assertNotIn(marker.encode(), (destination / "knowledge" / "observations.jsonl").read_bytes())
            self.assertEqual(ledger.read()[0]["error"], dict(code=None, type=None))

    def test_backfill_dry_run_and_replay(self):
        directory, rows = self.campaign(repetitions=2)
        copy = copy_campaign(directory, self.root / "copy")
        (copy / "attempts.jsonl").write_text("stale projection", encoding="utf-8")
        paths = [self.path, directory, copy, copy]
        before = [hashes(directory), hashes(copy)]
        dry = self.invoke(*paths, "--dry-run")
        self.assertFalse(self.store.exists())
        self.assertIn("--exclude-attempt", dry["notice"])
        self.assertEqual([entry["path"] for entry in dry["inputs"]], list(map(str, paths)))
        self.assertEqual((dry["would_add"], dry["added"], dry["accepted"]), (2, 0, 2))
        campaign, = dry["campaigns"]
        self.assertEqual((campaign["campaign"], campaign["cells"], campaign["query_ids"]), (directory.name, 2, 1))
        self.assertEqual(campaign["providers"], {"openai": 2})
        self.assertEqual(campaign["dispositions"], {"answered": 2})
        self.assertEqual(campaign["answer_charge_kinds"], {rows[0]["attempt"]["charge_kind"]: 2})

        source = dict(sha256="a" * 64, imported_at=timestamp(100))
        ledger.append([received_view(rows[0])], provenance=source)
        initial = hashes(self.store)
        dry = self.invoke(*paths, "--dry-run")
        self.assertEqual((dry["would_add"], dry["would_upgrade"]), (1, 1))
        self.assertIn("Older deletions", self.invoke(directory, "--dry-run", machine=False))
        self.assertEqual(hashes(self.store), initial)
        result = self.invoke(*paths)
        self.assertEqual((result["added"], result["upgraded"], result["conflicts"]), (1, 1, 0))
        protection.check_private(self.file)
        self.assertEqual(ledger.read_attempts(), [rows[0] | {"imports": [source]}, rows[1]])
        saved = hashes(self.store)
        again = self.invoke(copy, directory)
        self.assertEqual((again["existing"], again["added"], again["upgraded"]), (2, 0, 0))
        self.assertEqual(saved, hashes(self.store))
        self.assertEqual([hashes(directory), hashes(copy)], before)

    def test_backfill_refuses_busy_campaign_without_writing_sources_or_store(self):
        self.campaign("prior", live=True)
        ready, _ = self.campaign("ready")
        busy, _ = self.campaign("busy", stop="after_dispatch_marker")
        paths = (ready, busy, self.store)
        before = list(map(hashes, paths))
        with writer_lock(busy, existing=True):
            for flags in ([], ["--dry-run"]):
                error = self.invoke(ready, busy, *flags, code=2)
                self.assertIn("Campaign is busy", error)
        self.assertEqual(list(map(hashes, paths)), before)
        preview = self.invoke(ready, busy, "--dry-run")
        self.assertEqual(preview["dispositions"], {"answered": 1, "outcome_unknown": 1})

    def test_backfill_conflict_leaves_store_intact(self):
        directory, rows = self.campaign(repetitions=2)
        copy = copy_campaign(directory, self.root / "copy")
        with connect(copy) as db, db:
            db.execute("UPDATE attempts SET observed_at=123 WHERE ordinal=1 AND attempt_id=?", (rows[1]["receipt"],))
        before = hashes(copy)
        self.assertEqual(self.invoke(directory, copy, code=2)["conflicts"], 1)
        self.assertFalse(self.store.exists())
        self.assertEqual(hashes(copy), before)
        ledger.append([rows[1] | {"observed_at": timestamp(321)}])
        with self.file.open("ab") as target:
            target.write(b'{"partial":')
        previous = hashes(self.store)
        for flags in (["--dry-run"], []):
            report = self.invoke(directory, *flags, "--exclude-attempt", "a" * 64, code=2)
            self.assertEqual((report["would_add"], report["added"], report["conflicts"]), (1, 0, 1))
            self.assertFalse(report["applied"])
            self.assertEqual(hashes(self.store), previous)
        self.assertIn("attempt ID", self.invoke(directory, "--exclude-attempt", "oops", code=2))
        self.assertEqual(hashes(self.store), previous)

    def test_backfill_reads_legacy_wal_snapshot(self):
        directory, (original,) = self.campaign()
        with connect(directory) as db, db:
            for name in ("reservation_usd", "price_snapshot", "pricing_revision", "accounting"):
                db.execute("ALTER TABLE exposures DROP COLUMN " + name)
            db.execute("PRAGMA user_version=1")
            attempt = tuple(db.execute("SELECT * FROM attempts").fetchone())
            exposure = tuple(db.execute("SELECT * FROM exposures WHERE attempt_id IS NOT NULL").fetchone())
            db.execute("DELETE FROM exposures")
            db.execute("DELETE FROM attempts")
        with connect(directory) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM attempts").fetchone()[0], 0)
            db.execute("PRAGMA wal_autocheckpoint=0")
            for table, values in (("attempts", attempt), ("exposures", exposure)):
                db.execute(f"INSERT INTO {table} VALUES ({','.join('?' for _ in values)})", values)
            db.commit()
            db.execute("UPDATE attempts SET observed_at=123")
            self.assertGreater((directory / "journal.sqlite-wal").stat().st_size, 0)
            # Windows locks parts of a live shared-memory index. Freeze a
            # WAL-only receipt with a stale index and hash every input byte.
            frozen = copy_campaign(directory, self.root / "legacy", ignore=shutil.ignore_patterns("*-shm"))
            (frozen / "journal.sqlite-shm").write_bytes(bytes(32768))
            dry = self.invoke(directory, "--dry-run")
            self.assertEqual(dry["would_add"], 1)
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 1)
        before = hashes(frozen)
        dry = self.invoke(frozen, "--dry-run")
        self.assertEqual(dry["inputs"][0]["format"], 1)
        self.assertEqual(dry["would_add"], 1)
        self.assertFalse(self.store.exists())
        self.assertEqual(self.invoke(frozen)["added"], 1)
        self.assertEqual(hashes(frozen), before)
        original["attempt"]["pricing_revision"] = None
        self.assertEqual(ledger.read_attempts(), [original])

    def test_backfill_respects_forgotten_scope(self):
        old, (first,) = self.campaign()
        self.assertEqual(self.invoke(old)["added"], 1)
        other = first | {"model": "another-model", "receipt": "c" * 64}
        ledger.append([other])
        with patch("vectorprobe.knowledge.exclusions.timestamp", return_value=timestamp(2000)):
            self.assertEqual(ledger.forget("openai", DRAFT_MODEL), 1)
        new, _ = self.campaign("newer", when=3000, live=True)
        newer, (last,) = self.campaign("later", when=4000)
        report = self.invoke(old, new, newer)
        self.assertEqual(report["exclusions"], {"forgotten": 1, "explicit": 0})
        self.assertEqual((report["added"], report["existing"]), (1, 1))
        self.assertEqual(ledger.read_attempts()[0], other)
        self.assertEqual(ledger.read_attempts()[-1], last)
        self.assertEqual(ledger.export_file(self.root / "export.json"), 3)
        self.assertEqual(ledger.forget(None, None), 3)
        self.assertEqual(self.invoke(old, new, newer)["exclusions"]["forgotten"], 3)
        self.assertEqual(ledger.read_attempts(), [])

    def test_explicit_first_backfill_exclusions_persist_and_stay_private(self):
        directory, rows = self.campaign(repetitions=2)
        flags = ["--exclude-attempt", rows[0]["receipt"]] * 2
        dry = self.invoke(directory, *flags, "--dry-run")
        self.assertEqual((dry["would_exclude_ids"], dry["exclusions"]["explicit"]), (1, 1))
        self.assertFalse(self.store.exists())
        self.assertEqual(self.invoke(directory, *flags)["new_exclusions"], 1)
        again = self.invoke(directory)
        self.assertEqual((again["exclusions"]["explicit"], again["added"]), (1, 0))
        self.assertEqual(ledger.read_attempts(), [rows[1]])
        target = self.root / "export.json"
        self.assertEqual(ledger.export_file(target), 1)
        self.assertNotIn(rows[0]["receipt"], target.read_text("utf-8"))
        self.assertEqual(ledger.forget("openai", "missing"), 0)
        self.assertEqual(self.invoke(directory)["exclusions"]["explicit"], 1)

    def test_recover_only_on_copy_and_skip_unmarked_attempts_and_fixtures(self):
        prepared, _ = self.campaign("prepared", stop="after_prepared")
        marker, _ = self.campaign("marker", stop="after_dispatch_marker")
        received, _ = self.campaign("received", stop="after_receipt")
        fixture, _ = self.campaign("fixture", fixture=True)
        paths = [prepared, marker, received, fixture]
        before = list(map(hashes, paths))
        report = self.invoke(*paths, "--dry-run")
        self.assertFalse(self.store.exists())
        self.assertEqual(report["skipped"], {"prepared": 1, "fixture": 1})
        self.assertEqual(report["dispositions"], {"outcome_unknown": 1, "answered": 1})
        self.assertEqual(self.invoke(*paths)["added"], 2)
        self.assertEqual(self.invoke(*paths)["added"], 0)
        self.assertEqual(list(map(hashes, paths)), before)
        missing, answer_row = ledger.read_attempts()
        self.assertEqual(missing["observed_at"], timestamp(1000))
        self.assertEqual(ledger.read(), [received_view(answer_row)])

    def test_unstable_snapshot_and_late_invalid_input_never_publish(self):
        directory, _ = self.campaign()
        invalid = self.root / "empty"
        invalid.mkdir()
        self.assertIn("No campaign journal", self.invoke(directory, invalid, code=2))
        self.assertFalse(self.store.exists())
        with patch("vectorprobe.knowledge.journals._digest", side_effect=[b"first", b"changed"]):
            self.assertIn("changed while copying", self.invoke(directory, code=2))
        self.assertFalse(self.store.exists())

    def test_apply_observes_a_forget_between_snapshot_and_lock(self):
        directory, _ = self.campaign()
        lock = protection.private_lock

        @contextmanager
        def intervening_forget(path, *, busy):
            with patch.object(protection, "private_lock", lock):
                self.assertEqual(ledger.forget("openai", None), 0)
            with lock(path, busy=busy):
                yield

        with patch.object(protection, "private_lock", intervening_forget):
            report = self.invoke(directory)
        self.assertEqual((report["added"], report["exclusions"]["forgotten"]), (0, 1))
        self.assertEqual(ledger.read_attempts(), [])

    def test_successful_apply_recovers_a_torn_tail_once(self):
        directory, rows = self.campaign(repetitions=2)
        ledger.append(rows[:1])
        with self.file.open("ab") as stream:
            stream.write(b'{"partial":"\xe2\x80')
        before = hashes(self.store)
        self.assertEqual(self.invoke(directory, "--dry-run")["would_add"], 1)
        self.assertEqual(hashes(self.store), before)
        self.assertEqual(self.invoke(directory)["added"], 1)
        self.assertEqual(ledger.read_attempts(), rows)
        self.assertTrue(ledger.read_for_display()[1])
        self.assertFalse(ledger.read_for_display()[1])
