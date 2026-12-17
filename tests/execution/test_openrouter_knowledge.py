"""Cross-study routing evidence for changing OpenRouter listings."""

from contextlib import redirect_stdout
from io import StringIO
import json

from tests.execution.test_rejection_messages import MANDATORY, answer, observation
from tests.support import StudyCase, forbid_provider_key_reads
from tests.support.blueprint_models import write_draft_prices
from tests.support.forecast_history import gateway, receipt
from tests.support.openrouter import ALTERNATE, ENABLED, MODEL, PREFERRED, endpoint
from vectorprobe.cli import main
from vectorprobe.configuration.schema import StudyError
from vectorprobe.knowledge import catalog, ledger, reliability
from vectorprobe.knowledge.evidence import lookup, rebuild
from vectorprobe.planning.planner import compile_plan


STUDY = ENABLED.replace('transport="direct"', "reasoning=[false,true]") + '\n[budget]\nprice_catalog="prices.json"\n'
GATEWAY_ERROR = {"error": dict(code="unsupported_value", param="reasoning.effort",
                               message="Unsupported value: 'none' is not supported.")}


class GatewayKnowledgeTests(StudyCase):
    def setUp(self):
        super().setUp()
        self.enterContext(forbid_provider_key_reads())

    def single_endpoint(self):
        write_draft_prices(self.root)
        self.publish_routes(endpoint(PREFERRED, "Vendor A"))
        return compile_plan(self.study(STUDY)).cells[0]

    def expanded_pool(self):
        self.publish_routes(endpoint(PREFERRED, "Vendor A"), endpoint(ALTERNATE, "Vendor B"))
        return compile_plan(self.study(STUDY)).cells[0]

    def publish_routes(self, *routes):
        listing = dict(input=["text"], output=["text"], source="https://example.org/endpoints", endpoints=list(routes))
        catalog.publish({MODEL: listing}, [], targeted=True)

    def estimate(self):
        self.write(STUDY.replace("[run]", '[run]\nkey="next"'))
        with redirect_stdout(StringIO()) as out:
            self.assertEqual(main(["estimate", str(self.path), "--json"]), 0)
        return json.loads(out.getvalue())

    def test_endpoint_rejection_stays_with_the_single_endpoint_after_refresh(self):
        off = self.single_endpoint()
        error = {"error": dict(code=400, message=MANDATORY, metadata={"endpoint_tag": PREFERRED})}
        rejected = observation(off, 1, error)
        self.assertEqual(rejected["control"], "reasoning.effort")
        self.assertEqual(rejected["condition"]["allowed_routes"], [PREFERRED])
        ledger.append([rejected])
        original = self.estimate()
        self.assertEqual(original["capability_groups"]["unsupported"]["rejected_cells"], 1)
        self.assertEqual(original["predictions"][0]["receipt"], rejected["receipt"])

        current = self.expanded_pool()
        self.assertIsNone(observation(current, 2, error)["control"])
        expanded = self.estimate()
        prediction = expanded["predictions"][0]
        self.assertEqual(prediction["condition"]["allowed_routes"], [PREFERRED, ALTERNATE])
        self.assertEqual(expanded["capability_groups"]["unsupported"]["rejected_cells"], 0)
        self.assertNotEqual(prediction["source_kind"], "learned")
        self.assertEqual(expanded["eligible_calls"], 2)
        self.assertEqual(ledger.read(), [rejected])

    def test_gateway_validation_in_a_single_endpoint_pool_survives_refresh(self):
        off = self.single_endpoint()
        rejected = observation(off, 1, GATEWAY_ERROR)
        ledger.append([rejected])
        self.publish_routes(endpoint(PREFERRED, "Vendor A"), endpoint(ALTERNATE, "Vendor B"))
        expanded = self.estimate()
        self.assertEqual(expanded["capability_groups"]["unsupported"]["rejected_cells"], 1)
        self.assertEqual(expanded["predictions"][0]["receipt"], rejected["receipt"])

    def test_legacy_rejection_needs_verified_scope_before_it_can_cross_pools(self):
        old = self.single_endpoint()
        current = self.expanded_pool()
        verified = observation(old, 1, GATEWAY_ERROR)
        legacy = verified | {"error": dict(code="unsupported_value", type=None)}
        ledger.append([legacy])
        history = rebuild(ledger.read())
        self.assertEqual(lookup(history, old.request)["rejected"], 1)
        self.assertIsNone(lookup(history, current.request))
        self.assertEqual(ledger.merge_recovered([(verified, old.request)]), 1)
        self.assertEqual(ledger.merge_recovered([(verified, old.request)]), 0)
        self.assertEqual(lookup(rebuild(ledger.read()), current.request)["latest"]["receipt"], verified["receipt"])

        path = self.root / "exchange.json"
        self.assertEqual(ledger.export_file(path), 1)
        self.assertEqual(ledger.import_file(path), 0)
        saved, = json.loads(path.read_text("utf-8"))["observations"]
        self.assertEqual(saved["error"], dict(code="unsupported_value", type=None, gateway_wide=True))
        for change in ({"gateway_wide": "yes"}, {"code": 400}):
            with self.subTest(change=change), self.assertRaises(StudyError):
                ledger.append([saved | dict(receipt="c" * 64, error=saved["error"] | change)])

    def test_endpoint_error_cannot_mask_a_tagged_answer_for_the_larger_pool(self):
        old = self.single_endpoint()
        current = self.expanded_pool()
        forwarded = {"error": GATEWAY_ERROR["error"] | {"metadata": {"endpoint_tag": PREFERRED}}}
        rejected = observation(old, 2, forwarded)
        accepted = answer(current, 1, {"endpoint_tag": PREFERRED}, 19)
        history = rebuild([rejected, accepted])
        self.assertEqual(lookup(history, old.request)["latest"]["receipt"], rejected["receipt"])
        expanded = lookup(history, current.request)
        self.assertEqual(expanded["latest"]["receipt"], accepted["receipt"])
        self.assertEqual(expanded["tokens"]["output"]["median"], 19)
        self.assertEqual(expanded["rejected"], 0)

        undecided = observation(current, 3, forwarded) | {"observed_at": "2026-12-17T00:00:00Z"}
        ledger.append([accepted, rejected, undecided])
        with redirect_stdout(StringIO()) as out:
            self.assertEqual(main(["knowledge", "show", "--model", MODEL, "--json"]), 0)
        group, = json.loads(out.getvalue())["capabilities"]
        self.assertEqual((group["count"], group["rejected"], group["accepted"]), (3, 1, 1))
        self.assertEqual(group["latest"]["receipt"], accepted["receipt"])
        self.assertNotIn("pool_views", group)

    def test_tied_receipts_keep_ledger_order_and_count_only_applicable_rejections(self):
        old = self.single_endpoint()
        current = self.expanded_pool()
        local = observation(old, 1, {"error": dict(code=400, message=MANDATORY)})
        shared = observation(old, 2, GATEWAY_ERROR)
        history = rebuild([local, shared])
        for request, expected in ((old.request, 2), (current.request, 1)):
            decision = lookup(history, request)["latest"]
            self.assertEqual(decision["receipt"], shared["receipt"])
            self.assertEqual(decision["evidence_count"], expected)

    def test_refresh_reuses_rejections_and_output_medians_without_changing_receipts(self):
        write_draft_prices(self.root)
        routes = [endpoint(PREFERRED, "Vendor A"), endpoint(ALTERNATE, "Vendor B")]
        self.publish_routes(*routes)
        off, on = compile_plan(self.study(STUDY)).cells
        rejected = observation(off, 1, GATEWAY_ERROR)
        accepted = answer(on, 2, {"endpoint_tag": PREFERRED}, 22)
        ledger.append([rejected, accepted])

        self.publish_routes(*routes, endpoint("vendor-c", "Vendor C"))
        report = self.estimate()
        self.assertEqual({p["source_kind"] for p in report["predictions"]}, {"learned"})
        model, = report["capability_groups"]["unsupported"]["models"]
        self.assertEqual((model["rejected_cells"], model["answered_cells"]), (1, 1))
        learned, = [g for g in report["pricing"]["selected"]["groups"] if g["learned_tokens"]]
        self.assertEqual(learned["learned_tokens"][0]["output"]["median"], 22)
        self.assertEqual(ledger.read(), [rejected, accepted])
        self.assertEqual(accepted["condition"]["allowed_routes"], [PREFERRED, ALTERNATE])
        self.assertEqual(report["predictions"][0]["condition"]["allowed_routes"],
                         [PREFERRED, ALTERNATE, "vendor-c"])

    def test_accepted_answer_credits_only_the_serving_route_and_matching_policy(self):
        first, other = "willow/primary", "willow/second"
        old = gateway(gateway_pool=[{"tag": first}, {"tag": other}])
        row = receipt(old, route=other)
        history = rebuild([row])
        current = dict(route=other, gateway_pool=[{"tag": other}, {"tag": "willow/third"}])
        self.assertEqual(lookup(history, gateway(**current))["accepted"], 1)
        for request in (old, gateway(route=other), gateway(**current, gateway_zdr=True),
                        gateway(**current, generation={"temperature": 0.25})):
            with self.subTest(request=request):
                self.assertIsNone(lookup(history, request))
        group, = history.values()
        self.assertEqual(group["route"], other)
        self.assertEqual(group["routing"][0]["preferred_route"], first)

    def test_reliability_tracks_the_preference_across_pool_changes(self):
        first, other = "willow/primary", "willow/second"
        old = gateway(gateway_pool=[{"tag": first}, {"tag": other}])
        current = gateway(gateway_pool=[{"tag": first}])
        rows = [receipt(current, 2, route=first), receipt(old, 1, age=1, route=other)]
        report = reliability.report(rows)
        group, = report["providers"]["openrouter"]["models"][old["model"]]["setups"]
        self.assertEqual((group["route"], group["attempts"]), (first, 2))
        self.assertEqual(group["condition"]["allowed_routes"], [first])
        self.assertEqual([r["served_route"] for r in group["routing"]], [other, first])
        self.assertEqual(len(rebuild(rows)), 2)
