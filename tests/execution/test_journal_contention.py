import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Event
from unittest.mock import Mock, patch

from vectorprobe.execution import attempts, runner
from vectorprobe.execution.adapter import fake_transport
from vectorprobe.execution.campaign import preview
from vectorprobe.execution.journal import connect
from vectorprobe.planning.planner import compile_plan
from vectorprobe.execution.runner import publish, resume
from vectorprobe.configuration.schema import StudyError
from tests.support import BASE, ROW, StudyCase
from tests.support.campaigns import Interrupted, interrupt, records, silent


class JournalContentionTests(StudyCase):
    def setUp(self):
        super().setUp()
        self.plan = compile_plan(self.study(BASE + ROW + "[operations]\nmax_attempts=1\n"))
        self.directory = self.plan.study.output / self.plan.run_id

    @contextmanager
    def pending_call(self):
        called, deliver = Event(), Event()

        def respond(wire):
            called.set()
            if not deliver.wait(10):
                raise AssertionError("test did not release the transport")
            return fake_transport(wire)

        transport = Mock(side_effect=respond)
        with ThreadPoolExecutor(max_workers=1) as pool:
            run = pool.submit(publish, self.plan, transport, silent)
            try:
                self.assertTrue(called.wait(10))
                yield deliver, run
            finally:
                deliver.set()
        transport.assert_called_once()

    def assert_answer_survives_resume(self):
        unused = Mock(side_effect=AssertionError("unexpected second dispatch"))
        self.assertEqual(resume(self.directory, unused, silent)[1], {"answered": 1})
        unused.assert_not_called()
        attempt, = records(self.directory, "attempts.jsonl")
        result, = records(self.directory)
        self.assertEqual((attempt["ordinal"], attempt["state"], attempt["status"]), (1, "finished", "answered"))
        self.assertEqual(attempt["raw_response"], fake_transport(attempt["raw_request"]))
        self.assertEqual((result["attempt_id"], result["outstanding_exposure"]), (attempt["attempt_id"], []))
        self.assertEqual((attempt["exposure"], attempt["reservation_usd"], attempt["cost_kind"]),
                         ("uncharged", "0", "fixture"))
        self.assertEqual((result["status"], result["answer"]), ("answered", "Offline fixture response."))

    def test_open_read_snapshot_spans_transport_and_receipt_commit(self):
        with self.pending_call() as (deliver, run), connect(self.directory, readonly=True) as reader:
            query = "SELECT state, observation FROM attempts"
            self.assertEqual(tuple(reader.execute(query).fetchone()), ("dispatched", None))
            deliver.set()
            self.assertEqual(run.result(timeout=10), {"answered": 1})
            self.assertEqual(tuple(reader.execute(query).fetchone()), ("dispatched", None))
            self.assertEqual(reader.execute("PRAGMA journal_mode").fetchone()[0], "wal")
            with connect(self.directory, readonly=True) as fresh:
                row = fresh.execute("SELECT state, outcome FROM attempts").fetchone()
                self.assertEqual((row["state"], json.loads(row["outcome"])["status"]), ("finished", "answered"))
                with self.assertRaises(sqlite3.OperationalError) as denied:
                    fresh.execute("DELETE FROM attempts")
                self.assertEqual(denied.exception.sqlite_errorcode, sqlite3.SQLITE_READONLY)
        self.assert_answer_survives_resume()

    def test_conflicting_writer_retries_the_same_captured_receipt_until_release(self):
        busy = Event()
        observations = []
        receive = attempts.receive

        def record(db, attempt_id, observed, received, latency, started):
            db.execute("PRAGMA busy_timeout=0")
            self.assertEqual(db.execute("PRAGMA synchronous").fetchone()[0], 2)
            observations.append((attempt_id, observed, received, latency, started))
            try:
                return receive(db, attempt_id, observed, received, latency, started)
            except sqlite3.OperationalError as exc:
                self.assertEqual(exc.sqlite_errorcode & 0xFF, sqlite3.SQLITE_BUSY)
                if len(observations) == 2:
                    busy.set()
                raise

        with patch.object(attempts, "receive", record), self.pending_call() as (deliver, run):
            with connect(self.directory) as writer:
                writer.execute("BEGIN IMMEDIATE")
                deliver.set()
                self.assertTrue(busy.wait(10), "two real SQLite write attempts should encounter BUSY")
                self.assertEqual(writer.execute("SELECT state FROM attempts").fetchone()[0], "dispatched")
            self.assertEqual(run.result(timeout=10), {"answered": 1})
        self.assertGreaterEqual(len(observations), 3)
        self.assertTrue(all(entry == observations[0] for entry in observations))
        self.assert_answer_survives_resume()

    def test_connection_setup_busy_retries_but_unrelated_storage_errors_propagate(self):
        def fail(code):
            error = sqlite3.OperationalError("injected storage error")
            error.sqlite_errorcode = code
            return error

        # The campaign connection is already open when the transport returns.
        with self.pending_call() as (deliver, run):
            with patch.object(runner, "connect", side_effect=[fail(sqlite3.SQLITE_BUSY_RECOVERY),
                                                             connect(self.directory)]) as opens:
                deliver.set()
                self.assertEqual(run.result(timeout=10), {"answered": 1})
                self.assertEqual(opens.call_count, 2)
        self.assert_answer_survives_resume()

        other = compile_plan(self.study(BASE + ROW + "[run]\nkey='disk-error'\n"))
        transport = Mock(side_effect=fake_transport)
        with patch.object(attempts, "receive", side_effect=[fail(sqlite3.SQLITE_FULL),
                                                            AssertionError("permanent error retried")]) as writes:
            with self.assertRaises(sqlite3.OperationalError) as caught:
                publish(other, transport, silent)
        self.assertEqual(caught.exception.sqlite_errorcode, sqlite3.SQLITE_FULL)
        writes.assert_called_once()
        transport.assert_called_once()

    def test_rollback_journal_upgrades_only_after_accepting_the_campaign(self):
        with self.assertRaises(Interrupted):
            publish(self.plan, fake_transport, silent, fault=interrupt("after_admission"))
        with connect(self.directory) as writer:
            self.assertEqual(writer.execute("PRAGMA journal_mode=DELETE").fetchone()[0], "delete")
        self.assertEqual(preview(self.plan).comparison.matched, 1)
        changed = compile_plan(self.study(BASE + ROW.replace("leaves", "buds")))
        with self.assertRaisesRegex(StudyError, "overlapping"):
            publish(changed, Mock(side_effect=AssertionError), silent)
        with connect(self.directory, readonly=True) as reader:
            self.assertEqual(reader.execute("PRAGMA journal_mode").fetchone()[0], "delete")
        transport = Mock(side_effect=fake_transport)
        self.assertEqual(resume(self.directory, transport, silent)[1], {"answered": 1})
        transport.assert_called_once()
        with connect(self.directory, readonly=True) as reader:
            self.assertEqual(reader.execute("PRAGMA journal_mode").fetchone()[0], "wal")
        self.assert_answer_survives_resume()
