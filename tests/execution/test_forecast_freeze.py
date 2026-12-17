"""Forecast receipts at the actual campaign dispatch boundary, using injected transports."""

from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from io import StringIO
import json
import sqlite3
from unittest.mock import Mock, patch

from tests.execution.test_knowledge import DIRECT, answer
from tests.support import ROW, SECOND, STUDY_HEADER, StudyCase, forbid_provider_key_reads
from tests.support.blueprint_models import DRAFT_STUDY, MODELS, write_draft_prices
from tests.support.campaigns import Interrupted, TestClock, interrupt, original_records, silent, unpack_campaign
from vectorprobe.auth.store import CredentialStore
from vectorprobe.cli import main
from vectorprobe.execution.adapter import TransportReceipt, fake_transport
from vectorprobe.execution.journal import connect, upgrade, writer_lock
from vectorprobe.execution.runner import publish, resume
from vectorprobe.knowledge import ledger
from vectorprobe.planning.planner import compile_plan
from vectorprobe.terminal_plan import _plan_summary


def read_forecasts(directory):
    with connect(directory, readonly=True) as db:
        return {r["forecast_id"]: r["payload"] for r in db.execute("SELECT * FROM forecasts ORDER BY forecast_id")}


def attempt_links(directory):
    with connect(directory, readonly=True) as db:
        return dict(db.execute("SELECT attempt_id, forecast_id FROM attempts ORDER BY rowid"))


def reply(request, *args, **kwargs):
    return answer(request)


BUDGET = '\n[budget]\nprice_catalog="prices.json"\n'
STUDY = DRAFT_STUDY + ROW + BUDGET


class ForecastFreezeTests(StudyCase):
    def setUp(self):
        super().setUp()
        write_draft_prices(self.root)
        self.enterContext(forbid_provider_key_reads())
        self.enterContext(patch.object(CredentialStore, "read", return_value={"openai": "test-only-key"}))
        self.enterContext(patch("vectorprobe.providers.direct.subprocess.run", side_effect=AssertionError))
        self.clock = TestClock()
        self.enterContext(patch("vectorprobe.execution.runner.Clock", return_value=self.clock))

    def plan(self, text=STUDY):
        plan = compile_plan(self.study(text))
        self.directory = plan.study.output / plan.run_id
        return plan

    def invoke(self, verb, *, machine=True):
        with redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
            rc = main([verb, str(self.path)] + (["--json"] if machine else []), dispatch=reply)
        self.assertEqual(rc, 0, err.getvalue())
        if machine:
            self.assertEqual(err.getvalue(), "")
            return json.loads(out.getvalue())
        return json.loads((self.directory / f"{verb}.summary.json").read_bytes())

    def check_report(self, report):
        ref = report["forecast"]
        row = json.loads(read_forecasts(self.directory)[ref["forecast_id"]])
        self.assertEqual(row["selected"], report["pricing"]["selected"])
        self.assertEqual(row["history_preview"], report["history_preview"])
        self.assertEqual([job["job_id"] for job in row["targets"]],
                         [job["job_id"] for job in report["history_preview"]["targets"]])
        self.assertEqual(row["balance"], report["pricing"]["balance"])
        self.assertEqual(row["calls"], report["eligible_calls"])
        self.assertEqual(row["run_id"], report["run_id"])
        self.assertEqual(row["command"], report["command"])
        self.assertEqual(row["revision"], report["results"]["revision"])
        for key, value in ref.items():
            if key != "forecast_id":
                self.assertEqual(row[key], value)
        return row

    def test_forecast_is_durable_before_dispatch(self):
        plan = self.plan()
        transient = TransportReceipt({"error": {"code": "server_error"}}, 500, billing_evidence={
            "kind": "measured_unbilled", "source": "fixture", "scope": "entire attempt"})
        send = Mock(side_effect=[transient, fake_transport(plan.cells[0].request["wire"])])
        markers = []

        def observe(point):
            if point not in ("after_prepared", "after_dispatch_marker"):
                return
            # A separate reader can see the commit before the scheduler submits work.
            with connect(self.directory, readonly=True) as db:
                forecast, = db.execute("SELECT * FROM forecasts")
                attempt = db.execute("SELECT * FROM attempts ORDER BY ordinal DESC").fetchone()
            self.assertEqual(send.call_count, attempt["ordinal"] - 1)
            if point == "after_prepared":
                self.assertIsNone(attempt["forecast_id"])
                return
            self.assertEqual(attempt["state"], "dispatched")
            self.assertEqual(attempt["forecast_id"], forecast["forecast_id"])
            self.assertLessEqual(datetime.fromisoformat(forecast["frozen_at"]).timestamp(), attempt["dispatched_at"])
            markers.append(forecast["payload"])

        self.assertEqual(publish(plan, send, silent, fault=observe), {"answered": 1})
        self.assertEqual(len(markers), 2)
        self.assertEqual(markers[0], markers[1])
        record = json.loads(markers[0])
        self.assertEqual((record["origin"], record["calls"]), ("pre_dispatch", 1))
        self.assertEqual(record["scope"], "one_dispatch_per_selected_job")
        target, = record["targets"]
        self.assertEqual(target["job_id"], plan.cells[0].admission.job_id)
        self.assertEqual(target["active_request_digest"], plan.cells[0].admission.request_digest)
        self.assertEqual(target["estimated_usd"], record["estimated_usd"])
        self.assertNotIn("Where do leaves", markers[0])

    def test_resume_freezes_actual_selected_work(self):
        plan = self.plan()
        publish(plan, Mock(side_effect=TimeoutError("lost")), silent)
        first, = attempt_links(self.directory)
        send = Mock(side_effect=fake_transport)
        resume(self.directory, send, silent)
        with self.assertRaises(Interrupted):
            resume(self.directory, send, silent, resend=True, fault=interrupt("after_prepared"))
        _, prepared = attempt_links(self.directory)
        resume(self.directory, send, silent)
        self.assertIsNone(attempt_links(self.directory)[prepared])
        send.assert_not_called()
        resume(self.directory, send, silent, resend=True)
        send.assert_called_once()
        records = read_forecasts(self.directory)
        initial, idle, interrupted, held, active = records
        for key in idle, held:
            row = json.loads(records[key])
            self.assertEqual((row["targets"], row["calls"], row["replacements"]), ([], 0, 0))
        for key, expected in ((interrupted, None), (active, prepared)):
            row = json.loads(records[key])
            self.assertTrue(row["resend_unknown"])
            self.assertEqual(row["replacements"], 1)
            target, = row["targets"]
            self.assertEqual(target["resend_of_attempt_id"], first)
            self.assertEqual(target["prepared_attempt_id"], expected)
        self.assertEqual(attempt_links(self.directory), {first: initial, prepared: active})

    def test_retry_unsupported_records_replacement_and_held_job_in_order(self):
        provider = f'[providers.mistral]\nmodels=["{MODELS["mistral"]}"]\n'
        plan = self.plan(STUDY_HEADER + provider + ROW + BUDGET + "[run]\nreasoning=[false]\nrepetitions=2\n")
        reject = TransportReceipt({"code": "unsupported_parameter", "param": "reasoning_effort",
                                   "message": "Unsupported input."}, 400)
        publish(plan, Mock(return_value=reject), silent)
        previous, = attempt_links(self.directory)
        resume(self.directory, fake_transport, silent)
        resume(self.directory, fake_transport, silent, retry_unsupported=True)
        _, idle, active = map(json.loads, read_forecasts(self.directory).values())
        self.assertEqual(idle["targets"], [])
        self.assertTrue(active["retry_unsupported"])
        self.assertEqual([t["job_id"] for t in active["targets"]], [c.admission.job_id for c in plan.cells])
        self.assertEqual([t["reason"] for t in active["targets"]], ["retry_unsupported", "attempt_unsupported"])
        self.assertEqual(active["targets"][0]["resend_of_attempt_id"], previous)

    def test_forecast_fault_sends_zero_calls(self):
        plan = self.plan(STUDY + SECOND)
        send = Mock(side_effect=fake_transport)
        with self.assertRaises(Interrupted):
            publish(plan, send, silent, fault=interrupt("before_forecast_commit"))
        send.assert_not_called()
        self.assertEqual(read_forecasts(self.directory), {})
        self.assertEqual(attempt_links(self.directory), {})

        def stop_second(point):
            if point == "after_prepared" and send.call_count == 1:
                raise Interrupted(point)

        with self.assertRaises(Interrupted):
            resume(self.directory, send, silent, fault=stop_second)
        send.assert_called_once()
        send.reset_mock()
        frozen = read_forecasts(self.directory)
        with writer_lock(self.directory), connect(self.directory) as db, db:
            prior = original_records(db)
            db.execute("""CREATE TRIGGER fail_freeze BEFORE INSERT ON forecasts
                          BEGIN SELECT RAISE(ABORT, 'forecast write failed'); END""")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "forecast write failed"):
            resume(self.directory, send, silent)
        send.assert_not_called()
        self.assertEqual(read_forecasts(self.directory), frozen)
        with writer_lock(self.directory), connect(self.directory) as db, db:
            self.assertEqual(original_records(db), prior)
            db.execute("DROP TRIGGER fail_freeze")
        self.assertEqual(resume(self.directory, send, silent)[1], {"answered": 2})
        send.assert_called_once()
        self.assertEqual(len(set(attempt_links(self.directory).values())), 2)

    def change_prices(self):
        path = self.root / "prices.json"
        catalog = json.loads(path.read_bytes())
        catalog["version"] = "fixture-2"
        catalog["entries"][0]["usd_per_million"]["output"] = "40"
        path.write_text(json.dumps(catalog), encoding="utf-8")

    def test_forecast_survives_new_history_and_prices(self):
        self.plan(DIRECT + 'key="history"\n')
        self.invoke("run")
        self.clock.sleep(2)
        self.plan(DIRECT)
        with patch("vectorprobe.study_commands._plan_summary", wraps=_plan_summary) as display:
            saved = self.invoke("run", machine=False)
        row = self.check_report(saved)
        self.assertEqual(display.call_args.args[0]["pricing"]["selected"], row["selected"])
        self.assertEqual(row["history_count"], 1)
        self.assertEqual(datetime.fromisoformat(row["history_cutoff"]), datetime.fromtimestamp(1002, timezone.utc))
        self.assertEqual(row["targets"][0]["basis"]["expected_output"], 17)
        self.assertEqual(row["selected"]["groups"][0]["expected_output"], 17)
        initial = read_forecasts(self.directory)
        summary = (self.directory / "run.summary.json").read_bytes()
        self.change_prices()
        self.clock.sleep(1)
        self.plan(DIRECT + SECOND)
        for verb in ("validate", "estimate"):
            self.assertNotIn("forecast", self.invoke(verb))
        self.assertEqual(read_forecasts(self.directory), initial)
        later = self.check_report(self.invoke("run"))
        self.assertEqual((later["history_count"], later["calls"]), (2, 1))
        self.assertNotEqual(later["history_digest"], row["history_digest"])
        self.assertNotEqual(later["catalog_digest"], row["catalog_digest"])
        self.assertNotEqual(later["estimated_usd"], row["estimated_usd"])
        self.assertEqual((self.directory / "run.summary.json").read_bytes(), summary)
        self.assertEqual(read_forecasts(self.directory)[saved["forecast"]["forecast_id"]], next(iter(initial.values())))

    def test_failed_preflight_display_still_dispatches_with_the_saved_forecast(self):
        self.plan(DIRECT)
        with patch("vectorprobe.study_commands._plan_summary", side_effect=OSError("closed pipe")) as display:
            saved = self.invoke("run", machine=False)
        display.assert_called_once()
        self.check_report(saved)
        self.assertEqual(saved["results"]["counts"], {"answered": 1})
        self.assertEqual(list(attempt_links(self.directory).values()), [saved["forecast"]["forecast_id"]])

    def test_prepared_reservation_keeps_its_original_tariff(self):
        plan = self.plan(DIRECT)
        with self.assertRaises(Interrupted):
            publish(plan, None, silent, dispatch=reply, fault=interrupt("after_prepared"))
        with connect(self.directory, readonly=True) as db:
            exposure, = db.execute("SELECT * FROM exposures")
        self.assertEqual(exposure["state"], "reserved")
        self.change_prices()
        publish(self.plan(DIRECT), None, silent, dispatch=reply)
        send = Mock(side_effect=reply)
        with self.assertRaises(Interrupted):
            resume(self.directory, None, silent, dispatch=send, fault=interrupt("before_forecast_commit"))
        send.assert_not_called()
        with connect(self.directory, readonly=True) as db:
            self.assertEqual(db.execute("SELECT * FROM exposures").fetchone(), exposure)
        row = self.check_report(self.invoke("resume"))
        self.assertEqual((row["catalog"], row["calls"], row["prepared_calls"]), ("fixture-2", 1, 1))
        target, = row["targets"]
        self.assertGreater(row["revision"], exposure["pricing_revision"])
        self.assertEqual(target["prepared_attempt_id"], exposure["attempt_id"])
        self.assertEqual(target["price_snapshot"], json.loads(exposure["price_snapshot"]))
        self.assertEqual(target["pricing_revision"], exposure["pricing_revision"])
        self.assertEqual(row["history_preview"]["groups"][0]["price_version"], target["price_snapshot"]["version"])
        self.assertEqual(attempt_links(self.directory), {exposure["attempt_id"]: max(read_forecasts(self.directory))})

    def test_cutoff_excludes_future_history_and_unavailable_is_distinct(self):
        self.plan(DIRECT + 'key="future"\n')
        self.clock.sleep(10)
        self.invoke("run")
        self.clock.t = 1000
        self.plan(DIRECT)
        row = self.check_report(self.invoke("run"))
        self.assertEqual(row["history_count"], 0)
        self.assertTrue(row["history_available"])
        self.assertIsNone(row["targets"][0]["basis"]["learned_tokens"])
        self.plan(DIRECT + SECOND)
        with patch.object(ledger, "read_local", side_effect=OSError):
            report = self.invoke("run")
        missing = self.check_report(report)
        self.assertFalse(missing["history_available"])
        self.assertIsNone(missing["history_digest"])
        self.assertTrue(report["warnings"])

    def test_upgrade_is_atomic_and_legacy_attempts_have_no_invented_link(self):
        _, directory = unpack_campaign("interrupted", self.root / "legacy")
        with writer_lock(directory), connect(directory) as db:
            before = list(db.execute("SELECT job_id, attempt_id FROM attempts"))
            self.assertEqual(len(before), 2)
            db.set_authorizer(lambda action, *_: sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_ALTER_TABLE
                              else sqlite3.SQLITE_OK)
            with self.assertRaises(sqlite3.DatabaseError):
                upgrade(db, "fake")
            db.set_authorizer(None)
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 2)
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='forecasts'").fetchone())
        resume(directory, fake_transport, silent)
        with connect(directory, readonly=True) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 5)
            self.assertEqual(list(db.execute("SELECT job_id, attempt_id FROM attempts WHERE forecast_id IS NULL")), before)
            self.assertEqual(list(db.execute("PRAGMA foreign_key_check")), [])
        key, = read_forecasts(directory)
        self.assertEqual(list(attempt_links(directory).values()), [None, None, key])
