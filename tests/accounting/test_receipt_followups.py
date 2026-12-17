from contextlib import redirect_stdout
from dataclasses import replace
from decimal import Decimal
import io
from types import SimpleNamespace
from unittest.mock import Mock, patch

from vectorprobe.auth.store import CredentialStore
from vectorprobe.cli import main
from vectorprobe.execution.journal import connect
from vectorprobe.knowledge import ledger
from vectorprobe.knowledge.observations import attempt_observation, canonical
from vectorprobe.planning.planner import compile_plan
from vectorprobe.accounting.pricing import BUILTIN, load_catalog, quote, snapshot
from vectorprobe.evidence.evidence import successful
from vectorprobe.evidence.route_evidence import gateway_route, reported_charge
from vectorprobe.accounting.reconcile import reconcile
from vectorprobe.execution.runner import publish
from vectorprobe.configuration.schema import StudyError
from vectorprobe.accounting.usage import account
from tests.support import StudyCase
from tests.support.blueprint_models import MODELS as SAMPLE_MODELS
from tests.support.campaigns import original_records, records, silent
from tests.support.openrouter import BEAM, NEBIUS, SKY, endpoint
from tests.support.providers import BODIES, KEYS, MODELS, PROMPT, SYSTEM, http_body, request, target
from tests.support.studies import MATRIX


BEAM_MATRIX = MATRIX.replace(MODELS["openrouter"], BEAM).replace("mistral/zdr", NEBIUS).replace(
    "[providers.openrouter]", "[providers.openrouter]\nzdr=true")
ALIAS = BEAM + "-20261016"


class AttemptMeasurementTests(StudyCase):
    def project(self, provider, body, *, req=None, **overrides):
        if req is None:
            if provider in ("xai", "mistral"):
                req = target(provider, True, model=SAMPLE_MODELS[provider], route=None)
            else:
                req = request(provider, web_search=True, wire={})
        admission = SimpleNamespace(run_id="a" * 64, language="es",
                                    coordinate=SimpleNamespace(query_id="private-id", repetition_index=1))
        job = SimpleNamespace(cell=SimpleNamespace(request=req, admission=admission))
        marker = dict(attempt_id="b" * 64, job_id="c" * 64, adapter=provider + "-direct/1", ordinal=1,
                      reason="initial", resend_of_attempt_id=None, active_revision=2, state="finished",
                      dispatched_at=100, transport_started_at=101, observed_at=101.125, latency_seconds=0.125,
                      wait_seconds=0.125)
        observed = dict(delivery="received", sdk_receipt={"transport_mode": "direct", "raw_request": req["wire"]},
                        body=body, reported_charge=reported_charge(provider, body))
        result = successful(provider, body, True, request=req)
        state, cost, accounting = account(req, {}, observed, result, **overrides)
        row = attempt_observation("sample", job, marker, observed, result, accounting, cost,
                                  mode="direct", exposure=state, pricing_revision=3)
        ledger._validate(row)
        for private in (PROMPT.strip(), SYSTEM.strip(), "private-id", "hidden-query", "onetwo", "raw_request"):
            self.assertNotIn(private, canonical(row))
        item = row["attempt"]
        self.assertEqual((item["prompt_bytes"], item["system_bytes"]), (len(PROMPT.encode()), len(SYSTEM.encode())))
        self.assertEqual((item["active_revision"], item["pricing_revision"], item["latency_seconds"]), (2, 3, 0.125))
        return row

    def test_attempt_observation_preserves_missingness_and_units(self):
        usage = dict(input_tokens=9, output_tokens=12, cache_creation_input_tokens=10,
                     cache_creation={"ephemeral_5m_input_tokens": 7, "ephemeral_1h_input_tokens": 3},
                     cache_read_input_tokens=11, output_tokens_details={"thinking_tokens": 4})
        body = BODIES["anthropic"] | {"usage": usage}
        item = self.project("anthropic", body)["attempt"]
        tokens = item["tokens"]
        self.assertEqual([tokens[k] for k in ("input", "billable_input", "cached_input", "write_short", "write_long")],
                         [30, 9, 11, 7, 3])
        self.assertEqual((tokens["output"], tokens["reasoning"], tokens["non_reasoning_output"]), (12, 4, 8))
        self.assertEqual((item["search"]["basis"], item["search"]["count"]), ("non_use", 0))
        body["stop_reason"] = "max_tokens"
        search = self.project("anthropic", body)["attempt"]["search"]
        self.assertEqual((search["basis"], search["count"]), ("unknown", None))
        usage["server_tool_use"] = {"web_search_requests": 0}
        search = self.project("anthropic", body)["attempt"]["search"]
        self.assertEqual((search["basis"], search["count"]), ("reported", 0))
        self.assertEqual(search["paths"], ["$.usage.server_tool_use.web_search_requests"])
        body["content"] = [{"type": "server_tool_use", "name": "web_search", "input": {"query": "hidden-query"}}]
        search = self.project("anthropic", body)["attempt"]["search"]
        self.assertEqual((search["basis"], search["reported_count"], search["count"]), ("conflict", 0, None))
        body["content"].append({"type": "web_search_tool_result",
                                "content": {"type": "web_search_tool_result_error"}})
        search = self.project("anthropic", body)["attempt"]["search"]
        self.assertEqual((search["observed"], search["basis"], search["count"]), ("failed", "reported", 0))

    def test_completed_search_actions_and_partial_evidence(self):
        def action(key, kind, status="completed"):
            return dict(type="web_search_call", id=key, status=status, action={"type": kind, "query": "hidden-query"})
        actions = [action("s", "search"), action("s", "search"), action("p", "open_page"), action("f", "find_in_page")]
        body = BODIES["openai"] | {"output": actions}
        item = self.project("openai", body)["attempt"]
        self.assertEqual(item["served_model"], "returned-alias")
        self.assertEqual((item["search"]["basis"], item["search"]["count"]), ("actions", 1))
        actions.append(action("x", "search", "in_progress"))
        partial = self.project("openai", body)["attempt"]["search"]
        self.assertEqual((partial["basis"], partial["count"], partial["partial_count"]), ("partial", None, 1))
        cite = {"type": "message", "content": [{"type": "output_text", "text": "answer",
                                               "annotations": [{"type": "url_citation", "url": "https://example.org"}]}]}
        for output in ([cite], actions[2:4], actions[-1:], [action(None, "search")]):
            with self.subTest(output=output):
                search = self.project("openai", body | {"output": output})["attempt"]["search"]
                self.assertIsNone(search["count"])

    def test_cache_defaults_are_not_reported_counters(self):
        body = BODIES["openai"]
        tokens = self.project("openai", body)["attempt"]["tokens"]
        self.assertIsNone(tokens["cached_input"])
        self.assertIsNone(tokens["cache_write"])
        split = dict(cached_tokens=0, cache_write_tokens=6,
                     cache_write_tokens_details=dict(ttl_30m_tokens=2, ttl_12h_tokens=4))
        usage = body["usage"] | {"input_tokens_details": split}
        tokens = self.project("openai", body | {"usage": usage})["attempt"]["tokens"]
        self.assertEqual([tokens[k] for k in ("input", "billable_input", "cached_input", "cache_write",
                                              "write_short", "write_long")], [10, 4, 0, 6, 2, 4])

    def test_grounding_proxy_excludes_images_and_preserves_token_parts(self):
        usage = dict(promptTokenCount=12, toolUsePromptTokenCount=4, candidatesTokenCount=6,
                     thoughtsTokenCount=8, totalTokenCount=30)
        meta = {"webSearchQueries": ["one", "one", "hidden-query", " "], "imageSearchQueries": ["two"]}
        body = BODIES["gemini"] | {"usageMetadata": usage, "candidates": [{"groundingMetadata": meta}]}
        item = self.project("gemini", body)["attempt"]
        self.assertEqual(item["served_version"], "returned-revision")
        self.assertEqual([item["tokens"][k] for k in ("input", "prompt", "tool_prompt", "candidates", "thoughts",
                                                     "output", "reasoning", "non_reasoning_output")],
                         [16, 12, 4, 6, 8, 14, 8, 6])
        search = item["search"]
        self.assertEqual((search["basis"], search["proxy_count"], search["count"]), ("proxy", 2, None))
        self.assertEqual(search["paths"][0], "$.candidates[0].groundingMetadata.webSearchQueries[0]")
        del meta["webSearchQueries"]
        self.assertIsNone(self.project("gemini", body)["attempt"]["search"]["proxy_count"])

    def test_web_tool_category_is_separate_from_completion_and_reported_charge(self):
        tool = "SERVER_SIDE_TOOL_WEB_SEARCH"
        usage = dict(prompt_tokens=10, completion_tokens=5, reasoning_tokens=3, cost_in_usd_ticks="1234567",
                     server_side_tools_used=[tool, "SERVER_SIDE_TOOL_X_SEARCH", tool])
        for total, expected in ((18, (8, 3, 5)), (15, (5, 3, 2)), (14, (None, None, None)), (None, (None, None, None))):
            with self.subTest(total=total):
                item = self.project("xai", {"usage": usage | {"total_tokens": total}})["attempt"]
                tokens, search = item["tokens"], item["search"]
                self.assertEqual((tokens["output"], tokens["reasoning"], tokens["non_reasoning_output"]), expected)
                self.assertEqual((search["unit"], search["count"]), (tool, 2))
                self.assertEqual((item["charge_kind"], item["settled_usd"]), ("provider_reported", "0.0001234567"))
        del usage["server_side_tools_used"]
        self.assertIsNone(self.project("xai", {"usage": usage})["attempt"]["search"]["count"])
        for tools, expected in (([], 0), ([None], None)):
            usage["server_side_tools_used"] = tools
            self.assertEqual(self.project("xai", {"usage": usage})["attempt"]["search"]["count"], expected)

    def test_mistral_cache_and_connector_are_independently_nullable(self):
        body = http_body("mistral")
        body["outputs"][-1]["model"] = SAMPLE_MODELS["mistral"]
        item = self.project("mistral", body)["attempt"]
        self.assertEqual((item["tokens"]["input"], item["tokens"]["cached_input"]), (20, None))
        self.assertEqual((item["search"]["count"], item["search"]["tool_charge_usd"]), (1, None))
        self.assertEqual((item["charge_kind"], item["settled_usd"]), ("unpriced", None))
        self.assertIsNotNone(item["known_subtotal_usd"])
        del body["usage"]["connectors"]
        evidence = {"connector_charge_usd": {"value": "0.0010"}, "cached_input_tokens": {"value": 0}}
        item = self.project("mistral", body, mistral_billing=evidence)["attempt"]
        self.assertEqual((item["tokens"]["cached_input"], item["tokens"]["billable_input"]), (0, 20))
        self.assertEqual((item["search"]["count"], item["search"]["tool_charge_usd"]), (None, "0.0010"))

    def test_gateway_counter_engine_and_tool_charge_need_separate_evidence(self):
        facts = endpoint("willow/primary", "Willow", model=SAMPLE_MODELS["openrouter"])
        req = target("openrouter", True, model=facts["model"], route=facts["tag"],
                     gateway_endpoint=facts, search_options={"max_results": 20})
        body = http_body("openrouter", model=req["model"], upstream="Willow")
        body["openrouter_metadata"]["endpoints"]["available"][0]["tag"] = req["route"]
        for engine in ("exa", "native", None):
            with self.subTest(engine=engine):
                data = {"executed_engines": {"openrouter:web_search": [engine]}}
                body["openrouter_metadata"]["pipeline"] = [{"data": data}]
                row = self.project("openrouter", body, req=req)
                self.assertEqual(row["served_route"], req["route"])
                search = row["attempt"]["search"]
                self.assertEqual((search["count"], search["engine"]), (1, engine))
                self.assertEqual(search["exa_invocations"], 1 if engine == "exa" else None)
                self.assertEqual(search["native_units"], 1 if engine == "native" else None)
                self.assertIsNone(search["billed_extra_results"])
        del body["usage"]["server_tool_use_details"]
        item = self.project("openrouter", body, req=req)["attempt"]
        self.assertEqual((item["charge_kind"], item["settled_usd"]), ("provider_reported", "0.007005"))
        self.assertEqual((item["search"]["count"], item["search"]["tool_charge_usd"]), (None, None))
        body["usage"]["server_tool_use_details"] = {"web_search_requests": 0}
        search = self.project("openrouter", body, req=req)["attempt"]["search"]
        self.assertEqual((search["basis"], search["count"]), ("conflict", None))
        body["usage"]["server_tool_use_details"]["web_search_requests"] = 1
        body["usage"]["cost_details"] = {"server_tool_cost": "0.0070"}
        body["openrouter_metadata"]["pipeline"][0]["data"]["executed_engines"]["openrouter:web_search"] = ["exa", "native"]
        search = self.project("openrouter", body, req=req)["attempt"]["search"]
        self.assertEqual((search["basis"], search["engine"], search["count"]), ("conflict", None, None))
        self.assertEqual((search["reported_count"], search["tool_charge_usd"]), (1, "0.0070"))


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
