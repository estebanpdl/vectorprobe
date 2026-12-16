from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from decimal import Decimal
import io
import json
from threading import Barrier
from unittest.mock import Mock, patch

import httpx2

from vectorprobe.execution import attempts
from vectorprobe.execution.adapter import TransportReceipt, fake_transport
from vectorprobe.auth.store import CredentialStore
from vectorprobe.execution.campaign import read_campaign
from vectorprobe.cli import main
from vectorprobe.execution.journal import connect
from vectorprobe.planning.planner import compile_plan
from vectorprobe.accounting.pricing import load_catalog, quote, snapshot
from vectorprobe.providers.sdk import collect
from vectorprobe.execution.runner import publish, resume
from vectorprobe.accounting.spend import Balance, CapStop, balance
from tests.support import StudyCase
from tests.support.billing import answer, dispatch_for
from tests.support.campaigns import Interrupted, TestClock, image, interrupt, records, silent
from tests.support.search import previous_mapping
from tests.support.studies import CONFIG, PAIRED


def budget(cap):
    return f'[budget]\nmax_usd="{cap}"\n'


class SpendTests(StudyCase):
    def setUp(self):
        super().setUp()
        self.clock = TestClock()
        self.enterContext(patch.object(CredentialStore, "read", return_value={
            p: "test-only-key" for p in ("openai", "anthropic", "gemini")}))
        self.enterContext(patch("vectorprobe.providers.campaign_transport.dispatch_once", side_effect=AssertionError))
        self.plan = compile_plan(self.study(CONFIG))
        req = self.plan.cells[0].request
        self.bound = quote(req, snapshot(load_catalog(), req)).bound
        self.directory = self.plan.study.output / self.plan.run_id

    def run_plan(self, cfg, respond, *, runs=None, **kwargs):
        plan = compile_plan(self.study(cfg, runs=runs))
        return publish(plan, fake_transport, silent, clock=self.clock, dispatch=dispatch_for(respond), **kwargs)

    def resume_direct(self, locator, respond, **kwargs):
        return resume(locator, fake_transport, silent, clock=self.clock, dispatch=dispatch_for(respond), **kwargs)

    def test_progress_and_provider_totals_include_existing_settled_charges(self):
        def answer_with_charge(wire):
            return TransportReceipt(answer(wire), reported_charge=dict(currency="USD", amount="0.125", source="fixture"))

        self.run_plan(CONFIG, answer_with_charge)
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(main(["run", str(self.path), "--runs", "2"], dispatch=dispatch_for(answer_with_charge)), 0)
        text = out.getvalue()
        self.assertIn("Calls 1/1 (100%)  ✓ 1  ✗ 0  ⚠ 0  USD 0.25", text)
        self.assertRegex(text, r"openai +2 +2 +0 +0 +0 +0\.25")
        self.assertRegex(text, r"total +2 +2 +0 +0 +0 +0\.25")
        data = json.loads((self.directory / "run.summary.json").read_bytes())["results"]
        self.assertEqual(Decimal(data["balance"]["settled_usd"]), Decimal("0.25"))
        self.assertEqual(data["calls"], 1)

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
                    return attempts.prepare(db, job, work, 1000, policy, 1, campaign.manifest["transport_mode"])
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
        self.resume_direct(self.directory, calls)
        calls.assert_not_called()
        self.run_plan(CONFIG + budget(2 * self.bound), calls)
        self.resume_direct(self.directory, calls)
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
        with redirect_stdout(out), patch.object(CredentialStore, "read", side_effect=AssertionError):
            self.assertEqual(main(["estimate", str(self.path)], transport=calls), 0)
        self.assertRegex(out.getvalue(), r"0 calls · direct")
        self.assertRegex(out.getvalue(), r"Cap change +USD 0\.0001 -> ")
        self.assertEqual(image(self.directory), before)
        self.run_plan(CONFIG + budget(self.bound), calls)
        calls.assert_not_called()
        self.assertEqual(self.resume_direct(self.path, calls)[1], {"answered": 1})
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
                cfg = CONFIG + f'key="{key}"\n[operations]\nmax_attempts=1\n'
                transport = Mock(return_value=first)
                self.run_plan(cfg + budget(self.bound), transport)
                directory = self.plan.study.output / compile_plan(self.study(cfg)).run_id
                self.resume_direct(directory, transport, resend=True)
                transport.assert_called_once()
                original, = records(directory, "attempts.jsonl")
                self.run_plan(cfg + budget(self.bound * 2), transport)
                transport.side_effect = answer
                self.resume_direct(directory, transport, resend=True)
                prior, new = records(directory, "attempts.jsonl")
                self.assertEqual(prior, original)
                self.assertEqual((new["admission_reason"], new["resend_of_attempt_id"]), (reason, prior["attempt_id"]))
                with connect(directory, readonly=True) as db:
                    values = balance(db)
                    self.assertEqual((values.reserved, values.settled), (self.bound, Decimal("0.0000112")))

    def test_uncapped_abandoned_unbounded_attempt_blocks_subsequent_bounded_work(self):
        search = CONFIG + "web_search=[true]\n"
        with self.assertRaises(Interrupted):
            self.run_plan(search, Mock(side_effect=AssertionError), fault=interrupt("after_dispatch_marker"))
        paired = CONFIG + "web_search=[true,false]\n"
        calls, stops = Mock(side_effect=answer), []
        self.run_plan(paired + budget("9999"), calls, on_stop=lambda job, why: stops.append(why))
        calls.assert_not_called()
        self.assertIn("earlier exposure", stops[0])
        row, = records(self.directory, "attempts.jsonl")
        self.assertEqual((row["exposure"], row["reservation_usd"]), ("unresolved", None))
        self.run_plan(paired + budget("unlimited"), calls)
        self.resume_direct(self.directory, calls)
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
        self.resume_direct(self.path, resumed)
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
        resumed = io.StringIO()
        with redirect_stdout(resumed):
            self.assertEqual(main(["resume", str(self.path)], dispatch=dispatch_for(calls)), 0)
        self.assertIn("Zero rates", resumed.getvalue())
        calls.assert_called_once()
        first, = records(self.directory, "attempts.jsonl")
        self.assertEqual(Decimal(first["reservation_usd"]), 0)
        self.assertEqual(Decimal(first["cost_usd"]), 0)
        luna = next(entry for entry in catalog["entries"] if "gpt-6-luna" in entry["models"])
        del luna["usd_per_million"]["output"]
        path.write_text(json.dumps(catalog), encoding="utf-8")
        self.assertEqual(self.run_plan(cfg, calls, runs=2), {"answered": 1, "pending": 1})
        calls.assert_called_once()

    def test_all_zero_components_are_named_before_five_capped_direct_dispatches(self):
        catalog = load_catalog()
        entry = next(e for e in catalog["entries"] if "gpt-6-luna" in e["models"])
        entry["usd_per_million"] = dict.fromkeys(entry["usd_per_million"], "0.000")
        entry["usd_per_search"] = "0"
        (self.root / "zero.json").write_text(json.dumps(catalog), encoding="utf-8")
        self.write(CONFIG + budget("0.000001") + 'price_catalog="zero.json"\n')
        marker = "openai/gpt-6-luna - "
        components = set(entry["usd_per_million"]) | {"search"}
        def diagnostics(text):
            return [set(line.partition(marker)[2].split(", ")) for line in text.splitlines()
                    if line.lstrip().startswith("Zero rates") and marker in line]
        estimate = io.StringIO()
        with redirect_stdout(estimate):
            self.assertEqual(main(["estimate", str(self.path), "--runs", "5"]), 0)
        self.assertEqual(diagnostics(estimate.getvalue()), [components])
        self.assertRegex(estimate.getvalue(), r"Upper bound +USD 0")
        seen = []
        run = io.StringIO()
        def respond(wire):
            seen.append(diagnostics(run.getvalue()))
            return answer(wire)
        with redirect_stdout(run):
            self.assertEqual(main(["run", str(self.path), "--runs", "5"], dispatch=dispatch_for(respond)), 0)
        self.assertEqual(seen, [[components]] * 5)
        self.assertTrue(all(row["cost_kind"] == "calculated" and Decimal(row["cost_usd"]) == 0
                            for row in records(self.directory)))
        estimate = io.StringIO()
        with redirect_stdout(estimate):
            self.assertEqual(main(["estimate", str(self.path), "--runs", "5"]), 0)
        self.assertRegex(estimate.getvalue(), r"0 calls · direct")
        self.assertEqual(diagnostics(estimate.getvalue()), [components])
        never = Mock(side_effect=AssertionError)
        search_on = CONFIG + 'web_search=[true]\n' + budget("0.000001") + 'price_catalog="zero.json"\n'
        self.assertEqual(self.run_plan(search_on, never), {"answered": 5, "pending": 1})
        never.assert_not_called()

    def test_older_direct_journal_preserves_paid_calls_and_releases_only_confirmed_sdk_fixtures(self):
        cfg = CONFIG + budget("2")
        self.run_plan(cfg, answer)
        def simulated(request, credential, *, timeout):
            transport = httpx2.MockTransport(lambda r: httpx2.Response(200, json=answer(json.loads(r.read()))))
            return collect(request, credential.value, timeout, transport)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(main(["run", str(self.path), "--runs", "2"], dispatch=simulated), 0)
        direct, fixture = records(self.directory, "attempts.jsonl")
        self.assertEqual((direct["transport_mode"], fixture["transport_mode"]), ("direct", "fake"))
        with connect(self.directory) as db, db:
            db.execute("""UPDATE exposures SET state='unpriced',cost_usd=NULL,
                          accounting=json_set(accounting,'$.kind','unknown') WHERE attempt_id=?""",
                       (fixture["attempt_id"],))
            db.execute("PRAGMA user_version=2")
        with connect(self.directory, readonly=True) as db:
            self.assertEqual(balance(db), Balance(settled=Decimal(direct["cost_usd"])))
        never = Mock(side_effect=AssertionError)
        self.resume_direct(self.directory, never)
        never.assert_not_called()
        rebuilt, released = records(self.directory, "attempts.jsonl")
        self.assertEqual(rebuilt, direct)
        self.assertEqual((released["cost_kind"], released["cost_usd"], released["accounting"]["token_counts"]),
                         ("fixture", "0", fixture["accounting"]["token_counts"]))
        self.assertEqual(Decimal(released["reservation_usd"]), self.bound)
        self.assertTrue(all(row["outstanding_exposure"] == [] for row in records(self.directory)))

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
        self.assertEqual(self.run_plan(CONFIG + budget(1 + self.bound), calls, runs=2), {"answered": 1, "pending": 1})
        calls.assert_not_called()

    def test_error_evidence_must_cover_tools_and_positive_charges_prevent_resend(self):
        cfg = CONFIG + 'web_search=[true]\n[operations]\nmax_attempts=2\n'
        partial = {"kind": "measured_unbilled", "scope": "search-off token charges", "source": "fixture statement"}
        err = TransportReceipt({"error": {"code": "slow_down"}}, 429, billing_evidence=partial)
        calls = Mock(return_value=err)
        self.run_plan(cfg, calls)
        calls.assert_called_once()
        self.assertEqual(records(self.directory)[0]["outstanding_exposure"][0]["state"], "unresolved")
        calls.return_value = TransportReceipt(err.body, 429, billing_evidence=partial,
                         reported_charge={"amount": "0.01", "currency": "USD", "source": "fixture whole request"})
        self.resume_direct(self.path, calls, resend=True)
        self.resume_direct(self.path, calls, resend=True)
        self.assertEqual(calls.call_count, 2)
        self.assertEqual(records(self.directory)[0]["cost_usd"], "0.01")

    def test_unexpected_hidden_grounding_invalidates_original_search_off_bound(self):
        cfg = CONFIG.replace("providers.openai", "providers.gemini").replace("gpt-6-luna", "gemini-2.5-flash-lite")
        def grounded(wire):
            body = fake_transport(wire)
            body["candidates"][0]["groundingMetadata"] = {"webSearchQueries": ["observed query"]}
            body["usageMetadata"] = {"promptTokenCount": 12, "candidatesTokenCount": 4}
            return body
        calls = Mock(side_effect=grounded)
        self.run_plan(cfg + budget("10"), calls)
        self.assertEqual(self.run_plan(cfg, calls, runs=2), {"answered": 1, "pending": 1})
        calls.assert_called_once()
        prior = records(self.directory)[0]["outstanding_exposure"][0]
        self.assertIsNotNone(prior["reservation_usd"])
        self.assertIsNone(prior["upper_usd"])

    def test_answered_gemini_search_keeps_unbounded_exposure_for_later_search_off(self):
        gemini = CONFIG.replace("providers.openai", "providers.gemini").replace("gpt-6-luna", "gemini-2.5-flash-lite")
        def grounded(wire):
            body = fake_transport(wire)
            body["usageMetadata"] = {"promptTokenCount": 12, "candidatesTokenCount": 4}
            body["candidates"][0]["groundingMetadata"] = {"webSearchQueries": ["daytime sky"]}
            return body
        self.assertEqual(self.run_plan(gemini + "web_search=[true]\n", grounded), {"answered": 1})
        row, = records(self.directory)
        self.assertIn("grounding metadata can omit billed queries", row["accounting"]["missing"])
        self.assertIsNone(row["outstanding_exposure"][0]["upper_usd"])
        never, stops = Mock(side_effect=AssertionError), []
        self.run_plan(gemini + "web_search=[true]\n" + budget("5"), never)
        counts = self.run_plan(gemini + "web_search=[true,false]\n", never, on_stop=lambda _, why: stops.append(why))
        self.assertEqual(counts, {"answered": 1, "pending": 1})
        self.assertEqual(stops, ["1 earlier exposure(s) have no upper bound"])
        never.assert_not_called()

    def test_keyless_estimate_prices_adapter_upgrades_only_for_later_resume(self):
        from dataclasses import replace
        from vectorprobe.planning import planner
        study = self.study(PAIRED)
        target = study.targets[1]
        with patch.object(planner, "offline_mapping", side_effect=previous_mapping):
            legacy = compile_plan(replace(study, targets=(target,), search=(False,)))
            publish(legacy, Mock(side_effect=AssertionError), silent)
        out = io.StringIO()
        with redirect_stdout(out), patch.object(CredentialStore, "read", side_effect=AssertionError):
            self.assertEqual(main(["estimate", str(self.path)]), 0)
        self.assertRegex(out.getvalue(), r"5 calls · offline fixture")
        self.assertRegex(out.getvalue(), r"Later resume +1 call")
        path, = self.root.rglob("*.estimate.summary.json")
        group, = json.loads(path.read_bytes())["pricing"]["later_resume"]["groups"]
        self.assertEqual((group["reason"], group["provider"], group["model"], group["web_search"], group["calls"]),
                         ("upgrade", "anthropic", "claude-haiku-4-5-20251001", False, 1))
