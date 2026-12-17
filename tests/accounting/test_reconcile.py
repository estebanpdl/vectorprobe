from contextlib import redirect_stdout
from decimal import Decimal
import io
import json
from unittest.mock import Mock, patch

from vectorprobe.execution.adapter import fake_transport
from vectorprobe.auth.store import CredentialStore
from vectorprobe.cli import main
from vectorprobe.execution.journal import connect, encode, timestamp
from vectorprobe.planning.planner import compile_plan
from vectorprobe.execution.runner import publish
from vectorprobe.accounting.spend import balance, outstanding
from tests.support import StudyCase
from tests.support.billing import paired_receipt
from tests.support.campaigns import Interrupted, interrupt, original_records, records, silent
from tests.support.providers import BODIES
from tests.support.studies import LIVE


class ReconcileTests(StudyCase):
    def setUp(self):
        super().setUp()
        self.plan = compile_plan(self.study(LIVE))
        self.directory = self.plan.study.output / self.plan.run_id
        self.store = self.enterContext(patch.object(CredentialStore, "read", return_value=dict.fromkeys(BODIES, "fixture-key")))
        self.never = Mock(side_effect=AssertionError("unexpected dispatch"))

    def cli(self, verb, dispatch=None):
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(main([verb, str(self.path)], dispatch=dispatch or self.never), 0)
        return out.getvalue()

    def restore_original_search_fields(self, db):
        for row in records(self.directory):
            if not row["search_requested"] or row["provider"] == "gemini":
                continue
            ident = row["attempt_id"]
            db.execute("""UPDATE attempts SET outcome=json_set(outcome,'$.observed','unknown',
                          '$.search_evidence.observed','unknown') WHERE attempt_id=?""", (ident,))
            if row["provider"] == "anthropic":
                details = row["accounting"] | {"kind": "unknown", "missing": ["missing billed web_search_requests"],
                                              "calculated_usd": None}
                db.execute("UPDATE exposures SET state='unpriced', cost_usd=NULL, accounting=? WHERE attempt_id=?",
                           (encode(details), ident))

    def test_offline_replay_uses_pinned_prices_and_preserves_receipts_and_reservations(self):
        settled = Decimal("0.0028754")
        known = Decimal("0.0028821")
        def check_balance(verb, dispatch=None):
            output = self.cli(verb, dispatch)
            self.assertRegex(output, r"Known subtotal +USD 0\.00")
            self.assertRegex(output, r"Outstanding +USD 0\.00 bounded, 1 unbounded")
            # The terminal rounds to cents. Check the exact amounts in the saved report.
            path = (self.directory.parent / f"{self.plan.run_id[:16]}.estimate.summary.json"
                    if verb == "estimate" else self.directory / f"{verb}.summary.json")
            report = json.loads(path.read_bytes())
            amounts = report.get("results", report["pricing"])["balance"]
            self.assertEqual(Decimal(amounts["settled_usd"]), settled)
            self.assertEqual(Decimal(amounts["known_subtotal_usd"]), known)
            self.assertEqual(Decimal(amounts["outstanding_bounded_usd"]), 0)
            self.assertEqual(amounts["outstanding_unbounded"], 1)
            if verb != "estimate":
                score, = report["forecast_accuracy"]["invocations"]
                self.assertEqual(Decimal(score["run"]["settled_usd"]), settled)
                self.assertEqual(score["run"]["missing_amounts"], 1)

        check_balance("run", paired_receipt)
        projected = {name: (self.directory / name).read_bytes()
                     for name in ("results.jsonl", "attempts.jsonl", "study.snapshot.json")}
        with connect(self.directory) as db, db:
            originals = original_records(db)
            self.restore_original_search_fields(db)
            initial = balance(db)
            self.assertEqual((initial.settled, initial.known_subtotal, initial.reserved, initial.unknown),
                             (Decimal("0.0006234"), known, Decimal("0.81128"), 1))
        self.store.side_effect = AssertionError("unexpected credential read")
        with patch("vectorprobe.accounting.spend.load_catalog", side_effect=AssertionError("read current prices")):
            self.assertIn("Changed attempts  2", self.cli("reconcile"))
            (self.directory / "results.jsonl").unlink()
            self.assertIn("Changed attempts  0", self.cli("reconcile"))
        for name, content in projected.items():
            if name == "study.snapshot.json":
                self.assertEqual((self.directory / name).read_bytes(), content)
            else:
                rebuilt = records(self.directory, name)
                for row in rebuilt:
                    row["accounting"].pop("reconciliation_history", None)
                self.assertEqual(rebuilt, [json.loads(line) for line in content.splitlines()])
        check_balance("estimate")
        check_balance("resume")
        with connect(self.directory, readonly=True) as db:
            self.assertEqual(original_records(db), originals)
            final = balance(db)
            self.assertEqual((final.settled, final.known_subtotal, final.reserved, final.unknown),
                             (settled, known, 0, 1))
            hold, = outstanding(db)
            self.assertIsNone(hold["upper_usd"])
        self.never.assert_not_called()

    def test_changed_attempts_record_the_prior_values_once_in_the_journal_and_projections(self):
        self.cli("run", paired_receipt)
        expected = {}
        for row in records(self.directory):
            if row["search_requested"] and row["provider"] in ("openai", "anthropic"):
                openai = row["provider"] == "openai"
                expected[row["attempt_id"]] = {"observed": "unknown", "exposure_state": "settled" if openai else "unpriced",
                                               "cost_usd": row["cost_usd"] if openai else None}
        self.assertEqual(len(expected), 2)
        with connect(self.directory) as db, db:
            self.restore_original_search_fields(db)
        first_time = 1800000000
        with patch("vectorprobe.accounting.reconcile.time", return_value=first_time):
            self.assertIn("Changed attempts  2", self.cli("reconcile"))

        def check_history(attempt_id, accounting):
            if attempt_id in expected:
                self.assertEqual(accounting["reconciliation_history"], [{
                    "reconciled_at": timestamp(first_time), "rule_version": "search-receipts/1",
                    "previous": expected[attempt_id],
                }])
            else:
                self.assertNotIn("reconciliation_history", accounting)

        with connect(self.directory) as db, db:
            for ident, details in db.execute("SELECT attempt_id, accounting FROM exposures"):
                check_history(ident, json.loads(details))
            db.execute("""CREATE TRIGGER protect_history BEFORE UPDATE OF accounting ON exposures
                          BEGIN SELECT RAISE(ABORT, 'rewrote reconciled accounting'); END""")
        projections = {}
        for name in ("results.jsonl", "attempts.jsonl"):
            projections[name] = (self.directory / name).read_bytes()
            for row in records(self.directory, name):
                check_history(row["attempt_id"], row["accounting"])
        with patch("vectorprobe.accounting.reconcile.time", return_value=first_time + 60):
            self.assertIn("Changed attempts  0", self.cli("reconcile"))
        for name, first in projections.items():
            self.assertEqual((self.directory / name).read_bytes(), first)
        self.never.assert_not_called()

    def test_reconcile_never_recovers_or_dispatches_unfinished_work(self):
        with self.assertRaises(Interrupted):
            publish(self.plan, fake_transport, silent, dispatch=self.never, fault=interrupt("after_dispatch_marker"))
        with connect(self.directory, readonly=True) as db:
            original = original_records(db)
        self.store.side_effect = AssertionError("unexpected credential read")
        self.assertIn("Changed attempts  0", self.cli("reconcile"))
        with connect(self.directory, readonly=True) as db:
            self.assertEqual(original_records(db), original)
            self.assertEqual(db.execute("SELECT state FROM attempts").fetchone()[0], "dispatched")
        self.never.assert_not_called()
