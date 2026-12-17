"""Offline, dispatch-linked accuracy, recent campaign windows and review eligibility."""

from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from io import StringIO
import json
from unittest.mock import Mock, patch

from tests.execution.test_knowledge import DIRECT, answer
from tests.support import ROW, StudyCase, forbid_provider_key_reads
from tests.support.billing import paired_receipt
from tests.support.blueprint_models import DRAFT_STUDY, MODELS, write_draft_prices
from tests.support.campaigns import TestClock, silent, unpack_campaign
from tests.support.providers import BODIES
from vectorprobe.accounting.accuracy import Cell, Charge, summarize
from vectorprobe.accounting.reconcile import reconcile
from vectorprobe.auth.store import CredentialStore
from vectorprobe.cli import main
from vectorprobe.execution.adapter import TransportReceipt, fake_transport
from vectorprobe.execution.campaign import read_campaign
from vectorprobe.execution.forecast_accuracy import FILE, accuracy
from vectorprobe.execution.journal import connect, writer_lock
from vectorprobe.execution.runner import publish, resume
from vectorprobe.knowledge import ledger
from vectorprobe.knowledge.accuracy import recent
from vectorprobe.planning.planner import compile_plan
from vectorprobe.reporting.exports import reproject_campaign


def reported(request, *args, **kwargs):
    return answer(request) | {"reported_charge": dict(amount="0.005", currency="USD", source="fixture")}


def cell(key, *charges, stopped=False, point="1.00"):
    entries = tuple(Charge(str(i), kind, Decimal(cost) if cost else None, i > 0)
                    for i, (kind, cost) in enumerate(charges))
    return Cell(key, "openai", Decimal(point) if point else None, Decimal("1.10"),
                dict(p10="1.10", p90="1.20"), entries, stopped)


class ForecastAccuracyTests(StudyCase):
    def setUp(self):
        super().setUp()
        write_draft_prices(self.root)
        self.enterContext(forbid_provider_key_reads())
        self.enterContext(patch.object(CredentialStore, "read", return_value=dict.fromkeys(BODIES, "test-only-key")))
        self.enterContext(patch("vectorprobe.providers.direct.subprocess.run", side_effect=AssertionError))
        self.clock = TestClock()
        self.enterContext(patch("vectorprobe.execution.runner.Clock", return_value=self.clock))

    def plan(self, text=DIRECT):
        result = compile_plan(self.study(text))
        self.directory = result.study.output / result.run_id
        return result

    def scores(self):
        return json.loads((self.directory / FILE).read_bytes())

    def invoke(self, command, *, machine=True):
        args = [command, str(self.path)] + (["--json"] if machine else [])
        with redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
            self.assertEqual(main(args, dispatch=reported), 0, err.getvalue())
        return json.loads(out.getvalue()) if machine else out.getvalue()

    def test_accuracy_includes_all_retry_attempts(self):
        paid = cell("paid", ("provider_reported", "0.60"), ("provider_reported", "0.50"))
        result = summarize([paid], dict(p10="1.10", p90="1.25"))
        self.assertEqual((result["settled_usd"], result["retry_usd"]), ("1.10", "0.50"))
        self.assertEqual((result["headline"]["signed_usd"], result["headline"]["signed_pct"]), ("-0.10", -9.0909))
        self.assertEqual(result["headline"]["absolute_pct"], 9.0909)
        self.assertEqual(result["history_preview"]["signed_pct"], 0)
        self.assertEqual(result["coverage"]["actual_vs_range"], "within")
        self.assertEqual(result["coverage"]["pct"], 100)

        plan = self.plan(DRAFT_STUDY + ROW + '\n[budget]\nprice_catalog="prices.json"\n')
        transient = TransportReceipt({"error": {"code": "server_error"}}, 500, billing_evidence={
            "kind": "measured_unbilled", "source": "fixture", "scope": "entire attempt"})
        publish(plan, Mock(side_effect=[transient, fake_transport(plan.cells[0].request["wire"])]), silent)
        # A late charge for the first failed dispatch must not disappear behind the successful retry.
        with writer_lock(self.directory), connect(self.directory) as db, db:
            for ordinal, cost in enumerate(("0.60", "0.50"), 1):
                db.execute("""UPDATE exposures SET state='settled', cost_usd=?, accounting=?
                              WHERE attempt_id=(SELECT attempt_id FROM attempts WHERE ordinal=?)""",
                           (cost, json.dumps(dict(kind="reported")), ordinal))
        reproject_campaign(self.directory)
        record, = self.scores()["invocations"]
        self.assertEqual((record["run"]["attempts"], record["run"]["retry_attempts"]), (2, 1))
        self.assertEqual(record["providers"]["openai"]["settled_usd"], "1.10")
        self.assertEqual(record["run"]["retry_usd"], "0.50")

    def test_accuracy_keeps_charge_strata_separate(self):
        rows = [cell("a", ("provider_reported", "1")), cell("b", ("calculated", "1.21")),
                cell("c", ("calculated", "0.3"), ("provider_reported", "0.8")),
                cell("d", ("measured_unbilled", "0")), cell("e", ("calculated", "1"), ("unpriced", None)),
                cell("f"), cell("g", stopped=True), cell("h", ("calculated", "3"), point=None)]
        result = summarize(rows)
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["job_kinds"], dict(provider_reported=1, calculated=2, mixed=1, measured_unbilled=1,
                                                    open=1, skipped=1, cap_stop=1))
        self.assertEqual(result["settled_usd"], "7.31")
        self.assertEqual(result["headline"]["actual_usd"], "3.31")
        self.assertEqual(result["headline"]["forecast_usd"], "4.00")
        self.assertEqual(result["paired"]["n"], 4)
        self.assertEqual(result["history_preview"]["matched_jobs"], 5)
        self.assertEqual(result["missing_amounts"], 1)
        self.assertIsNone(result["strata"]["open"]["headline"]["signed_pct"])
        self.assertIsNone(result["strata"]["measured_unbilled"]["headline"]["absolute_pct"])
        self.assertEqual(result["strata"]["mixed"]["settled_usd"], "1.1")
        self.assertEqual((result["coverage"]["hits"], result["coverage"]["n"]), (1, 5))
        stopped = summarize([rows[0], rows[5], rows[6]])
        self.assertEqual(stopped["headline"]["planned_usd"], "3.00")
        self.assertEqual(stopped["headline"]["forecast_usd"], "1.00")

    def test_accuracy_late_settlement_and_sparse_summary(self):
        path = self.root / "prices.json"
        catalog = json.loads(path.read_bytes())
        for entry in catalog["entries"]:
            entry["usd_per_search"] = "0.01"
        path.write_text(json.dumps(catalog), encoding="utf-8")
        plan = self.plan(DIRECT + f"""web_search=[false,true]
[defaults.generation]
max_output_tokens=128
[providers.anthropic]
models=["{MODELS['anthropic']}"]
[providers.anthropic.search]
max_uses=1
[providers.gemini]
models=["{MODELS['gemini']}"]
[operations]
max_attempts=1
""")
        publish(plan, fake_transport, silent, dispatch=paired_receipt)
        with writer_lock(self.directory), connect(self.directory) as db, db:
            frozen = db.execute("SELECT payload FROM forecasts").fetchone()[0]
            rates = list(db.execute("SELECT attempt_id, price_snapshot FROM exposures ORDER BY attempt_id"))
            target = next(c for c in plan.cells if c.request["provider"] == "anthropic" and c.request["web_search"])
            db.execute("""UPDATE exposures SET state='unpriced', cost_usd=NULL,
                          accounting=json_set(accounting,'$.kind','unknown') WHERE job_id=?""",
                       (target.admission.job_id,))
        reproject_campaign(self.directory)
        before = self.scores()["invocations"][0]
        self.assertEqual(before["providers"]["anthropic"]["missing_amounts"], 1)
        reconcile(self.directory)
        after = self.scores()["invocations"][0]
        self.assertEqual(after["providers"]["anthropic"]["missing_amounts"], 0)
        self.assertEqual(after["planned_usd"], before["planned_usd"])
        change = next(c for c in after["corrections"] if c["job_id"] == target.admission.job_id)
        self.assertEqual(change["history"][0]["previous_state"], "unpriced")
        self.assertTrue(change["history"][0]["reconciled_at"])
        with connect(self.directory, readonly=True) as db:
            self.assertEqual(db.execute("SELECT payload FROM forecasts").fetchone()[0], frozen)
            self.assertEqual(list(db.execute("SELECT attempt_id, price_snapshot FROM exposures ORDER BY attempt_id")), rates)
        reproject_campaign(self.directory)
        self.assertEqual(self.scores()["invocations"], [after])
        self.assertNotIn("last_runs", self.invoke("estimate"))

    def test_cap_stops_and_replacements_are_scored_per_invocation(self):
        refused = Mock(side_effect=AssertionError)
        plan = self.plan(DIRECT.replace("[budget]", '[budget]\nmax_usd="0.0001"'))
        publish(plan, fake_transport, silent, dispatch=refused)
        refused.assert_not_called()
        first, = self.scores()["invocations"]
        self.assertEqual((first["run"]["cap_stops"], first["run"]["status"]), (1, "partial"))
        self.assertEqual(first["run"]["headline"]["matched_jobs"], 0)
        reproject_campaign(self.directory)
        self.assertEqual(self.scores()["invocations"], [first])

        plan = self.plan(DIRECT.replace('"canopy"', '"replacement"'))
        lost = Mock(return_value=dict(receipt="missing", transport_mode="direct", raw_issue="timeout"))
        publish(plan, fake_transport, silent, dispatch=lost)
        resume(self.directory, fake_transport, silent, dispatch=refused)
        resume(self.directory, fake_transport, silent, resend=True, dispatch=reported)
        original, replacement = self.scores()["invocations"]
        self.assertEqual(original["run"]["missing_amounts"], 1)
        self.assertEqual((original["forecast_id"], replacement["forecast_id"]), (1, 3))
        self.assertEqual(replacement["run"]["attempts"], 1)
        self.assertEqual(replacement["run"]["headline"]["matched_jobs"], 1)

    def test_json_projection_independent_campaigns_and_forget(self):
        for index in range(4):
            self.plan(DIRECT.replace('"canopy"', f'"canopy-{index}"'))
            if index == 3:
                result = self.invoke("estimate")
                self.assertEqual(result["last_runs"]["runs"], 3)
                self.assertEqual(self.invoke("estimate", machine=False).count("Last runs"), 1)
            report = self.invoke("run")
            self.assertEqual(report["forecast_accuracy"], self.scores())
            item, = report["forecast_accuracy"]["invocations"]
            self.assertEqual(item["run"]["headline"]["forecast_usd"], report["pricing"]["selected"]["estimated_usd"])
            self.assertEqual(item["run"]["history_preview"]["forecast_usd"], report["history_preview"]["estimated_usd"])
            self.assertEqual("last_runs" in report, index == 3)
            for _ in range(2):
                self.invoke("resume")
            reproject_campaign(self.directory)
            self.clock.sleep(5)
        ledger.forget("openai", None)
        self.plan(DIRECT)
        self.assertNotIn("last_runs", self.invoke("estimate"))

    def test_recent_exact_window_and_provider_drift(self):
        cutoff = datetime(2026, 1, 10, tzinfo=timezone.utc)
        data = {}
        for i, estimate in enumerate(("11", "1.0501", "0.97", "1", "1.01", "1", "100")):
            stamp = (cutoff - timedelta(days=6 - i)).isoformat()
            data[i] = dict(origin="pre_dispatch", frozen_at=stamp, known_at=stamp,
                           providers={"openai": dict(forecast=estimate, actual="1", side="above")})
        data[7] = data[6] | {"origin": "historical_reconstruction"}
        result = recent(data, 6, {"openai"}, cutoff)
        self.assertEqual((result["last_runs"]["runs"], result["last_runs"]["within_pct"]), (5, 6))
        self.assertEqual(result["drift"]["openai"]["actual_vs_preview"], "above")
        data[3]["providers"]["openai"]["side"] = "within"
        self.assertNotIn("drift", recent(data, 6, {"openai"}, cutoff))
        self.assertNotIn("last_runs", recent(data, 6, {"openai", "anthropic"}, cutoff))
        self.assertFalse(recent(data, 6, {"openai"}, cutoff - timedelta(days=5)))

    def test_legacy_and_reconstructed_records_are_unavailable(self):
        _, directory = unpack_campaign("interrupted", self.root / "legacy")
        with connect(directory, readonly=True) as db:
            self.assertEqual(accuracy(db, read_campaign(db).manifest)["status"], "unavailable")
        self.plan()
        self.invoke("run")
        with writer_lock(self.directory), connect(self.directory) as db, db:
            db.execute("UPDATE forecasts SET payload=json_set(payload,'$.origin','historical_reconstruction')")
            result = accuracy(db, read_campaign(db).manifest)
            self.assertEqual((result["status"], result["unlinked_attempts"]), ("unavailable", 1))
            self.assertEqual(result["invocations"], [])

    def test_optional_score_failure_does_not_invalidate_a_receipt(self):
        self.plan()
        with patch("vectorprobe.execution.forecast_accuracy.save_summary", side_effect=OSError("read only")):
            report = self.invoke("run")
        self.assertEqual(report["results"]["counts"], {"answered": 1})
        self.assertIn("file_warning", report["forecast_accuracy"])
        self.assertEqual(report["forecast_accuracy"]["invocations"][0]["run"]["attempts"], 1)
