from contextlib import redirect_stdout
from decimal import Decimal
import io
import json
from unittest.mock import Mock, patch

from vectorprobe.adapter import fake_transport
from vectorprobe.auth.store import CredentialStore
from vectorprobe.cli import main
from vectorprobe.journal import connect, encode, timestamp
from vectorprobe.planner import compile_plan
from vectorprobe.runner import publish
from vectorprobe.spend import balance, outstanding
from .support import StudyCase
from .test_campaign import Interrupted, interrupt, records, silent
from .test_live_campaign import LIVE
from .test_providers import BODIES


def paired_receipt(request, credential, *, timeout):
    provider, search = request["provider"], request["web_search"]
    if provider == "openai":
        usage = {"input_tokens": 4455 if search else 19, "output_tokens": 5 if search else 19,
                 "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 4452 if search else 0}}
    elif provider == "anthropic":
        usage = {"input_tokens": 2227 if search else 21, "output_tokens": 5}
    else:
        usage = {"promptTokenCount": 14, "candidatesTokenCount": 1, "totalTokenCount": 15}
    body = BODIES[provider] | {"usageMetadata" if provider == "gemini" else "usage": usage}
    return {"receipt": "received", "http_status": 200, "raw_response": body, "raw_request": request["wire"],
            "transport_mode": "direct", "raw_format": "http_json"}


def original_records(db):
    tables = []
    for table, derived in (("attempts", {"outcome"}), ("exposures", {"state", "cost_usd", "accounting"}),
                           ("jobs", set()), ("revisions", set()), ("cooldowns", set())):
        columns = [r["name"] for r in db.execute(f"PRAGMA table_info({table})") if r["name"] not in derived]
        tables.append(list(map(tuple, db.execute(f"SELECT {','.join(columns)} FROM {table} ORDER BY rowid"))))
    return tables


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
        final_balance = "settled USD 0.002875400 | known subtotal USD 0.002882100 | outstanding bounded USD 0 | outstanding unbounded 1"
        self.assertIn(final_balance, self.cli("run", paired_receipt))
        projected = {name: (self.directory / name).read_bytes()
                     for name in ("results.jsonl", "attempts.jsonl", "study.snapshot.json")}
        with connect(self.directory) as db, db:
            originals = original_records(db)
            self.restore_original_search_fields(db)
            initial = balance(db)
            self.assertEqual((initial.settled, initial.known_subtotal, initial.reserved, initial.unknown),
                             (Decimal("0.0006234"), known, Decimal("0.81128"), 1))
        self.store.side_effect = AssertionError("unexpected credential read")
        with patch("vectorprobe.spend.load_catalog", side_effect=AssertionError("read current prices")):
            self.assertIn("Reconciled 2 changed attempt(s)", self.cli("reconcile"))
            (self.directory / "results.jsonl").unlink()
            self.assertIn("Reconciled 0 changed attempt(s)", self.cli("reconcile"))
        for name, content in projected.items():
            if name == "study.snapshot.json":
                self.assertEqual((self.directory / name).read_bytes(), content)
            else:
                rebuilt = records(self.directory, name)
                for row in rebuilt:
                    row["accounting"].pop("reconciliation_history", None)
                self.assertEqual(rebuilt, [json.loads(line) for line in content.splitlines()])
        self.assertIn(final_balance, self.cli("estimate"))
        self.assertIn(final_balance, self.cli("resume"))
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
        with patch("vectorprobe.reconcile.time", return_value=first_time):
            self.assertIn("Reconciled 2 changed attempt(s)", self.cli("reconcile"))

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
        with patch("vectorprobe.reconcile.time", return_value=first_time + 60):
            self.assertIn("Reconciled 0 changed attempt(s)", self.cli("reconcile"))
        for name, first in projections.items():
            self.assertEqual((self.directory / name).read_bytes(), first)
        self.never.assert_not_called()

    def test_reconcile_never_recovers_or_dispatches_unfinished_work(self):
        with self.assertRaises(Interrupted):
            publish(self.plan, fake_transport, silent, dispatch=self.never, fault=interrupt("after_dispatch_marker"))
        with connect(self.directory, readonly=True) as db:
            original = original_records(db)
        self.store.side_effect = AssertionError("unexpected credential read")
        self.assertIn("Reconciled 0 changed attempt(s)", self.cli("reconcile"))
        with connect(self.directory, readonly=True) as db:
            self.assertEqual(original_records(db), original)
            self.assertEqual(db.execute("SELECT state FROM attempts").fetchone()[0], "dispatched")
        self.never.assert_not_called()
