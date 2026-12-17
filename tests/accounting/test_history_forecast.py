"""Calibrate search-off input and select whole observations without dispatch or repricing."""

from datetime import timedelta
import json
from unittest.mock import patch

from tests.execution.test_knowledge import DIRECT, answer
from tests.support import StudyCase, forbid_provider_key_reads
from tests.support.blueprint_models import MODELS, write_draft_prices
from tests.support.campaigns import TestClock, silent
from tests.support.forecast_history import CUTOFF, forecast_catalog, gateway, make_request, population, receipt
from vectorprobe.accounting.history_pools import HistoryPools
from vectorprobe.accounting.history_weights import MINIMUMS, Minimum, band
from vectorprobe.accounting.pricing import load_catalog, quote, snapshot
from vectorprobe.auth.store import CredentialStore
from vectorprobe.execution.runner import publish
from vectorprobe.knowledge import ledger
from vectorprobe.knowledge.evidence import load_history, lookup
from vectorprobe.knowledge.observations import canonical, received_view
from vectorprobe.planning.planner import compile_plan


ONE = {name: Minimum(1, 1, 1) for name in MINIMUMS}


def samples(pool):
    return [s for cluster in pool.clusters for s in cluster.members]


def select(rows, req, *, language="en", minimums=ONE, catalog=None):
    return HistoryPools(rows, CUTOFF, catalog or {}, minimums=minimums).select(
        req, language, snapshot(catalog, req) if catalog else {})


class HistoryForecastTests(StudyCase):
    def setUp(self):
        super().setUp()
        self.enterContext(forbid_provider_key_reads())

    def test_pool_thresholds_and_prompt_diversity(self):
        req = make_request()
        relaxed = make_request(generation={"max_output_tokens": 128, "temperature": 0.2})
        for name, donor, n in (("setup", req, 8), ("model", relaxed, 20),
                               ("provider", make_request(model="forest"), 50),
                               ("compatible_history", make_request("xai"), 100)):
            with self.subTest(basis=name):
                rows = population(donor, n)
                miss = select(rows[:-1], req, minimums=None).bundle
                self.assertIsNone(miss.coverage.basis)
                self.assertEqual(miss.clusters, ())
                hit = select(rows, req, minimums=None).bundle.coverage
                self.assertEqual((hit.basis, hit.effective_count, hit.prompt_count), (name, n, 5))
                self.assertGreaterEqual(hit.campaign_count, 2)
        # A large number of campaigns cannot rescue two prompts, or vice versa.
        for prompts, campaigns in ((2, 60), (120, 1)):
            rows = [receipt(req, i, campaign=i // prompts, prompt=f"Tree {i % prompts}?") for i in range(120)]
            miss = select(rows, req, minimums=None).bundle.coverage
            self.assertIsNone(miss.basis)
            self.assertEqual((miss.effective_count, miss.prompt_count, miss.campaign_count), (120, prompts, campaigns))
        mixed = population(req, 8) + population(relaxed, 25) + population(make_request("xai"), 100)
        self.assertEqual(select(mixed, req, minimums=None).bundle.coverage.basis, "setup")
        four = [receipt(relaxed, i, campaign=i // 4, prompt=str(i % 4)) for i in range(100)]
        self.assertIsNone(select(four, req, minimums=None).bundle.coverage.basis)
        aged = population(req, 8)
        aged[-1] = receipt(req, 7, campaign=1, prompt="Tree 2?", age=30)
        below = select(aged, req, minimums=None).bundle.coverage
        self.assertLess(below.effective_count, 8)
        self.assertIsNone(below.basis)

    def test_recency_weight_and_repeat_clusters(self):
        req = make_request()
        old = receipt(req, 1, age=30)
        now = receipt(req, 2, repetition=2)
        other = receipt(req, 3, campaign=1, age=30)
        future = receipt(req, 4, campaign=2, age=-0.01)
        rows = [old, now, other, future, old, old]
        pool = select(rows, req).bundle
        self.assertEqual(pool, select(reversed(rows), req).bundle)
        self.assertEqual((pool.coverage.prompt_count, pool.coverage.campaign_count, pool.coverage.raw_count), (1, 2, 5))
        self.assertEqual(pool.coverage.earliest, (CUTOFF - timedelta(days=30)).isoformat())
        self.assertEqual(pool.coverage.latest, CUTOFF.isoformat())
        self.assertEqual(pool.coverage.latest_receipt, now["receipt"])
        self.assertAlmostEqual(pool.coverage.effective_count, 1.8)
        single, repeated = sorted(pool.clusters, key=lambda c: c.weight)
        self.assertEqual(single.weight / repeated.weight, 0.5)
        self.assertEqual(len(repeated.members), 2)
        self.assertAlmostEqual(sum(repeated.weights), 1)
        self.assertEqual(sorted(repeated.weights), [1 / 3, 2 / 3])
        self.assertNotIn(future["receipt"], [s.row["receipt"] for s in samples(pool)])
        repeats = select([receipt(req, i, repetition=i + 1) for i in range(100)], req, minimums=None)
        self.assertEqual(repeats.bundle.coverage.effective_count, 1)
        self.assertIsNone(repeats.bundle.coverage.basis)
        with self.assertRaisesRegex(ValueError, "UTC offset"):
            HistoryPools(rows, CUTOFF.replace(tzinfo=None), {})

    def test_search_off_calibration_and_compatible_fallback(self):
        off = make_request(prompt="a" * 16, model=MODELS["openai"])
        on = off | {"web_search": True}
        req = on | {"prompt": "é" * 8, "system_prompt": "🌳"}
        catalog = forecast_catalog()
        measured = receipt(off, inputs=18)
        pair = receipt(on, inputs=15, output=26, searches=2, cached=4)
        pair["attempt"]["tokens"].update(reasoning=8, non_reasoning_output=18, reported_reasoning=8)
        unpaired = receipt(on, 1, campaign=1, inputs=80, output=4, searches=0)
        # An older ratio of ten has half the weight of the recent ratio of two.
        earlier = receipt(off, 2, campaign=2, inputs=90, age=30)
        result = select([unpaired, earlier, pair, measured], req, catalog=catalog)
        base = result.calibration
        self.assertEqual(base.heuristic, 10)  # 20 UTF-8 bytes and the off allowance of 5.
        self.assertEqual((base.ratio, base.tokens, base.coverage.basis), (2, 20, "setup"))
        paired, other = sorted(samples(result.bundle), key=lambda s: s.residual)
        self.assertEqual((paired.baseline.kind, paired.baseline.receipt), ("paired", measured["receipt"]))
        self.assertEqual((paired.residual, paired.search["count"], paired.tokens["cached_input"]), (-3, 2, 4))
        self.assertEqual((paired.tokens["output"], paired.tokens["reasoning"]), (26, 8))
        self.assertEqual((other.baseline.kind, other.baseline.tokens, other.residual), ("calibrated", 18, 62))
        self.assertEqual((other.search["observed"], other.search["count"], other.tokens["output"]), ("not_used", 0, 4))
        fallback, = samples(select([unpaired], req, catalog=catalog).bundle)
        self.assertEqual((fallback.baseline.kind, fallback.baseline.tokens, fallback.residual), ("heuristic", 9, 71))
        different = receipt(off, 9, campaign=1, repetition=2, inputs=27)
        donor, = samples(select([different, unpaired], req, catalog=catalog).bundle)
        self.assertEqual(donor.baseline.kind, "calibrated")
        self.assertIsNone(donor.baseline.receipt)
        # Another direct provider can calibrate ordinary tokens but never supplies search charges.
        alternate = receipt(make_request("xai", prompt="a" * 16), inputs=60)
        result = select([alternate], req, catalog=catalog)
        self.assertEqual((result.calibration.coverage.basis, result.calibration.tokens), ("compatible_history", 30))
        self.assertIsNone(result.bundle.coverage.basis)

    def test_exact_ratio_and_language_preference_for_the_target_model(self):
        req = make_request()
        local = receipt(req | {"generation": {"max_output_tokens": 128, "temperature": 0.7}}, inputs=21)
        foreign = receipt(req, 2, language="fr", inputs=50)
        result = select([local, foreign], req)
        self.assertEqual((result.calibration.heuristic, result.calibration.tokens), (19, 21))
        self.assertEqual(result.calibration.coverage.basis, "model")
        self.assertFalse(result.calibration.coverage.language_fallback)
        # Calibration and the most specific complete usage bundle can have different bases.
        self.assertEqual(result.bundle.coverage.basis, "setup")
        self.assertTrue(result.bundle.coverage.language_fallback)

    def test_material_controls_and_arms_remain_separate(self):
        req = make_request(search=True, reasoning={"requested": "on", "effective_enabled": True})
        wrong = [
            req | {"reasoning": {"requested": "on", "effective_enabled": False}},
            req | {"reasoning": {"requested": "off", "effective_enabled": False}},
            req | {"generation": {"max_output_tokens": 256}},
            req | {"generation": {"max_output_tokens": 128, "thinking_budget": 64}},
            req | {"search_options": {"search_context_size": "high"}},
            req | {"web_search": False},
        ]
        rows = [receipt(r, i, searches=int(r["web_search"])) for i, r in enumerate(wrong)]
        rows.append(receipt(req, 9, searches=1) | {"served_route": "another endpoint"})
        rows.append(receipt(req, 10, searches=1) | {"served_provider": "another provider"})
        mismatch = receipt(req, 11, searches=1)
        mismatch["attempt"]["served_model"] = "different"
        rows.append(mismatch)
        result = select(rows, req)
        self.assertEqual(result.bundle.coverage.raw_count, 0)
        self.assertEqual(result.calibration.coverage.raw_count, 1)
        row = receipt(req, 12, searches=1)
        row["attempt"]["search"]["unit"] = "web_search_request"
        self.assertIsNone(select([row], req).bundle.coverage.basis)

    def test_pinned_route_requires_a_matching_reported_provider(self):
        req = gateway()
        row = receipt(req) | {"served_provider": "WILLOW"}
        selected = select([row], req)
        self.assertEqual(selected.bundle.coverage.basis, "setup")
        self.assertEqual(selected.calibration.coverage.raw_count, 1)
        self.assertIsNone(samples(selected.bundle)[0].row["served_route"])
        for upstream in (None, "Other", "Willow-East", "Willow/second"):
            with self.subTest(upstream=upstream):
                invalid = row | {"served_provider": upstream}
                result = select([invalid], req)
                self.assertIsNone(result.bundle.coverage.basis)
                self.assertEqual(result.metrics["output"].coverage.raw_count, 0)
                self.assertIsNone(result.calibration.coverage.basis)
        for allowed in ([], ["willow/second"], [req["route"], "willow/second"]):
            with self.subTest(allowed=allowed):
                invalid = row | {"condition": row["condition"] | {"allowed_routes": allowed}}
                self.assertEqual(select([invalid], req).metrics["output"].coverage.raw_count, 0)
        # An explicit unlisted tag cannot fall back to the matching provider name.
        wrong = row | {"served_route": "willow/second"}
        self.assertEqual(select([wrong], req).metrics["output"].coverage.raw_count, 0)

    def test_fallback_pools_need_an_evidenced_tag_even_with_one_endpoint(self):
        req = gateway()
        alternate = gateway(route="willow/second")
        for tags in ([req["route"]], [req["route"], alternate["route"]]):
            pool = gateway(gateway_pool=[{"tag": tag} for tag in tags])
            row = receipt(pool) | {"served_provider": "Willow"}
            self.assertTrue(row["condition"]["allow_fallbacks"])
            self.assertEqual(select([row], req).metrics["output"].coverage.raw_count, 0)
            tagged = row | {"served_route": tags[-1]}
            self.assertEqual(select([tagged], req).bundle.coverage.raw_count, int(len(tags) == 1))
            self.assertEqual(select([tagged], alternate).bundle.coverage.raw_count, int(len(tags) == 2))

    def test_gateway_setup_tracks_routing_policy_across_catalog_refreshes(self):
        first, second = "willow/primary", "willow/second"
        old = gateway(gateway_pool=[{"tag": first}, {"tag": second}])
        current = gateway(gateway_pool=[{"tag": first}, {"tag": "willow/new"}])
        row = receipt(old, route=first)
        self.assertEqual(select([row], current).bundle.coverage.basis, "setup")
        self.assertEqual(select([row], gateway()).bundle.coverage.basis, "model")
        # The original pool still constrains the tag reported on the receipt.
        invalid = row | {"served_route": "willow/new"}
        self.assertIsNone(select([invalid], gateway(route="willow/new")).bundle.coverage.basis)

    def test_pinned_endpoint_names_and_model_aliases_are_exact(self):
        from vectorprobe.accounting import history_compatibility as compatibility

        endpoint = dict(tag="grove-labs/cloud", provider="Grove")
        listing = {"models": {"orchard/alder": {"endpoints": [endpoint]}}}
        self.enterContext(patch.object(compatibility, "read_snapshot", return_value=listing))
        compatibility._endpoint_names.cache_clear()
        self.addCleanup(compatibility._endpoint_names.cache_clear)
        req = gateway()
        for route, vendor, requested, served in (
                ("grove-labs/cloud", "Grove", "orchard/alder", "orchard/alder-20250304"),
                ("birch/fast", "Birch", "orchard/oak-0609", "orchard/oak-20250609")):
            with self.subTest(route=route):
                wire = req["wire"] | {"model": requested, "provider": {"only": [route], "allow_fallbacks": False}}
                pinned = req | {"model": requested, "route": route, "wire": wire}
                row = receipt(pinned) | {"served_provider": vendor}
                row["attempt"]["served_model"] = served
                ledger._validate(row)
                self.assertEqual(select([row], pinned).bundle.coverage.basis, "setup")
                tagged = row | {"served_route": route}
                self.assertEqual(select([tagged], pinned).bundle.coverage.basis, "setup")
                self.assertIsNone(select([row | {"served_provider": vendor + "2"}], pinned).bundle.coverage.basis)
                row["attempt"]["served_model"] = "other/model"
                self.assertIsNone(select([row], pinned).bundle.coverage.basis)

    def test_unlisted_gateway_release_requires_same_stem_and_month_day(self):
        model = "orchard/cedar-small-0317"
        base = gateway()
        req = base | {"model": model, "wire": base["wire"] | {"model": model}}
        row = receipt(req) | {"served_provider": "Willow"}
        row["attempt"]["served_model"] = "orchard/cedar-small-20260317"
        for tag in (None, req["route"]):
            self.assertEqual(select([row | {"served_route": tag}], req).bundle.coverage.basis, "setup")
        self.assertIsNone(select([row | {"served_provider": "Another"}], req).bundle.coverage.basis)
        for wrong in ("orchard/cedar-small-20260318", "orchard/cedar-20260317", "orchard/cedar-small-260317",
                      "orchard/cedar-small-20260317-pro"):
            row["attempt"]["served_model"] = wrong
            self.assertIsNone(select([row], req).bundle.coverage.basis)
        direct = make_request(model=model)
        other = receipt(direct)
        other["attempt"]["served_model"] = "orchard/cedar-small-20260317"
        self.assertIsNone(select([other], direct).bundle.coverage.basis)

    def test_pinned_search_history_pairs_without_inventing_a_tag(self):
        req = gateway()
        search = gateway(True, search_options={"engine": "native"})
        off = receipt(req, inputs=47) | {"served_provider": "Willow"}
        on = receipt(search, inputs=80, searches=1, engine="native") | {"served_provider": "willow"}
        result = select([on, off], search)
        donor, = samples(result.bundle)
        self.assertEqual((donor.baseline.kind, donor.residual), ("paired", 33))
        self.assertIsNone(donor.row["served_route"])
        self.assertEqual(result.metrics["search_units"].coverage.basis, "setup")
        self.assertIsNone(select([on | {"served_provider": "other"}, off], search).bundle.coverage.basis)

    def test_gemini_omitted_cache_read_is_a_labelled_bundle_only_assumption(self):
        req = make_request("gemini")
        row = receipt(req, cached=None)
        tokens = row["attempt"]["tokens"]
        tokens["billable_input"] = tokens["input"]
        ledger._validate(row)
        known = receipt(req, 1, cached=4)
        result = select([row, known], req)
        donors = samples(result.bundle)
        self.assertEqual(sorted(s.tokens["cached_input"] for s in donors), [0, 4])
        self.assertEqual(result.bundle.coverage.bundle_assumptions, ("gemini_omitted_cache_read_assumed_zero",))
        self.assertIsNone(tokens["cached_input"])
        self.assertEqual(result.metrics["cached_input"].coverage.raw_count, 1)
        self.assertEqual(result.metrics["cache"].coverage.raw_count, 1)
        self.assertEqual(select([known], req).bundle.coverage.bundle_assumptions, ())
        self.assertEqual(result.metrics["output"].coverage.bundle_assumptions, ())
        self.assertIsNone(samples(select([row], req).metrics["output"])[0].tokens["cached_input"])
        borrowed = select([row], make_request("xai")).bundle
        self.assertEqual(borrowed.coverage.basis, "compatible_history")
        self.assertEqual(borrowed.coverage.bundle_assumptions, result.bundle.coverage.bundle_assumptions)
        for changes in ({"billable_input": None}, {"billable_input": 37}, {"input": None},
                        {"cache_write": 2}, {"write_short": 0}, {"write_long": 1}):
            invalid = row | {"attempt": row["attempt"] | {"tokens": tokens | changes}}
            self.assertIsNone(select([invalid], req).bundle.coverage.basis)
        other = make_request("mistral")
        missing = receipt(other, cached=None)
        missing["attempt"]["tokens"]["billable_input"] = 38
        self.assertIsNone(select([missing], other).bundle.coverage.basis)
        search = req | {"web_search": True}
        unknown = receipt(search, cached=None)
        unknown["attempt"]["tokens"]["billable_input"] = 38
        blocked = select([unknown], search).bundle
        self.assertIsNone(blocked.coverage.basis)
        self.assertIn("unknown_search_units", blocked.coverage.bundle_issues)

    def test_search_engine_and_served_gateway_route_are_required(self):
        req = gateway(True, search_options={"engine": "exa", "max_results": 5})
        route = req["route"]
        native = gateway(True, search_options={"engine": "native", "max_results": 5})
        rows = [receipt(native, 1, route=route, searches=3, engine="native"),
                receipt(req, 2, route=route, searches=1, engine="native"),
                receipt(req, 3, route=route, searches=1),
                receipt(req, 4, route=None, searches=1, engine="exa")]
        switched = receipt(req, 5, route="willow/second", searches=1, engine="exa")
        switched["condition"]["allowed_routes"].append("willow/second")
        switched["condition"]["allow_fallbacks"] = True
        rows.append(switched)
        self.assertEqual(select(rows, req).metrics["output"].coverage.raw_count, 0)
        selected = select(rows, native)
        self.assertEqual(selected.bundle.coverage.raw_count, 1)
        self.assertEqual(samples(selected.bundle)[0].search["native_units"], 3)
        other = gateway(True, route="willow/second", search_options={"engine": "exa", "max_results": 5})
        self.assertEqual(select(rows, other).metrics["search_units"].coverage.basis, "model")
        exa = receipt(req, 6, route=route, searches=1, engine="exa")
        selected = select([exa], req)
        self.assertIsNone(selected.bundle.coverage.basis)
        self.assertEqual(selected.metrics["search_units"].coverage.basis, "setup")
        self.assertIsNone(selected.metrics["billed_extra_results"].coverage.basis)
        exa["attempt"]["search"]["billed_extra_results"] = 2
        donor, = samples(select([exa], req).bundle)
        self.assertEqual((donor.search["exa_invocations"], donor.search["billed_extra_results"]), (1, 2))
        nonuse = receipt(req, 7, route=route, searches=0)
        self.assertIsNone(select([nonuse], req).bundle.coverage.basis)

    def test_mixed_exa_history_never_selects_only_nonuse(self):
        req = gateway(True, search_options={"engine": "exa", "max_results": 5})
        rows = [receipt(req, i, campaign=i % 4, prompt=f"Tree {i % 10}?", route=req["route"],
                        searches=0 if i % 2 else 2, engine=None if i % 2 else "exa",
                        inputs=40 if i % 2 else 9000, output=12 if i % 2 else 300) for i in range(40)]
        result = select(rows, req, minimums=None)
        self.assertIsNone(result.bundle.coverage.basis)
        self.assertEqual(result.bundle.clusters, ())
        self.assertIn("unitemized_exa_results", result.bundle.coverage.bundle_issues)
        units = samples(result.metrics["search_units"])
        self.assertEqual((len(units), sum(bool(s.search["count"]) for s in units)), (40, 20))
        self.assertEqual(sum(s.tokens["input"] for s in units) / len(units), 4520)
        self.assertIsNone(result.metrics["billed_extra_results"].coverage.basis)
        # When every receipt itemizes the charge, use the whole population.
        for row in rows:
            search = row["attempt"]["search"]
            search.update(engine="exa", exa_invocations=search["count"], billed_extra_results=0)
            ledger._validate(row)
        metered = select(rows, req, minimums=None)
        self.assertEqual(metered.bundle.coverage.basis, "setup")
        self.assertEqual(len(samples(metered.bundle)), 40)
        self.assertEqual(sum(bool(s.search["count"]) for s in samples(metered.bundle)), 20)

    def test_partial_actions_withhold_the_entire_compatible_bundle(self):
        req = make_request(search=True)
        zeros = population(req, 60, searches=0)
        partial = receipt(req, 90, campaign=90, inputs=9000, searches=2)
        partial["attempt"]["search"].update(basis="partial", partial_count=2, count=None)
        ledger._validate(partial)
        result = select([partial, *zeros], req, minimums=None)
        self.assertIsNone(result.bundle.coverage.basis)
        self.assertEqual(result.bundle.clusters, ())
        self.assertIn("partial_search_actions", result.bundle.coverage.bundle_issues)
        self.assertEqual(result.metrics["output"].coverage.raw_count, 61)
        self.assertEqual(result.metrics["search_use"].coverage.raw_count, 61)
        self.assertEqual(result.metrics["search_units"].coverage.raw_count, 60)
        self.assertIsNone(partial["attempt"]["search"]["count"])
        # Neither newer evidence nor incompatible controls can disable a qualified setup.
        future = partial | {"observed_at": (CUTOFF + timedelta(seconds=1)).isoformat()}
        other = partial | {"condition": partial["condition"] | {"generation": {"max_output_tokens": 512}}}
        selected = select([future, other, *zeros], req, minimums=None)
        self.assertEqual(selected.bundle.coverage.basis, "setup")
        self.assertEqual(selected.bundle.coverage.raw_count, 60)

    def test_unknown_execution_cannot_leave_only_the_pinned_nonusers(self):
        req = gateway(True, search_options={"engine": "native"})
        rows = population(req, 10, route=req["route"], searches=0)
        unknown = receipt(req, 20, campaign=2, route=req["route"], searches=2)
        result = select([*rows, unknown], req, minimums=None)
        self.assertIsNone(result.bundle.coverage.basis)
        self.assertEqual(result.bundle.coverage.bundle_issues, ("unverified_search_engine",))
        self.assertEqual(result.metrics["search_units"].coverage.raw_count, 10)
        self.assertNotIn(unknown["receipt"], [s.row["receipt"] for s in samples(result.metrics["output"])])
        known = receipt(req, 21, campaign=2, route=req["route"], searches=2, engine="native")
        selected = select([known, *rows], req, minimums=None)
        self.assertEqual(len(samples(selected.bundle)), 11)

    def test_metric_coverage_cannot_fill_a_missing_bundle(self):
        req = make_request(search=True)
        exact = population(req, 8, searches=1, cached=None)
        relaxed = population(req | {"generation": {"max_output_tokens": 128, "temperature": 0.4}},
                             20, searches=1)
        selected = select(exact + relaxed, req, minimums=None)
        self.assertEqual(selected.metrics["output"].coverage.basis, "setup")
        self.assertIsNone(selected.metrics["reasoning"].coverage.basis)
        self.assertEqual(selected.metrics["cache"].coverage.basis, "model")
        self.assertEqual(selected.bundle.coverage.basis, "model")
        self.assertEqual(selected.bundle.coverage.raw_count, 20)
        partial = receipt(req, 11, output=None, searches=2)
        split = select([partial, exact[0]], req)
        self.assertIsNone(split.bundle.coverage.basis)
        self.assertEqual(split.metrics["cache"].coverage.raw_count, 1)
        self.assertEqual(split.metrics["output"].coverage.raw_count, 1)
        conflict = receipt(req, 12, searches=1)
        conflict["attempt"]["search"].update(count=None, basis="conflict")
        self.assertIsNone(select([conflict], req).metrics["search_use"].coverage.basis)
        gemini = make_request("gemini", search=True)
        proxy = receipt(gemini)
        proxy["served_route"] += "/orchard:generateContent"
        proxy["attempt"]["search"].update(observed="used", basis="proxy", proxy_count=3)
        metrics = select([proxy], gemini).metrics
        self.assertEqual(metrics["search_use"].coverage.basis, "setup")
        self.assertEqual(metrics["proxy_count"].coverage.raw_count, 1)
        self.assertIsNone(metrics["search_units"].coverage.basis)
        self.assertIsNone(metrics["bundle"].coverage.basis)

    def test_length_language_and_threshold_overrides(self):
        self.assertEqual([band(n) for n in (128, 129, 512, 513, 2048, 2049, 8192, 8193)], [0, 1, 1, 2, 2, 3, 3, 4])
        req = make_request()
        adjacent = receipt(req, 1, prompt="é" * 100)
        other = receipt(req, 2, language="fr")
        far = receipt(req, 3, prompt="á" * 300)
        first = select([far, adjacent, other], req).calibration.coverage
        self.assertEqual((first.band_version, first.length_fallback, first.language_fallback), (1, True, False))
        second = select([far, other], req).calibration.coverage
        self.assertEqual((second.raw_count, second.length_fallback, second.language_fallback), (1, False, True))
        self.assertIsNone(select([far], req).bundle.coverage.basis)
        rows = population(req, 6)
        self.assertEqual(select(rows, req, minimums={"setup": Minimum(4, 3, 2)}).bundle.coverage.basis, "setup")
        self.assertIsNone(select(rows, req, minimums=None).bundle.coverage.basis)

    def test_cache_writes_keep_their_tariff_classes(self):
        req = make_request()
        donor = receipt(req, inputs=100, cached=10)
        tokens = donor["attempt"]["tokens"]
        tokens.update(billable_input=70, cache_write=20, write_short=8, write_long=12)
        ledger._validate(donor)
        sample, = samples(select([donor], req).bundle)
        self.assertEqual((sample.tokens["write_short"], sample.tokens["write_long"]), (8, 12))
        alternate = select([donor], make_request("xai"))
        self.assertEqual(alternate.metrics["output"].coverage.basis, "compatible_history")
        self.assertIsNone(alternate.bundle.coverage.basis)
        tokens.update(write_short=None, write_long=None)
        partial = select([donor], req)
        self.assertIsNone(partial.bundle.coverage.basis)
        self.assertEqual(partial.metrics["cache_write"].coverage.basis, "setup")
        self.assertIsNone(partial.metrics["write_long"].coverage.basis)

    def test_paired_private_receipts_from_the_runner(self):
        write_draft_prices(self.root)
        path = self.root / "prices.json"
        catalog = json.loads(path.read_bytes())
        for entry in catalog["entries"]:
            entry["usd_per_search"] = "0.01"
        path.write_text(json.dumps(catalog), encoding="utf-8")
        config = DIRECT + "web_search=[false,true]\n[defaults.generation]\nmax_output_tokens=128\n"
        plan = compile_plan(self.study(config))

        def dispatch(req, *_args, **_kwargs):
            reply = answer(req, output=13, reasoning=3)
            body = reply["raw_response"]
            body["usage"].update(input_tokens=110 if req["web_search"] else 30,
                                 input_tokens_details={"cached_tokens": 6, "cache_write_tokens": 0})
            if req["web_search"]:
                body["output"].insert(0, dict(type="web_search_call", id="call", status="completed",
                                               action=dict(type="search", query="tree")))
            return reply

        with patch.object(CredentialStore, "read", return_value={"openai": "test-only-key"}), \
                patch("vectorprobe.providers.direct.subprocess.run", side_effect=AssertionError):
            self.assertEqual(publish(plan, None, silent, clock=TestClock(), dispatch=dispatch), {"answered": 2})
        rows = ledger.read_attempts()
        target_cell, = [cell for cell in plan.cells if cell.request["web_search"]]
        result = select(rows, target_cell.request, catalog=load_catalog(plan.study.budget.price_catalog))
        donor, = samples(result.bundle)
        self.assertEqual((donor.baseline.kind, donor.baseline.tokens, donor.residual), ("paired", 30, 80))
        self.assertEqual((donor.tokens["output"], donor.tokens["reasoning"], donor.tokens["cached_input"]), (13, 3, 6))
        self.assertEqual((donor.search["count"], donor.search["unit"]), (1, "completed_search_action"))
        self.assertEqual(rows, ledger.read_attempts())

    def test_legacy_failures_and_later_receipts_do_not_change_exact_evidence(self):
        req = make_request(model=MODELS["openai"])
        current = receipt(req)
        legacy = received_view(current)
        original = canonical(current)
        ledger.append([current])
        before = load_history()
        rows = ledger.read_attempts()
        future = receipt(req, 1, age=-1)
        missing = receipt(req, 2)
        missing["attempt"]["delivery"] = "missing"
        held = receipt(req, 3)
        held["attempt"]["outcome"] = "refused"
        disturbed = [legacy, missing, held, future, current | {"outcome": None},
                     current | {"cost_kind": "fixture"}, current | {"adapter": "offline"}]
        prices = snapshot(forecast_catalog(), req)
        initial = quote(req, prices)
        with patch.object(ledger, "read", side_effect=AssertionError), \
                patch.object(ledger, "read_attempts", side_effect=AssertionError):
            result = select(rows + disturbed, req)
        self.assertEqual(result.bundle.coverage.raw_count, 1)
        self.assertEqual(canonical(rows[0]), original)
        self.assertEqual(quote(req, prices), initial)
        self.assertEqual(load_history(), before)
        self.assertIsNone(lookup(before[0], req | {"generation": {"max_output_tokens": 128, "temperature": 0.1}}))
        self.assertIsNone(select([legacy], req).bundle.coverage.basis)
