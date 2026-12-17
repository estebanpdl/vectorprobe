"""Leakage, matched tariff and interval contracts for offline historical reconstructions."""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from hashlib import sha256

from tests.support import StudyCase, forbid_provider_key_reads
from tests.support.blueprint_models import MODELS
from tests.support.forecast_history import CUTOFF, forecast_catalog, make_request, population, receipt
from vectorprobe.accounting.backtest_folds import Observation, paired_overhead, split
from vectorprobe.accounting.backtest_metrics import common_scores, report, summarize
from vectorprobe.accounting.forecast_backtest import Launch, SampleSource, compare
from vectorprobe.accounting.pricing import quote, snapshot
from vectorprobe.knowledge.observations import canonical


def prices(**changes):
    rates = dict(input="1", cached="0.2", write_short="2", write_long="3", output="5")
    entry = dict(usd_per_million=rates, usd_per_search="0.012", input_limit=65536, output_limit=8192)
    return dict(version="launch", entry=entry | changes)


def observed(req, index=0, *, campaign=50, kind="calculated", amount="0.01", **fields):
    row = receipt(req, index, campaign=campaign, **fields)
    row.update(cost_kind="reported" if kind == "provider_reported" else kind, cost_usd=amount)
    row["attempt"].update(charge_kind=kind, exposure="settled" if amount is not None else "unpriced",
                          settled_usd=amount)
    return Observation(row)


def launches(rows, req, tariff):
    return {o.row["receipt"]: Launch(req, tariff) for o in rows}


class ForecastBacktestTests(StudyCase):
    def setUp(self):
        super().setUp()
        self.enterContext(forbid_provider_key_reads())

    def test_backtest_cuts_off_all_held_out_attempts(self):
        req = make_request()
        first = observed(req)
        retry = observed(req, 1, age=-1)
        retry.row["attempt"].update(ordinal=2, previous_attempt_id=first.row["receipt"],
                                     job_id=first.row["attempt"]["job_id"], reason="retry")
        earlier = observed(req, campaign=1, age=2)
        corrected = Observation(earlier.row | {"cost_usd": "9"}, CUTOFF + timedelta(seconds=1))
        boundary = observed(req, campaign=2)
        later = observed(req, campaign=3, age=-2)
        related = observed(req, campaign=4, age=1)
        linked = observed(req, campaign=5, age=1)
        linked.row["attempt"]["previous_attempt_id"] = first.row["receipt"]
        copied = Observation(first.row | {"campaign": "copy", "observed_at": earlier.row["observed_at"]})
        copied.row["attempt"] = first.row["attempt"] | {"dispatched_at": earlier.row["observed_at"]}
        data = [later, retry, earlier, corrected, first, earlier, boundary, related, linked, copied]
        fold = split(data, first.row["campaign"], related=[related.row["campaign"]])
        self.assertEqual(fold.cutoff, CUTOFF)
        self.assertEqual(fold.training, (earlier,))
        self.assertEqual(len(fold.held), 2)
        self.assertEqual(fold.exclusions["copies_or_superseded"], 1)
        self.assertEqual(fold.exclusions["linked"], 2)
        cell, = compare(fold, launches([first], req, prices()), {})
        self.assertEqual((cell.attempts, cell.actual_usd), (2, Decimal("0.02")))
        self.assertEqual(split(reversed(data), first.row["campaign"],
                               related=[related.row["campaign"]]), fold)

    def test_prompt_families_and_sample_sources_are_held_out(self):
        req = make_request("openai", MODELS["openai"], search=True)
        launch = snapshot(forecast_catalog(), req)
        held = replace(observed(req, searches=1), prompt_family="tree")
        similar = replace(observed(req, campaign=2, age=2, prompt="Another tree?", searches=2),
                          prompt_family="tree")
        other = observed(req, campaign=3, age=1, prompt="Mountain?", searches=2)
        data = [held, similar, other]
        fold = split(data, held.row["campaign"], exclude_families=True)
        self.assertEqual(fold.training, (other,))
        self.assertEqual(len(split(data, held.row["campaign"]).training), 2)
        saved = launches([held], req, launch)
        good = SampleSource(CUTOFF - timedelta(seconds=1), frozenset({"elsewhere"}), frozenset({"mountain"}))
        result, = compare(fold, saved, {}, source=good)
        self.assertEqual((result.sample, result.basis), ("eligible", "november_sample"))
        for bad in (None, replace(good, available_at=CUTOFF), replace(good, families=None),
                    replace(good, families=frozenset({"tree"})), replace(good, campaigns=frozenset({fold.campaign})),
                    replace(good, receipts=frozenset({held.row["receipt"]}))):
            item, = compare(fold, saved, {}, source=bad)
            self.assertEqual((item.sample, item.basis), ("excluded", "heuristic"))
            self.assertEqual(summarize([item])["historical_baseline_available"], 0)
            expected = quote(req, launch | {"search_estimate": None},
                             learned_tokens={"output": {"median": 12, "count": 1}, "reasoning": None,
                                             "observed_at": other.row["observed_at"]})
            self.assertEqual(item.predictions["baseline"].usd, expected.subtotal)
        self.assertIsNotNone(launch["search_estimate"])

    def test_retry_never_substitutes_its_tariff_for_the_first_selection(self):
        req = make_request()
        first = observed(req)
        second = observed(req, 1, kind="provider_reported", amount="0.02", age=-1)
        second.row["attempt"].update(ordinal=2, previous_attempt_id=first.row["receipt"],
                                      job_id=first.row["attempt"]["job_id"], reason="retry")
        pair = split([first, second], first.row["campaign"])
        saved = launches([second], req, prices(usd_per_request="50"))
        gap, = compare(pair, saved, {})
        self.assertEqual((gap.sample, gap.basis, gap.evidence), ("selection_unavailable", "unavailable", "mixed"))
        self.assertFalse(gap.matched)
        saved.update(launches([first], req, prices()))
        matched, = compare(pair, saved, {})
        self.assertEqual((matched.actual_usd, matched.evidence), (Decimal("0.03"), "mixed"))
        self.assertEqual(matched.predictions["baseline"].usd, quote(req, prices()).subtotal)
        self.assertEqual(summarize([matched])["strata"]["mixed"]["cells"], 1)

    def test_backtest_baseline_and_strata(self):
        req = make_request()
        held = [observed(req, 1, kind="provider_reported", amount="0"), observed(req, 2, amount="0.05"),
                observed(req, 3, kind="unpriced", amount=None), observed(req, 4)]
        training = [Observation(row) for row in population(req, 12, age=1, inputs=50, output=30)]
        data = held + training
        fold = split(data, held[0].row["campaign"])
        saved = launches(held, req, prices())
        saved[held[3].row["receipt"]] = Launch(req, None)
        result = compare(fold, saved, {"entries": []}, seed=41)
        self.assertEqual(result, compare(split(reversed(data), fold.campaign), saved, {}, seed=41))
        self.assertEqual({r.key for r in result}, {o.row["attempt"]["job_id"] for o in held})
        digest = sha256(canonical(prices()).encode()).hexdigest()
        for item in result:
            if item.basis == "unavailable":
                self.assertFalse(item.matched)
                self.assertEqual(item.sample, "tariff_unavailable")
                continue
            self.assertEqual(item.tariff_digest, digest)
            self.assertTrue(item.learned)
            self.assertEqual(item.predictions["baseline"].usd, Decimal("0.000169"))
            self.assertEqual(item.predictions["raw_input"].usd, Decimal("0.0002"))
            # The target's 19-token base scales to ceil(19 * 50 / 18) = 53.
            self.assertEqual(item.predictions["calibrated"].usd, Decimal("0.000203"))
        summary = report(result)
        run = summary["run"]
        self.assertEqual(run, summary["providers"]["openai"])
        self.assertEqual((run["planned"], run["matched"], run["inputs"]["n"]), (4, 2, 3))
        self.assertEqual(run["evidence"]["unpriced"], 1)
        self.assertEqual(run["strata"]["unpriced"]["methods"]["calibrated"]["n"], 0)
        zero = run["strata"]["provider_reported"]["methods"]["baseline"]
        self.assertEqual(zero["settled_usd"], 0)
        self.assertIsNone(zero["relative_pct"])
        self.assertIsNone(zero["mape_pct"])
        self.assertEqual(run["methods"]["calibrated"]["signed_usd"], Decimal("-0.049594"))
        self.assertEqual(run["methods"]["calibrated"]["relative_pct"], -99.188)
        self.assertEqual(run["methods"]["calibrated"]["mae_usd"], Decimal("0.025"))

    def test_backtest_reports_nominal_and_observed_coverage(self):
        req = make_request()
        training = [Observation(row) for row in population(req, 15, age=1, inputs=50, output=30)]
        held = [observed(req, 1, amount="0.000203"), observed(req, 2, amount="0.001")]
        fold = split(held + training, held[0].row["campaign"])
        saved = launches(held, req, prices())
        cells = compare(fold, saved, {}, seed=22)
        summary = summarize(cells)
        self.assertEqual((summary["exact"], summary["history_pct"]), (2, 100))
        score = summary["methods"]["calibrated"]
        self.assertEqual(score["coverage"], dict(nominal_pct=80, hits=1, n=2, pct=50, status="provisional"))
        self.assertFalse(score["matched_interval"]["included"])
        self.assertEqual(score["matched_interval"]["p10_usd"], Decimal("0.000406"))
        self.assertIsNone(summary["methods"]["baseline"]["coverage"]["pct"])
        points = compare(fold, saved, {}, counts=(16, 40, 100, 200))
        cold = summarize(points)
        self.assertEqual(cold["complete_fallback"], 2)
        coverage = cold["methods"]["calibrated"]["coverage"]
        self.assertEqual((coverage["hits"], coverage["n"], coverage["pct"]), (0, 0, None))
        self.assertIsNone(cold["methods"]["calibrated"]["matched_interval"])
        mixed = summarize([points[0], cells[1]])["methods"]["calibrated"]
        self.assertEqual(mixed["matched_interval"]["kind"], "conditional_on_points")
        self.assertEqual(mixed["coverage"]["n"], 1)

    def test_threshold_scores_keep_the_same_settlements_and_prices(self):
        req = make_request()
        rows = [observed(req, 1), observed(req, 2)]
        fold = split(rows, rows[0].row["campaign"])
        items = compare(fold, launches(rows, req, prices()), {})
        first, second = items
        gap = replace(second.predictions["raw_input"], usd=None, missing=("unknown search units",))
        partial = replace(second, predictions=second.predictions | {"raw_input": gap})
        results = common_scores({"full": items, "partial": (partial, first)})
        for methods in results.values():
            for score in methods.values():
                self.assertEqual((score["n"], score["settled_usd"]), (1, first.actual_usd))
        for wrong in ((first,), (first, first), (first, replace(second, tariff_digest="different"))):
            with self.assertRaises(ValueError):
                common_scores({"full": items, "other": wrong})

    def test_raw_input_replays_identical_receipts_and_missing_prices_stay_partial(self):
        req = make_request(prompt="A slightly longer prompt for a short answer")
        data = [Observation(receipt(req, i, campaign=i // 5, prompt=f"Tree {i % 5}?", age=1,
                                    inputs=20 if i % 2 else 60, output=40 if i % 2 else 12)) for i in range(15)]
        held = observed(req)
        fold = split(data + [held], held.row["campaign"])
        saved = launches([held], req, prices())
        item, = compare(fold, saved, {}, seed=31)
        raw, calibrated = item.predictions["raw_input"], item.predictions["calibrated"]
        self.assertEqual(set(raw.draws), {Decimal("0.00022"), Decimal("0.00012")})
        self.assertNotEqual(raw.inputs, calibrated.inputs)
        for old, new in set(zip(raw.draws, calibrated.draws, strict=True)):
            known_output = 40 if old == Decimal("0.00022") else 12
            self.assertEqual(new, Decimal(int(calibrated.inputs) + known_output * 5) / 1_000_000)
        incomplete = launches([held], req, prices(usd_per_million={"input": "1"}))
        partial, = compare(fold, incomplete, {})
        self.assertFalse(partial.matched)
        self.assertEqual(summarize([partial])["history_pct"], 0)

    def test_overhead_counts_unique_pairs_even_when_unpriced(self):
        observations = []
        for i in range(5):
            for search in (False, True):
                req = make_request(search=search)
                observations.append(observed(req, i, campaign=i, inputs=50 + (i - 1 if search else 0),
                                             kind="unpriced", amount=None))
        unmatched = observed(make_request(), campaign=100)
        stats = paired_overhead(observations + observations + [unmatched])["openai"]
        self.assertEqual(stats, dict(pairs=5, campaigns=5, prompt_texts=1, p10=-1, median=1, p90=3))
