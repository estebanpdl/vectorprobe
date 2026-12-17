"""Joint draws, target-price application and independence from reservation decisions."""

from dataclasses import replace
from decimal import Decimal
import random
from unittest.mock import patch

from tests.execution.test_knowledge import DIRECT, answer
from tests.support import StudyCase, forbid_provider_key_reads
from tests.support.blueprint_models import MODELS, write_draft_prices
from tests.support.campaigns import Interrupted, TestClock, interrupt, silent
from tests.support.forecast_history import CUTOFF, forecast_catalog, gateway, make_request, population, receipt
from vectorprobe.accounting.estimates import price_selection
from vectorprobe.accounting.history_forecast import ForecastCell, forecast
from vectorprobe.accounting.history_pools import HistoryPools
from vectorprobe.accounting.history_usage import DrawTarget
from vectorprobe.accounting.history_weights import MINIMUMS, Minimum
from vectorprobe.accounting.pricing import quote, snapshot
from vectorprobe.accounting.spend import Balance, CapStop, balance, check_cap
from vectorprobe.auth.store import CredentialStore
from vectorprobe.execution.attempts import eligible
from vectorprobe.execution.campaign import read_campaign
from vectorprobe.execution.forecasts import _prices
from vectorprobe.execution.journal import connect
from vectorprobe.execution.runner import publish
from vectorprobe.knowledge import ledger
from vectorprobe.planning.planner import compile_plan


ONE = {k: Minimum(1, 1, 1) for k in MINIMUMS}


def tariff(**changes):
    rates = dict(input="1", cached="0.2", write_short="2", write_long="3", output="5")
    entry = dict(usd_per_million=rates, usd_per_request="0.001", usd_per_search="0.01",
                 input_limit=1_000_000, output_limit=8192)
    return dict(version="test", entry=entry | changes)


def cell(req, prices=None, key="a"):
    return ForecastCell(key, req, "en", prices if prices is not None else tariff())


def pools(rows, *, minimums=ONE):
    return HistoryPools(rows, CUTOFF, {}, minimums=minimums)


def single(req, rows, prices=None, **options):
    return forecast([cell(req, prices)], pools(rows), **options).cells[0]


def project(source, row, target_request, prices=None):
    """Exercise projection without relaxing the pool's matching controls."""
    selected = pools([row]).select(source, "en", prices or tariff())
    member, = selected.bundle.clusters[0].members
    return DrawTarget(target_request, prices or tariff()).project(member, selected.calibration)


def split(row, reasoning):
    tokens = row["attempt"]["tokens"]
    tokens.update(reasoning=reasoning, reported_reasoning=reasoning, non_reasoning_output=tokens["output"] - reasoning)
    ledger._validate(row)
    return row


class HistoryDrawTests(StudyCase):
    def setUp(self):
        super().setUp()
        self.enterContext(forbid_provider_key_reads())

    def test_joint_draws_preserve_usage_pairs(self):
        off, on = make_request(), make_request(search=True)
        rows = [receipt(off, inputs=40), split(receipt(on, 1, inputs=40, cached=8, searches=0, output=8), 2),
                split(receipt(on, 2, inputs=160, cached=80, searches=3, output=60), 17)]
        result = single(on, rows)
        observed = {(d.residual, d.usage.input, d.usage.cached, d.usage.output, d.usage.reasoning,
                     d.usage.search_use, d.usage.search_units) for d in result.draws}
        self.assertEqual(observed, {(0, 40, 8, 8, 2, "not_used", 0), (120, 160, 80, 60, 17, "used", 3)})
        self.assertTrue(all(d.baseline.kind == "paired" for d in result.draws))
        self.assertEqual({d.price.components_usd["search"] for d in result.draws}, {Decimal(0), Decimal("0.03")})
        # The donor's negative search residual can exceed a short target's base.
        long_prompt = "a" * 112
        rows = [receipt(off, prompt=long_prompt, inputs=130),
                receipt(on, prompt=long_prompt, inputs=20, cached=10, searches=1)]
        draw = single(on, rows).draws[0]
        self.assertEqual((draw.residual, draw.usage.input, draw.usage.cached), (-110, 0, 0))

    def test_seeded_forecast_1000_draws_and_campaign_percentiles(self):
        req = make_request()
        other = req | {"prompt": "Other tree?"}
        rows = [receipt(req, i, campaign=i, output=5 if i < 8 else 105) for i in range(10)]
        cells = [cell(req, key="b"), cell(other)]
        state = random.getstate()
        result = forecast(cells, pools(rows), seed=123)
        self.assertEqual(random.getstate(), state)
        self.assertEqual(result.draw_count, 1000)
        self.assertEqual(result.range_status, "empirical")
        self.assertEqual(result, forecast(reversed(cells), pools(reversed(rows)), seed=123))
        first, second = result.cells
        totals = [a.price.estimated_usd + b.price.estimated_usd for a, b in zip(first.draws, second.draws)]
        self.assertEqual(tuple(totals), result.known_totals_usd)
        self.assertEqual(result.estimated_usd, sum(totals) / 1000)
        self.assertEqual((result.p10_usd, result.p90_usd), (sorted(totals)[99], sorted(totals)[899]))
        marginal = sum(sorted(d.price.estimated_usd for d in c.draws)[899] for c in result.cells)
        self.assertNotEqual(result.p90_usd, marginal)
        self.assertNotEqual(result.known_totals_usd, forecast(cells, pools(rows), seed=124).known_totals_usd)
        with self.assertRaises(ValueError):
            forecast([cells[0], cells[0]], pools(rows))

    def test_repeated_setup_shares_only_cluster_and_preserves_recency(self):
        req = make_request()
        rows = [receipt(req, 1, campaign=1, age=30), receipt(req, 2, campaign=2),
                receipt(req, 3, campaign=2, age=30)]
        cells = [cell(req), cell(req, key="repeat")]
        a, b = forecast(cells, pools(rows), seed=44).cells
        self.assertEqual([d.campaign for d in a.draws], [d.campaign for d in b.draws])
        self.assertTrue(any(x.receipt != y.receipt for x, y in zip(a.draws, b.draws)))
        old, recent, member = [sum(d.receipt == row["receipt"] for d in a.draws) for row in rows]
        self.assertTrue(270 < old < 400)
        self.assertTrue(0.27 < member / (member + recent) < 0.4)
        duplicate = forecast(cells, pools(rows + [rows[1]]), seed=44)
        self.assertEqual(duplicate.cells[0].draws, a.draws)

    def test_reprice_usage_including_cache_and_reasoning(self):
        req = make_request()
        row = split(receipt(req, inputs=100, output=23, cached=10), 9)
        row["attempt"]["tokens"].update(billable_input=70, cache_write=20, write_short=8, write_long=12)
        ledger._validate(row)
        prices = tariff(long_input_threshold=99)
        draw = single(req, [row], prices).draws[0]
        self.assertEqual(draw.usage.non_reasoning, 14)
        self.assertEqual(draw.price.components_usd, dict(input=Decimal("0.000140"), cached=Decimal("0.000004"),
                         write_short=Decimal("0.000032"), write_long=Decimal("0.000072"),
                         output=Decimal("0.0001725"), request=Decimal("0.001")))
        self.assertEqual(draw.price.estimated_usd, Decimal("0.0014205"))
        # At the standard threshold exactly, default rates still apply.
        standard = single(req, [row], tariff(long_input_threshold=100)).draws[0]
        self.assertEqual(standard.usage, draw.usage)
        self.assertEqual(standard.price.estimated_usd, Decimal("0.001239"))
        limited = single(req, [row], tariff(input_limit=17, output_limit=5)).draws[0].usage
        self.assertEqual((limited.input, limited.ordinary, limited.cached, limited.write_short, limited.write_long),
                         (17, 12, 2, 1, 2))
        self.assertEqual((limited.output, limited.reasoning), (5, 5))

    def test_prepared_snapshot_reprices_same_draws_without_copying_donor_usd(self):
        req = make_request()
        rows = [receipt(req, i, output=i + 20) for i in range(7)]
        saved = tariff()
        current = tariff(usd_per_million={"input": "5", "output": "15"})
        base = cell(req, saved)
        original = forecast([base], pools(rows), seed=36)
        changed = forecast([replace(base, prices=current)], pools(rows), seed=36)
        self.assertEqual([d.usage for d in original.cells[0].draws], [d.usage for d in changed.cells[0].draws])
        self.assertGreater(changed.estimated_usd, original.estimated_usd)
        combined = forecast([base, cell(req, current, key="second")], pools(rows), seed=36)
        self.assertEqual(combined.cells[0].draws, original.cells[0].draws)
        self.assertEqual(combined.cells[0].quote, quote(req, saved))
        self.assertEqual(combined.cells[1].quote, quote(req, current))
        self.assertNotEqual(combined.cells[0].estimated_usd, combined.cells[1].estimated_usd)

    def test_november_fallback_and_reservation_invariance(self):
        req = make_request("openai", MODELS["openai"], search=True)
        prices = snapshot(forecast_catalog(), req)
        plain = forecast([cell(req, prices)], pools([]))
        point, = plain.cells
        self.assertEqual((point.basis, point.sample["date"], point.sample["route"]),
                         ("november_sample", "2026-11-30", "direct"))
        self.assertTrue(point.sample["source"])
        self.assertEqual(point.draws[0].usage.search_units, point.sample["searches"])
        self.assertEqual(plain.estimated_usd, point.quote.subtotal)
        self.assertEqual((plain.range_status, plain.p10_usd, plain.p90_usd), ("point_only", None, None))
        self.assertIsNone(point.quote.bound)
        self.assertEqual((plain.unbounded_calls, plain.upper_usd, plain.incomplete_calls), (1, None, 0))
        self.assertEqual(single(req, [], prices, allow_november=False).basis, "heuristic")
        early = HistoryPools([], CUTOFF.replace(month=11, day=29), {})
        self.assertEqual(forecast([cell(req, prices)], early).cells[0].basis, "heuristic")
        observed = single(req, [receipt(req, searches=0, inputs=21)], prices)
        self.assertEqual((observed.basis, observed.sample, observed.draws[0].usage.search_units), ("setup", None, 0))
        self.assertNotEqual(point.estimated_usd, observed.estimated_usd)
        self.assertEqual(point.quote, observed.quote)

        bounded = make_request()
        current = tariff()
        before = quote(bounded, current)
        balance = Balance(settled=Decimal("1"), reserved=before.bound)
        cap = str(balance.settled + before.bound)
        items = [("prepared retry", bounded, current), ("new", bounded, current)]
        for output in (1, 127):
            changed = single(bounded, [receipt(bounded, output=output)], current)
            self.assertEqual(changed.quote, before)
            selected, _ = price_selection(items, "direct", {"max_usd": cap}, balance)
            self.assertEqual(Decimal(selected["additional_upper_usd"]), before.bound)
            self.assertEqual(selected["individually_blocked"], 1)
            with patch("vectorprobe.accounting.spend.balance", return_value=balance):
                with self.assertRaises(CapStop):
                    check_cap(None, cap, changed.quote.bound)
                check_cap(None, str(Decimal(cap) + before.bound), changed.quote.bound)
            self.assertEqual(balance.reserved, before.bound)

    def test_incomplete_tool_prices_and_gemini_proxies_stay_partial(self):
        req = make_request("gemini", MODELS["gemini"], search=True)
        row = receipt(req)
        row["attempt"]["search"].update(observed="used", basis="proxy", proxy_count=2)
        price = snapshot(forecast_catalog(), req)
        result = forecast([cell(req, price)], pools([row]))
        item, = result.cells
        self.assertEqual(item.basis, "november_sample")
        self.assertIsNone(item.draws[0].usage.search_units)
        self.assertIn("unknown search units", result.missing)
        self.assertEqual(result.range_status, "partial")
        self.assertEqual(result.incomplete_calls, 1)
        self.assertGreater(result.known_subtotal_usd, 0)
        self.assertIsNone(result.estimated_usd)
        self.assertIsNone(result.p90_usd)
        on = make_request(search=True)
        zero = receipt(on, searches=0)
        free = single(on, [zero], tariff(usd_per_search=None))
        self.assertIsNotNone(free.estimated_usd)
        unpriced = single(on, [zero, receipt(on, 1, searches=1, age=900)], tariff(usd_per_search=None), draws=1)
        self.assertEqual(unpriced.draws[0].usage.search_units, 0)
        self.assertIn("missing search price", unpriced.missing)
        self.assertIsNone(unpriced.estimated_usd)
        missing = single(on, [zero], {"version": "none", "entry": None})
        self.assertIsNone(missing.estimated_usd)
        self.assertIn("missing catalog entry", missing.missing)
        self.assertEqual(missing.known_subtotal_usd, 0)

    def test_zero_thinking_budget_preserves_billed_gemini_thoughts(self):
        req = make_request("gemini", generation={"max_output_tokens": 128, "thinking_budget": 0})
        row = split(receipt(req, output=624), 560)
        item = single(req, [row])
        self.assertEqual(item.basis, "setup")
        draw = item.draws[0]
        self.assertEqual((draw.usage.output, draw.usage.reasoning, draw.usage.non_reasoning), (624, 560, 64))
        self.assertEqual(draw.price.components_usd["output"], Decimal("0.003120"))
        self.assertEqual(item.quote, quote(req, tariff()))

    def test_output_limit_requires_consistent_evidence_across_the_whole_bundle(self):
        req = make_request(generation={"max_output_tokens": 16})
        rows = [receipt(req, output=14), receipt(req, 1, output=19, age=900)]
        prices = tariff(output_limit=5)
        self.assertEqual(single(req, rows[:1], prices).draws[0].usage.output, 5)
        draw = single(req, rows, prices, draws=1).draws[0]
        self.assertEqual(draw.receipt, rows[0]["receipt"])
        self.assertEqual(draw.usage.output, 14)
        unknown = make_request(generation={})
        self.assertEqual(single(unknown, [receipt(unknown, output=14)], prices).draws[0].usage.output, 14)

    def test_only_tighter_supported_limits_clip_in_their_native_units(self):
        for provider in ("gemini", "xai", "openai"):
            req = make_request(provider, generation={"max_output_tokens": 40})
            row = split(receipt(req, output=35), 20)
            tighter = req | {"generation": {"max_output_tokens": 10}}
            usage = project(req, row, tighter)
            expected = (10, 10) if provider == "openai" else (30, 20)
            self.assertEqual((usage.output, usage.reasoning), expected)
            exceeded = split(receipt(tighter, output=35), 20)
            self.assertEqual(single(tighter, [exceeded]).draws[0].usage.output, 35)
        req = make_request("gemini", generation={"max_output_tokens": 18, "thinking_budget": 24})
        row = split(receipt(req, output=35), 20)
        tighter = req | {"generation": {"max_output_tokens": 10, "thinking_budget": 6}}
        self.assertEqual(project(req, row, tighter).output, 16)
        # A contradicted or dynamic thought budget leaves the visible limit independent.
        for budget in (0, 12, -1):
            source = req | {"generation": {"max_output_tokens": 18, "thinking_budget": budget}}
            observed = split(receipt(source, output=35), 20)
            self.assertEqual(project(source, observed, tighter).output, 30)
        unknown = receipt(req, output=35)
        self.assertEqual(project(req, unknown, tighter).output, 35)
        self.assertIsNone(project(req, unknown, tighter).reasoning)

    def test_weaker_or_incomparable_limits_preserve_receipt_counts(self):
        source = make_request("gemini", generation={"max_output_tokens": 12, "thinking_budget": 0})
        row = split(receipt(source, output=35), 20)
        looser = make_request("gemini", generation={"max_output_tokens": 13, "thinking_budget": 10})
        usage = project(source, row, looser)
        self.assertEqual((usage.output, usage.reasoning), (35, 20))
        # Equal numeric settings do not make an aggregate limit evidence of a visible limit.
        source = make_request("openai")
        row = split(receipt(source, output=35), 20)
        usage = project(source, row, make_request("gemini"), tariff(output_limit=10))
        self.assertEqual((usage.output, usage.reasoning), (35, 20))

    def test_context_is_per_turn_and_search_limits_require_donor_evidence(self):
        def request(limit):
            return make_request("anthropic", search=True, search_options={"max_uses": limit},
                                wire={"tools": [{"name": "web_search", "max_uses": limit}]})

        def observed(req):
            row = receipt(req, inputs=450)
            row["attempt"]["search"].update(observed="used", reported_count=4, count=4, basis="reported",
                                            paths=["$.usage.server_tool_use.web_search_requests"])
            ledger._validate(row)
            return row

        req = request(2)
        prices = tariff(input_limit=100)
        row = observed(req)
        draw = single(req, [row], prices).draws[0]
        self.assertEqual((draw.usage.search_units, draw.usage.input), (4, 450))
        self.assertEqual(draw.price.components_usd["search"], Decimal("0.04"))
        self.assertEqual(project(req, row, request(1), prices).search_units, 4)
        source = request(5)
        clipped = project(source, observed(source), req, prices)
        self.assertEqual((clipped.search_units, clipped.input), (2, 300))

    def test_gateway_engine_limits_and_returned_extra_results(self):
        exa = gateway(True, search_options={"engine": "exa", "max_uses": 3,
                                                         "max_tool_calls": 2, "max_results": 13})
        prices = tariff(openrouter_search=forecast_catalog()["openrouter_search"])
        row = receipt(exa, route=exa["route"], engine="exa", searches=5)
        row["attempt"]["search"]["billed_extra_results"] = 3
        ledger._validate(row)
        draw = single(exa, [row], prices).draws[0]
        self.assertEqual((draw.usage.engine, draw.usage.search_units, draw.usage.billed_extra_results),
                         ("exa", 5, 3))
        self.assertEqual(draw.price.components_usd["search"], Decimal("0.035"))
        self.assertEqual(draw.price.components_usd["extra_results"], Decimal("0.003"))
        self.assertEqual(draw.price.components_usd["request"], Decimal("0.001"))
        row["attempt"]["search"]["billed_extra_results"] = 14
        self.assertEqual(single(exa, [row], prices).draws[0].usage.billed_extra_results, 14)
        row["attempt"]["search"]["billed_extra_results"] = 16
        ledger._validate(row)
        self.assertEqual(single(exa, [row], prices).draws[0].usage.billed_extra_results, 16)
        source = gateway(True, search_options={"engine": "exa", "max_uses": 6,
                                                            "max_tool_calls": 5, "max_results": 13})
        donor = receipt(source, route=source["route"], engine="exa", searches=5)
        donor["attempt"]["search"]["billed_extra_results"] = 14
        ledger._validate(donor)
        limited = project(source, donor, exa, prices)
        self.assertEqual((limited.search_units, limited.billed_extra_results), (2, 6))
        native = gateway(True, search_options={"engine": "native", "max_uses": 1})
        native["gateway_endpoint"] = {"tag": native["route"], "provider": "Willow", "native_web_search": True,
                                      "published_prices": {"web_search": "0.045"}}
        current = receipt(native, route=native["route"], engine="native", searches=3)
        result = single(native, [row, current], prices)
        self.assertEqual(result.draws[0].price.components_usd["search"], Decimal("0.135"))
        self.assertEqual(result.draws[0].usage.engine, "native")
        self.assertIsNone(result.draws[0].usage.billed_extra_results)
        sample = snapshot(forecast_catalog(), exa)["search_estimate"]
        mismatch = single(native, [row], prices | {"search_estimate": sample})
        self.assertEqual((mismatch.basis, mismatch.sample), ("heuristic", None))
        fallback = gateway(gateway_pool=[{"tag": "willow/primary"}])
        result = single(fallback, [], prices)
        self.assertIsNone(result.quote.bound)
        self.assertIn("Fallback routing", " ".join(result.qualifications))

    def test_mixed_estimate_keeps_fallback_constant_and_missing_charges_visible(self):
        off, on = make_request(), make_request(search=True)
        donors = population(off, 12)
        result = forecast([cell(off), cell(on, key="b")], pools(donors, minimums=None))
        self.assertEqual(result.range_status, "conditional_on_points")
        self.assertEqual(result.cells[1].basis, "heuristic")
        self.assertEqual(result.cells[1].draws[0].usage.search_units, 1)
        prices = tariff(usd_per_million={"input": "2"})
        mixed = forecast([cell(off), cell(on, prices, key="b")], pools(donors))
        self.assertIn("missing output price", mixed.missing)
        self.assertEqual((mixed.estimated_usd, mixed.p10_usd, mixed.p90_usd), (None, None, None))
        self.assertGreater(mixed.known_subtotal_usd, mixed.cells[0].estimated_usd)
        empty = forecast([], pools([]))
        self.assertEqual((empty.range_status, empty.estimated_usd, empty.p90_usd), ("empty", 0, None))

    def test_reserved_tariff_and_outstanding_cap_stop_survive_forecast_changes(self):
        write_draft_prices(self.root)
        plan = compile_plan(self.study(DIRECT))
        with patch.object(CredentialStore, "read", return_value={"openai": "test-only-key"}), \
                patch("vectorprobe.providers.direct.subprocess.run", side_effect=AssertionError), \
                self.assertRaises(Interrupted):
            publish(plan, None, silent, clock=TestClock(), fault=interrupt("after_prepared"), dispatch=answer)
        with connect(plan.study.output / plan.run_id, readonly=True) as db:
            campaign = read_campaign(db)
            job, = campaign.jobs.values()
            intent = eligible(db, job)
            self.assertTrue(intent.prepared_id)
            original, = db.execute("SELECT * FROM exposures")
            outstanding = balance(db)
            self.assertGreater(outstanding.reserved, 0)
            # Changing the proposed catalog cannot reprice a prepared dispatch.
            campaign.manifest["policy"]["budget"]["catalog"] = {"version": "new", "entries": []}
            req = job.cell.request
            prices, revision = _prices(db, campaign, intent, req)
            self.assertEqual((prices["version"], revision), ("fixture-1", original["pricing_revision"]))
            estimates = []
            for output in (5, 81):
                item = single(req, [receipt(req, inputs=80, output=output)], prices)
                self.assertEqual(item.basis, "setup")
                estimates.append(item.estimated_usd)
                self.assertEqual(item.quote.bound, outstanding.reserved)
                with self.assertRaises(CapStop):
                    check_cap(db, str(outstanding.reserved), item.quote.bound)
                check_cap(db, str(outstanding.reserved), item.quote.bound, excluding=intent.prepared_id)
            self.assertNotEqual(*estimates)
            self.assertEqual(balance(db), outstanding)
            self.assertEqual(db.execute("SELECT * FROM exposures").fetchone(), original)

    def test_decimal_summation_keeps_small_charges_beside_large_points(self):
        req = make_request()
        tiny = tariff(usd_per_request="0.0000000000000000001", usd_per_million={"input": "0", "output": "0"})
        high = tariff(usd_per_request="1000000000000000000000",
                      usd_per_million={"input": "0", "output": "0"}, usd_per_search="0")
        cells = [cell(req, tiny), cell(make_request(search=True), high, key="point")]
        result = forecast(cells, pools([receipt(req)]))
        exact = Decimal("1000000000000000000000.0000000000000000001")
        self.assertEqual((result.estimated_usd, result.p10_usd, result.p90_usd), (exact,) * 3)

    def test_xai_turn_tier_and_missing_cache_rate(self):
        req = make_request("xai", MODELS["xai"], search=True)
        row = receipt(req, inputs=240000)
        row["attempt"]["search"].update(observed="used", reported_count=2, count=2, basis="reported",
                                        paths=["$.usage.server_side_tools_used"])
        ledger._validate(row)
        value = single(req, [row], snapshot(forecast_catalog(), req))
        self.assertIn("input tier of individual server-side turns", value.missing)
        self.assertIsNone(value.estimated_usd)
        unknown = tariff(usd_per_million={"input": "1", "output": "1"})
        off = make_request()
        partial = single(off, [receipt(off, cached=5)], unknown)
        self.assertIn("missing cached price", partial.missing)
        self.assertEqual(partial.known_subtotal_usd, Decimal("0.001045"))
        self.assertIsNone(partial.quote.bound)
