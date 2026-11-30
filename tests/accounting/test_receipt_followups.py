from contextlib import redirect_stdout
from dataclasses import replace
from decimal import Decimal
import io
from unittest.mock import Mock, patch

from vectorprobe.auth.store import CredentialStore
from vectorprobe.cli import main
from vectorprobe.execution.journal import connect
from vectorprobe.planning.planner import compile_plan
from vectorprobe.accounting.pricing import BUILTIN, load_catalog, quote, snapshot
from vectorprobe.providers.evidence import successful
from vectorprobe.providers.route_evidence import gateway_route, reported_charge
from vectorprobe.accounting.reconcile import reconcile
from vectorprobe.execution.runner import publish
from vectorprobe.configuration.schema import StudyError
from vectorprobe.accounting.usage import account
from tests.support import StudyCase
from tests.support.campaigns import original_records, records, silent
from tests.support.openrouter import BEAM, NEBIUS, SKY
from tests.support.providers import KEYS, MODELS, http_body, target
from tests.support.studies import MATRIX


BEAM_MATRIX = MATRIX.replace(MODELS["openrouter"], BEAM).replace("mistral/zdr", NEBIUS).replace(
    "[providers.openrouter]", "[providers.openrouter]\nzdr=true")
ALIAS = BEAM + "-20261016"


class ReceiptTests(StudyCase):
    def test_both_allowances_follow_the_model_and_route_and_leave_bounds_alone(self):
        catalog = load_catalog(BUILTIN.with_name("prices-2026-11-27.2.json"))
        for cell in compile_plan(self.study(BEAM_MATRIX)).cells:
            req = cell.request | {"prompt": SKY, "system_prompt": None}
            prices = snapshot(catalog, req)
            old = {k: v for k, v in prices.items() if k != "input_allowance"}
            expected = {"xai": (197, 1043), "mistral": (28, 786), "openrouter": (59, 436)}
            self.assertEqual(quote(req, prices).expected_input, expected[req["provider"]][req["web_search"]])
            self.assertEqual(quote(req, old).expected_input, 30)
            self.assertEqual(quote(req, old).bound, quote(req, prices).bound)
            self.assertEqual(quote(req | {"prompt": SKY + "more"}, prices).expected_input,
                             quote(req, prices).expected_input + 1)

    def test_existing_exact_model_generation_controls_reach_only_beam(self):
        default = compile_plan(self.study(BEAM_MATRIX))
        override = BEAM_MATRIX + f'\n[providers.openrouter.model_settings."{BEAM}".generation]\n'
        tuned = compile_plan(self.study(override + 'reasoning_effort="low"\nmax_output_tokens=256\n'))
        for old, new in zip(default.cells, tuned.cells, strict=True):
            if old.request["model"] == BEAM:
                self.assertNotIn("reasoning", old.request["wire"])
                self.assertEqual(old.request["wire"]["max_output_tokens"], 48)
                self.assertEqual(new.request["wire"]["reasoning"], {"effort": "low"})
                self.assertEqual(new.request["wire"]["max_output_tokens"], 256)
            else:
                self.assertEqual(old, new)

    def test_only_the_listed_alias_matches_and_pipeline_invocation_has_no_billing_units(self):
        req = next(c.request for c in compile_plan(self.study(BEAM_MATRIX)).cells
                   if c.request["model"] == BEAM and c.request["web_search"])
        selected = {"model": ALIAS, "provider": "Nebius", "selected": True}
        metadata = {"endpoints": {"available": [selected]}, "attempt": 1, "is_byok": False,
                    "pipeline": [{"type": "server_tools", "data": {"tools": ["openrouter:web_search"]}}]}
        body = {"status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"},
                "model": BEAM, "output": [{"type": "reasoning"}], "openrouter_metadata": metadata,
                "usage": {"input_tokens": 436, "output_tokens": 48, "total_tokens": 484, "cost": "0.000157",
                          "input_tokens_details": {"cached_tokens": 0}, "output_tokens_details": {"reasoning_tokens": 48}}}
        prices = snapshot(load_catalog(), req)
        observed = {"body": body, "reported_charge": reported_charge("openrouter", body)}
        original = req["gateway_endpoint"]
        old = {k: v for k, v in original.items() if k != "model_alias"}
        for facts, expected in ((original, "truncated"), (old, "truncated"),
                                (old | {"retrieved_at": "2026-10-01T00:00:00Z"}, "route_mismatch"),
                                (original | {"model": "another/model"}, "route_mismatch"),
                                (original | {"model_alias": None}, "route_mismatch")):
            request = req | {"gateway_endpoint": facts}
            outcome = successful("openrouter", body, True, request=request)
            self.assertEqual(outcome["status"], expected)
            self.assertEqual(outcome["search_evidence"]["signals"], [{
                "path": "$.openrouter_metadata.pipeline[0].data.tools[0]", "type": "gateway_server_tool_invocation",
                "raw": "openrouter:web_search", "state": "attempted"}])
            self.assertEqual(outcome["search_evidence"]["occurrences"], [])
            state, cost, details = account(request, prices, observed, outcome)
            self.assertEqual((state, cost, details["known_subtotal_usd"], details["unbounded_exposure"]),
                             ("settled", "0.000157", "0.000157", False))
            self.assertIsNone(details["counts"]["search"])
        self.assertEqual(gateway_route(req, body), {"requested_endpoint": NEBIUS, "reported_provider": "Nebius",
                         "reported_endpoint": None, "endpoint_model": ALIAS, "allow_fallbacks": False,
                         "zdr_required": True, "zdr_reported": None})
        answered = http_body("openrouter", False, model=BEAM) | {"openrouter_metadata": metadata}
        self.assertEqual(successful("openrouter", answered, False, request=req)["status"], "answered")
        for conflict in ({"model": BEAM + "-20261017"}, {"provider": "CoreWeave"}, {"tag": "nebius/bf16"}, {"zdr": False}):
            with patch.dict(selected, conflict):
                self.assertEqual(successful("openrouter", body, True, request=req)["status"], "route_mismatch")
        with patch.dict(metadata, {"attempt": 2}):
            self.assertEqual(successful("openrouter", body, True, request=req)["status"], "route_mismatch")

    def test_xai_missing_counter_uses_the_sent_tool(self):
        req = target("xai", True)
        prices = snapshot(load_catalog(), req)
        for wire, delivery, diagnosed in ((req["wire"], "received", True), (target("xai")["wire"], "received", False),
                                          (None, "received", False), (req["wire"], "unsent", False)):
            observation = {"body": {"usage": {}}, "sdk_receipt": {"raw_request": wire}, "delivery": delivery}
            _, _, details = account(req, prices, observation, {"status": "received_error"})
            self.assertIsNone(details["counts"]["search"])
            self.assertEqual("missing billed search counter" in details["missing"], diagnosed)
        observation = {"body": {"usage": {"prompt_tokens": 1043, "cached_prompt_text_tokens": 1024,
                                          "completion_tokens": 1, "total_tokens": 1044}},
                       "reported_charge": {"amount": "0.0002310500", "currency": "USD", "source": "usage ticks"}}
        _, settled, details = account(req, prices, observation, {"status": "answered"})
        self.assertEqual((settled, details["known_subtotal_usd"]), ("0.0002310500", "0.00023105"))


class MistralBillingTests(StudyCase):
    def setUp(self):
        super().setUp()
        study = self.study(MATRIX)
        plan = compile_plan(replace(study, targets=tuple(t for t in study.targets if t.provider == "mistral")))
        self.directory = study.output / plan.run_id
        self.evidence = self.root / "billing.toml"
        self.never = Mock(side_effect=AssertionError("unexpected dispatch"))

        def dispatch(req, credential, *, timeout):
            body = http_body("mistral", False)
            body["usage"].pop("connectors")
            return {"receipt": "received", "http_status": 200, "raw_response": body,
                    "raw_request": req["wire"], "transport_mode": "direct"}

        with patch.object(CredentialStore, "read", return_value=KEYS):
            publish(plan, self.never, silent, dispatch=dispatch)
        self.off, self.on = records(self.directory)
        self.enterContext(patch.object(CredentialStore, "read", side_effect=AssertionError("unexpected credential read")))

    def entry(self, attempt, fields):
        return f'[[attempts]]\nattempt_id="{attempt}"\nsource="Statement line 7"\ndate=2026-11-26\n{fields}\n'

    def test_partial_evidence_settles_only_known_components_and_survives_plain_replay(self):
        with connect(self.directory, readonly=True) as db:
            originals = original_records(db)
        self.assertEqual(Decimal(self.on["accounting"]["known_subtotal_usd"]), Decimal("0.00000210"))
        self.evidence.write_text(self.entry(self.off["attempt_id"], "cached_input_tokens=5")
                                 + self.entry(self.on["attempt_id"], 'connector_charge_usd="0.0007"'), "utf-8")
        with redirect_stdout(io.StringIO()):
            self.assertEqual(main(["reconcile", str(self.directory), "--billing-evidence", str(self.evidence)],
                                  dispatch=self.never), 0)
        off, partial = records(self.directory)
        self.assertEqual(Decimal(off["cost_usd"]), Decimal("0.000004125"))
        self.assertIsNone(partial["cost_usd"])
        self.assertEqual(Decimal(partial["accounting"]["known_subtotal_usd"]), Decimal("0.00070210"))
        self.assertIsNone(partial["accounting"]["counts"]["search"])
        self.assertEqual(reconcile(self.directory, billing_evidence=self.evidence)[1], 0)
        self.evidence.write_text(self.entry(self.on["attempt_id"], "cached_input_tokens=0"), "utf-8")
        self.assertEqual(reconcile(self.directory, billing_evidence=self.evidence)[1], 1)
        on = records(self.directory)[1]
        self.assertEqual(Decimal(on["cost_usd"]), Decimal("0.0007048"))
        self.assertEqual(len(on["accounting"]["reconciliation_history"]), 2)
        self.assertEqual(on["accounting"]["mistral_billing_evidence"]["connector_charge_usd"],
                         {"value": "0.0007", "date": "2026-11-26", "source": "Statement line 7"})
        self.assertEqual(reconcile(self.directory)[1], 0)
        self.assertEqual(records(self.directory)[1], on)
        with connect(self.directory, readonly=True) as db:
            self.assertEqual(original_records(db), originals)
        self.never.assert_not_called()

    def test_invalid_batch_rolls_back_and_an_explicit_zero_can_settle(self):
        first = self.entry(self.off["attempt_id"], "cached_input_tokens=2")
        for bad in (self.entry("unknown", "cached_input_tokens=0"),
                    self.entry(self.on["attempt_id"], "cached_input_tokens=21"),
                    self.entry(self.on["attempt_id"], "connector_charge_usd=-1"), first):
            self.evidence.write_text(first + bad, "utf-8")
            with self.assertRaises(StudyError):
                reconcile(self.directory, billing_evidence=self.evidence)
            self.assertEqual(reconcile(self.directory)[1], 0)
            self.assertEqual(records(self.directory), [self.off, self.on])
        self.evidence.write_text(self.entry(self.on["attempt_id"], "cached_input_tokens=20\nconnector_charge_usd=0"), "utf-8")
        self.assertEqual(reconcile(self.directory, billing_evidence=self.evidence)[1], 1)
        on = records(self.directory)[1]
        self.assertEqual(Decimal(on["cost_usd"]), Decimal("0.00000210"))
        self.assertIsNone(on["accounting"]["counts"]["search"])
        self.evidence.write_text(self.entry(self.on["attempt_id"], 'connector_charge_usd="1.00"'), "utf-8")
        with self.assertRaisesRegex(StudyError, "conflicts"):
            reconcile(self.directory, billing_evidence=self.evidence)
        self.assertEqual(records(self.directory)[1], on)
