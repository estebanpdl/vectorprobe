"""Cross-study routing evidence for changing OpenRouter listings."""

from contextlib import redirect_stdout
from io import StringIO
import json

from tests.execution.test_rejection_messages import answer, observation
from tests.support import StudyCase, forbid_provider_key_reads
from tests.support.blueprint_models import write_draft_prices
from tests.support.forecast_history import gateway, receipt
from tests.support.openrouter import ALTERNATE, ENABLED, MODEL, PREFERRED, endpoint
from vectorprobe.cli import main
from vectorprobe.knowledge import catalog, ledger, reliability
from vectorprobe.knowledge.evidence import lookup, rebuild
from vectorprobe.planning.planner import compile_plan


class GatewayKnowledgeTests(StudyCase):
    def setUp(self):
        super().setUp()
        self.enterContext(forbid_provider_key_reads())

    def test_refresh_reuses_rejections_and_output_medians_without_changing_receipts(self):
        write_draft_prices(self.root)
        study = ENABLED.replace('transport="direct"', "reasoning=[false,true]")
        study += '\n[budget]\nprice_catalog="prices.json"\n'
        routes = [endpoint(PREFERRED, "Vendor A"), endpoint(ALTERNATE, "Vendor B")]
        listing = dict(input=["text"], output=["text"], source="https://example.org/endpoints", endpoints=routes)
        catalog.publish({MODEL: listing}, [], targeted=True)
        off, on = compile_plan(self.study(study)).cells
        error = dict(code="unsupported_value", param="reasoning.effort",
                     message="Unsupported value: 'none' is not supported.")
        rejected = observation(off, 1, {"error": error})
        accepted = answer(on, 2, {"endpoint_tag": PREFERRED}, 22)
        ledger.append([rejected, accepted])

        routes.append(endpoint("vendor-c", "Vendor C"))
        catalog.publish({MODEL: listing}, [], targeted=True)
        self.write(study.replace("[run]", '[run]\nkey="next"'))
        with redirect_stdout(StringIO()) as out:
            self.assertEqual(main(["estimate", str(self.path), "--json"]), 0)
        report = json.loads(out.getvalue())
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
