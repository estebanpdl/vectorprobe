from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from decimal import Decimal
import io
import json
from threading import Barrier
from unittest.mock import Mock, patch

from vectorprobe import attempts
from vectorprobe.adapter import TransportReceipt, fake_transport
from vectorprobe.campaign import read_campaign
from vectorprobe.cli import main
from vectorprobe.journal import connect
from vectorprobe.planner import compile_plan
from vectorprobe.pricing import load_catalog, quote, snapshot
from vectorprobe.runner import publish, resume
from vectorprobe.spend import CapStop, balance
from .support import BASE, ROW, StudyCase
from .test_campaign import Interrupted, image, interrupt, records, silent
from .test_recovery_policy import TestClock
from .test_search_campaign import PAIRED, previous_mapping


CONFIG = BASE + ROW + "[defaults.generation]\nmax_output_tokens=128\n"


def budget(cap):
    return f'[budget]\nmax_usd="{cap}"\n'


def answer(wire):
    return fake_transport(wire) | {"usage": {"input_tokens": 32, "output_tokens": 16}}


class SpendTests(StudyCase):
    def setUp(self):
        super().setUp()
        self.clock = TestClock()
        self.plan = compile_plan(self.study(CONFIG))
        req = self.plan.cells[0].request
        self.bound = quote(req, snapshot(load_catalog(), req)).bound
        self.directory = self.plan.study.output / self.plan.run_id

    def run_plan(self, cfg, transport, **kwargs):
        plan = compile_plan(self.study(cfg))
        return publish(plan, transport, silent, clock=self.clock, **kwargs)

    def test_concurrent_sqlite_reservations_and_prepared_attempt_under_reduced_cap(self):
        plan = compile_plan(self.study(CONFIG + budget(self.bound), runs=2))
        with self.assertRaises(Interrupted):
            publish(plan, fake_transport, silent, fault=interrupt("after_admission"))
        barrier = Barrier(2)
        def reserve_job(cell):
            with connect(self.directory) as db:
                campaign = read_campaign(db)
                policy = campaign.manifest["policy"]["budget"]
                job = campaign.jobs[cell.admission.job_id]
                work = attempts.eligible(db, job)
                barrier.wait(5)
                try:
                    return attempts.prepare(db, job, work, 1000, policy, 1, "fake")
                except CapStop:
                    return None
        with ThreadPoolExecutor(2) as pool:
            prepared = [i for i in pool.map(reserve_job, plan.cells) if i]
        self.assertEqual(len(prepared), 1)
        with connect(self.directory, readonly=True) as db:
            self.assertEqual(balance(db).reserved, self.bound)
            self.assertEqual(db.execute("SELECT count(*) FROM attempts").fetchone()[0], 1)
        calls = Mock(side_effect=answer)
        self.run_plan(CONFIG + budget("0.01"), calls)
        resume(self.directory, calls, silent, clock=self.clock)
        calls.assert_not_called()
        self.run_plan(CONFIG + budget(2 * self.bound), calls)
        resume(self.directory, calls, silent, clock=self.clock)
        self.assertEqual(calls.call_count, 2)
        history = records(self.directory, "attempts.jsonl")
        self.assertIn(prepared[0], [r["attempt_id"] for r in history])
        self.assertEqual({a["ordinal"] for a in history}, {1})

    def test_cap_only_update_omission_removal_and_incremental_readonly_estimate(self):
        calls = Mock(side_effect=answer)
        self.run_plan(CONFIG + budget("0.0001"), calls)
        self.run_plan(CONFIG, calls)
        with connect(self.directory, readonly=True) as db:
            self.assertEqual(read_campaign(db).manifest["policy"]["budget"]["max_usd"], "0.0001")
        before = image(self.directory)
        self.write(CONFIG + budget(self.bound))
        out = io.StringIO()
        with redirect_stdout(out), patch("vectorprobe.auth.commands.resolve", side_effect=AssertionError):
            self.assertEqual(main(["estimate", str(self.path)], transport=calls), 0)
        self.assertIn("New work: 0 calls", out.getvalue())
        self.assertIn("Cap change USD 0.0001 -> ", out.getvalue())
        self.assertEqual(image(self.directory), before)
        self.run_plan(CONFIG + budget(self.bound), calls)
        calls.assert_not_called()
        self.assertEqual(resume(self.path, calls, silent, clock=self.clock)[1], {"answered": 1})
        row, = records(self.directory)
        self.assertEqual(Decimal(row["cost_usd"]), Decimal("0.0000112"))
        self.run_plan(CONFIG + budget("unlimited"), calls)
        calls.assert_called_once()
        with connect(self.directory, readonly=True) as db:
            self.assertIsNone(read_campaign(db).manifest["policy"]["budget"]["max_usd"])
            self.assertEqual(balance(db).settled, Decimal("0.0000112"))
        self.assertEqual(records(self.directory), [row])

    def test_two_resend_classes_charge_beside_prior_reservation(self):
        cases = [("missing", TransportReceipt(http_status=None, delivery="missing"), "resend_outcome_unknown"),
                 ("transient", TransportReceipt({"error": {"code": "slow_down"}}, 429), "resend_received_error")]
        for key, first, reason in cases:
            with self.subTest(key=key):
                cfg = CONFIG + f'[run]\nkey="{key}"\n[operations]\nmax_attempts=1\n'
                transport = Mock(return_value=first)
                self.run_plan(cfg + budget(self.bound), transport)
                directory = self.plan.study.output / compile_plan(self.study(cfg)).run_id
                resume(directory, transport, silent, resend=True, clock=self.clock)
                transport.assert_called_once()
                original, = records(directory, "attempts.jsonl")
                self.run_plan(cfg + budget(self.bound * 2), transport)
                transport.side_effect = answer
                resume(directory, transport, silent, resend=True, clock=self.clock)
                prior, new = records(directory, "attempts.jsonl")
                self.assertEqual(prior, original)
                self.assertEqual((new["admission_reason"], new["resend_of_attempt_id"]), (reason, prior["attempt_id"]))
                with connect(directory, readonly=True) as db:
                    values = balance(db)
                    self.assertEqual((values.reserved, values.settled), (self.bound, Decimal("0.0000112")))

    def test_uncapped_abandoned_unbounded_attempt_blocks_subsequent_bounded_work(self):
        search = CONFIG + "[run]\nweb_search=[true]\n"
        with self.assertRaises(Interrupted):
            self.run_plan(search, Mock(side_effect=AssertionError), fault=interrupt("after_dispatch_marker"))
        paired = CONFIG + "[run]\nweb_search=[true,false]\n"
        calls, stops = Mock(side_effect=answer), []
        self.run_plan(paired + budget("9999"), calls, on_stop=lambda job, why: stops.append(why))
        calls.assert_not_called()
        self.assertIn("earlier exposure", stops[0])
        row, = records(self.directory, "attempts.jsonl")
        self.assertEqual((row["exposure"], row["reservation_usd"]), ("unresolved", None))
        self.run_plan(paired + budget("unlimited"), calls)
        resume(self.directory, calls, silent, clock=self.clock)
        calls.assert_called_once()
        with connect(self.directory, readonly=True) as db:
            self.assertEqual(balance(db).unknown, 1)

    def test_uncharged_release_and_snapshot_survives_catalog_edits_and_crash(self):
        location = self.root / "prices.json"
        catalog = load_catalog()
        location.write_text(json.dumps(catalog), encoding="utf-8")
        cfg = CONFIG + budget(self.bound) + 'price_catalog="prices.json"\n'
        receipt = TransportReceipt({"error": {"code": "slow_down"}}, 429,
                   billing_evidence={"kind": "measured_unbilled", "source": "fixture statement", "scope": "entire attempt"})
        self.assertRaises(Interrupted, self.run_plan, cfg, Mock(return_value=receipt), fault=interrupt("after_receipt"))
        location.unlink()
        resumed = Mock(side_effect=answer)
        resume(self.path, resumed, silent, clock=self.clock)
        resumed.assert_called_once()
        first, second = records(self.directory, "attempts.jsonl")
        self.assertEqual((first["exposure"], first["cost_usd"], second["ordinal"]), ("uncharged", "0", 2))
        self.assertEqual(first["price_snapshot"], second["price_snapshot"])
        self.assertEqual(first["pricing_revision"], 1)
        with connect(self.directory, readonly=True) as db:
            self.assertEqual(balance(db).reserved, 0)

    def test_zero_price_keeps_cap_active_and_missing_price_blocks(self):
        catalog = load_catalog()
        for entry in catalog["entries"]:
            entry["usd_per_million"]["input"] = "0"
        path = self.root / "prices.json"
        path.write_text(json.dumps(catalog), encoding="utf-8")
        cfg = CONFIG + budget("0.000001") + 'price_catalog="prices.json"\n'
        calls = Mock(side_effect=answer)
        self.run_plan(cfg, calls)
        calls.assert_not_called()
        for entry in catalog["entries"]:
            entry["usd_per_million"] = dict.fromkeys(entry["usd_per_million"], "0")
        path.write_text(json.dumps(catalog), encoding="utf-8")
        self.run_plan(cfg, calls)
        resume(self.path, calls, silent, clock=self.clock)
        calls.assert_called_once()
        first, = records(self.directory, "attempts.jsonl")
        self.assertEqual(Decimal(first["reservation_usd"]), 0)
        self.assertEqual(Decimal(first["cost_usd"]), 0)
        del catalog["entries"][0]["usd_per_million"]["output"]
        path.write_text(json.dumps(catalog), encoding="utf-8")
        plan = compile_plan(self.study(cfg, runs=2))
        self.assertEqual(publish(plan, calls, silent), {"answered": 1, "pending": 1})
        calls.assert_called_once()

    def test_reported_charge_keeps_full_precision_at_the_cap_boundary(self):
        cfg = CONFIG + budget("2")
        reported = {"amount": "1.000000000000000000000000000001", "currency": "USD",
                    "source": "fixture statement, per attempt"}
        self.run_plan(cfg, lambda wire: TransportReceipt(answer(wire), reported_charge=reported))
        first, = records(self.directory)
        self.assertEqual((first["cost_usd"], first["cost_kind"]), (reported["amount"], "reported"))
        self.assertEqual(Decimal(first["accounting"]["calculated_usd"]), Decimal("0.0000112"))
        # Addition at the default Decimal precision would round away the last digit.
        calls = Mock(side_effect=answer)
        plan = compile_plan(self.study(CONFIG + budget(1 + self.bound), runs=2))
        self.assertEqual(publish(plan, calls, silent), {"answered": 1, "pending": 1})
        calls.assert_not_called()

    def test_error_evidence_must_cover_tools_and_positive_charges_prevent_resend(self):
        cfg = CONFIG + '[run]\nweb_search=[true]\n[operations]\nmax_attempts=2\n'
        partial = {"kind": "measured_unbilled", "scope": "search-off token charges", "source": "fixture statement"}
        err = TransportReceipt({"error": {"code": "slow_down"}}, 429, billing_evidence=partial)
        calls = Mock(return_value=err)
        self.run_plan(cfg, calls)
        calls.assert_called_once()
        self.assertEqual(records(self.directory)[0]["outstanding_exposure"][0]["state"], "unresolved")
        calls.return_value = TransportReceipt(err.body, 429, billing_evidence=partial,
                         reported_charge={"amount": "0.01", "currency": "USD", "source": "fixture whole request"})
        resume(self.path, calls, silent, clock=self.clock, resend=True)
        resume(self.path, calls, silent, clock=self.clock, resend=True)
        self.assertEqual(calls.call_count, 2)
        self.assertEqual(records(self.directory)[0]["cost_usd"], "0.01")

    def test_unexpected_hidden_grounding_invalidates_original_search_off_bound(self):
        cfg = CONFIG.replace("providers.openai", "providers.gemini").replace("gpt-6-luna", "gemini-3.5-flash-lite")
        def grounded(wire):
            body = fake_transport(wire)
            body["candidates"][0]["groundingMetadata"] = {"webSearchQueries": ["observed query"]}
            body["usageMetadata"] = {"promptTokenCount": 12, "candidatesTokenCount": 4}
            return body
        calls = Mock(side_effect=grounded)
        self.run_plan(cfg + budget("10"), calls)
        self.assertEqual(publish(compile_plan(self.study(cfg, runs=2)), calls, silent), {"answered": 1, "pending": 1})
        calls.assert_called_once()
        prior = records(self.directory)[0]["outstanding_exposure"][0]
        self.assertIsNotNone(prior["reservation_usd"])
        self.assertIsNone(prior["upper_usd"])

    def test_keyless_estimate_prices_adapter_upgrades_only_for_later_resume(self):
        from dataclasses import replace
        from vectorprobe import planner
        study = self.study(PAIRED)
        target = study.targets[1]
        with patch.object(planner, "offline_mapping", side_effect=previous_mapping):
            legacy = compile_plan(replace(study, targets=(target,), search=(False,)))
            publish(legacy, Mock(side_effect=AssertionError), silent)
        out = io.StringIO()
        with redirect_stdout(out), patch("vectorprobe.auth.commands.resolve", side_effect=AssertionError):
            self.assertEqual(main(["estimate", str(self.path)]), 0)
        self.assertIn("New work: 5 calls", out.getvalue())
        self.assertIn("Later resume: 1 call", out.getvalue())
        self.assertIn("upgrade anthropic/claude-haiku-4-5-20251001 search=off: 1", out.getvalue())
