"""Independent campaign splits, decision boundaries and repeatable offline study evaluation."""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
import json
from unittest.mock import patch

from tests.accounting.test_forecast_backtest import launches, observed, prices
from tests.execution.test_knowledge import DIRECT, answer
from tests.support import StudyCase, forbid_provider_key_reads
from tests.support.blueprint_models import write_draft_prices
from tests.support.campaigns import TestClock, silent
from tests.support.forecast_history import CUTOFF, make_request
from vectorprobe.accounting.backtest_folds import split
from vectorprobe.accounting.backtest_studies import _availability
from vectorprobe.accounting.forecast_backtest import Prediction, compare
from vectorprobe.accounting.study_backtest import decision, evaluate, performance
from vectorprobe.auth.store import CredentialStore
from vectorprobe.execution.adapter import fake_transport
from vectorprobe.execution.runner import publish
from vectorprobe.knowledge import ledger
from vectorprobe.planning.planner import compile_plan


def comparison():
    req = make_request()
    obs = observed(req, amount="1")
    result, = compare(split([obs], obs.row["campaign"]), launches([obs], req, prices()), {})
    return replace(result, predictions=dict(baseline=Prediction(Decimal("0.50"), None),
                                            calibrated=Prediction(Decimal("1.1"), None,
                                                                  draws=(Decimal(1), Decimal("1.2")))))


class StudyBacktestTests(StudyCase):
    def setUp(self):
        super().setUp()
        self.enterContext(forbid_provider_key_reads())

    def test_two_most_recent_studies_must_each_pass(self):
        cell = comparison()
        miss = replace(cell, actual_usd=Decimal("1.21"))
        good = performance([cell] * 3 + [miss])
        weak = performance([cell, miss])
        tie = performance([replace(cell, predictions=cell.predictions | {"baseline": Prediction(Decimal("0.9"), None)})])
        self.assertEqual(good["coverage"]["pct"], 75)
        self.assertEqual(good["status"], "beats_headline")
        self.assertEqual(tie["status"], "does_not_beat_headline")
        self.assertEqual(weak["status"], "does_not_beat_headline")
        a = dict(study="a", first_dispatch=CUTOFF, **weak)
        b = dict(study="b", first_dispatch=CUTOFF + timedelta(days=1), **good)
        c = dict(study="c", first_dispatch=CUTOFF + timedelta(days=2), **good)
        self.assertEqual(decision([a, b])["status"], "does_not_beat_headline")
        self.assertEqual(decision([b])["status"], "insufficient_evidence")
        result = decision([c, a, b])
        self.assertEqual(result["studies"], [b, c])
        self.assertEqual(result["status"], "beats_headline")
        self.assertFalse(result["automatic_promotion"])
        for empty in ([], [replace(cell, sample="excluded")], [replace(cell, actual_usd=None)],
                      [replace(cell, predictions=cell.predictions | {"calibrated": Prediction(Decimal("1"), None)})]):
            self.assertEqual(decision([b, c | performance(empty)])["status"], "insufficient_evidence")

    def test_late_corrections_embargo_the_changed_version(self):
        correction = (CUTOFF + timedelta(days=4)).isoformat()
        record = dict(dispatched_at=CUTOFF.timestamp(), received_at=None, observed_at=CUTOFF.timestamp() + 1,
                      accounting=json.dumps(dict(reconciliation_history=[dict(reconciled_at=correction)])))
        self.assertEqual(_availability(record), CUTOFF + timedelta(days=4))

    def test_manifest_order_copies_and_sensitivity_are_offline(self):
        write_draft_prices(self.root)
        clock = TestClock()
        clock.t = CUTOFF.timestamp()
        paths = []
        with patch.object(CredentialStore, "read", return_value={"openai": "test-only-key"}):
            for name in ("a", "b", "c"):
                plan = compile_plan(self.study(DIRECT.replace('"canopy"', f'"canopy-{name}"')))
                publish(plan, fake_transport, silent, clock=clock, dispatch=lambda req, *a, **kw: answer(req))
                paths.append(str(plan.study.output / plan.run_id))
                clock.sleep(10)
        manifest = self.root / "manifest.json"
        manifest.write_text(json.dumps(dict(training=paths[:1], holdouts=[paths[2], paths[1], paths[1]])))
        before = ledger.read_local()
        with patch.object(ledger, "read_local", side_effect=AssertionError), patch.object(
                ledger, "record_api", side_effect=AssertionError):
            result = evaluate(manifest, sensitivity=True)
        self.assertEqual(ledger.read_local(), before)
        self.assertEqual(result["label"], "historical_reconstruction")
        self.assertEqual(result["promotion"]["status"], "insufficient_evidence")
        self.assertEqual([s["study"] for s in result["promotion"]["studies"]], ["canopy-b", "canopy-c"])
        last = result["campaigns"][plan.run_id]
        self.assertEqual(last["main"]["training"], 2)
        self.assertEqual(last["family"]["training"], 0)
        self.assertEqual(last["comparison"]["paired_jobs"], 1)
        self.assertEqual(last["comparison"]["coverage"]["n"], 0)
        self.assertEqual(len(result["campaigns"]), 3)
