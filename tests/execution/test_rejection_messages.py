"""Provider diagnostics must identify a sent control before they can inform another request."""

from contextlib import redirect_stdout
from datetime import datetime, timezone
from io import StringIO
import json
from types import SimpleNamespace
from unittest.mock import Mock

import grpc

from tests.support import StudyCase, forbid_provider_key_reads
from tests.support.campaigns import TestClock, records, silent
from tests.support.openrouter import ALTERNATE, ENABLED, MODEL, PREFERRED, endpoint
from tests.support.providers import KEYS, rpc_channel, xai_body
from tests.support.reasoning import study_text
from vectorprobe.cli import main
from vectorprobe.evidence.evidence import received_error
from vectorprobe.execution.adapter import TransportReceipt
from vectorprobe.execution.campaign import preview
from vectorprobe.execution.rejections import rejected_control, same_control
from vectorprobe.execution.runner import publish, resume
from vectorprobe.knowledge import ledger
from vectorprobe.knowledge.evidence import lookup, rebuild
from vectorprobe.knowledge.observations import received
from vectorprobe.planning.planner import compile_plan
from vectorprobe.providers.openrouter.catalog import sidecar
from vectorprobe.providers.sdk import collect


MESSAGE = ('"thinking.type.disabled" is not supported for this model. '
           'Use "thinking.type.adaptive" and "output_config.effort" to control thinking behavior.')
ERROR = {"type": "invalid_request_error", "message": MESSAGE}
STUDY = study_text("anthropic", "claude-opus-5-5", [False], "web_search=[false,true]\nrepetitions=2\n")
CORRECTION = ('To turn thinking off on this model, send "thinking": {"type": "between_tools"} '
              'instead of {"type": "disabled"}. The model does not think before responding. '
              'The short updates it writes between tool calls come back as thinking blocks.')
EFFORT = ("reasoning_effort='low' is not supported for this model. "
          "Must be one of (<ReasoningEffort.none: 'none'>, <ReasoningEffort.high: 'high'>)")
GRPC_MESSAGE = "This model does not support `reasoning_effort` value `none`."
MANDATORY = "Reasoning is mandatory for this endpoint and cannot be disabled."
OPENAI_VALUE = ("Unsupported value: 'none' is not supported with the 'gpt-6.2-sol' model. "
                "Supported values are: 'low', 'medium', 'high', 'xhigh', and 'max'.")


def observation(cell, index, body=None, status=400, grpc_status=None):
    provider = cell.request["provider"]
    if body is None:
        body = {"type": "error", "error": ERROR}
    attempt = dict(attempt_id=f"{index:064x}", observed_at=datetime(2026, 12, 16, tzinfo=timezone.utc).timestamp())
    receipt = dict(delivery="received", body=body, http_status=status, grpc_status=grpc_status,
                   sdk_receipt=dict(transport_mode="direct", adapter=f"{provider}-direct/1"))
    return received("pilot", SimpleNamespace(cell=cell), attempt, receipt,
                    received_error(provider, status, body, grpc_status=grpc_status), {}, None)


def answer(cell, index, body, output):
    provider = cell.request["provider"]
    attempt = dict(attempt_id=f"{index:064x}", observed_at=index)
    receipt = dict(delivery="received", body=body, sdk_receipt=dict(
        transport_mode="direct", adapter=f"{provider}-direct/1"))
    return received("pilot", SimpleNamespace(cell=cell), attempt, receipt, {"status": "answered"},
                    {"token_counts": {"output": output}}, None)


class RejectionMessageTests(StudyCase):
    def setUp(self):
        super().setUp()
        self.enterContext(forbid_provider_key_reads())
        self.pilot = compile_plan(self.study(STUDY))

    def test_verified_rejections_inform_each_search_setting_without_rewriting_receipts(self):
        rows = [observation(cell, i) for i, cell in enumerate(self.pilot.cells)]
        rows.append(rows[0] | dict(receipt="a" * 64, control=None, error=dict(code=None, type=None)))
        rows.append(rows[0] | dict(receipt="b" * 64, campaign="b" * 64, observed_at="2026-11-01T00:00:00Z"))
        ledger.append(rows)
        self.write(STUDY + 'key="next"\n')
        for verb in ("validate", "estimate"):
            with redirect_stdout(StringIO()) as out:
                self.assertEqual(main([verb, str(self.path)]), 0)
            text = out.getvalue()
            self.assertRegex(text, "✗ Unsupported +1 model +4 cells rejected before")
            self.assertEqual(text.count("reasoning off"), 1)
            self.assertNotIn("Warning", text)
            self.assertNotIn("Vectorprobe expects", text)
            self.assertNotIn("reasoning off may be rejected", text)
            self.assertNotIn("baseline rules", text)
        plan = compile_plan(self.study(STUDY + 'key="next"\n'))
        report = json.loads((plan.study.output / f"{plan.run_id[:16]}.validate.summary.json").read_bytes())
        self.assertEqual((report["eligible_calls"], report["unverified_calls"]), (4, 4))
        self.assertEqual({(p["condition"]["web_search"], p["source_kind"], p["evidence_count"])
                          for p in report["predictions"]}, {(False, "learned", 2), (True, "learned", 2)})
        for p in report["predictions"]:
            self.assertEqual((p["date"], p["study_id"], p["campaign"]), ("2026-12-16", "pilot", self.pilot.run_id))
            self.assertEqual((p["control"], p["diagnostic"]), ("thinking.type", "Provider rejected thinking.type=disabled"))
            self.assertNotIn("provider_message", p)
            self.assertIn(p["receipt"], {r["receipt"] for r in rows[:4]})
        self.assertNotIn("provider_message", plan.cells[0].request["capability_source"])
        self.assertEqual(sum(g["rejected"] for g in plan.history.values()), 5)
        with redirect_stdout(StringIO()) as out:
            self.assertEqual(main(["knowledge", "show", "--json"]), 0)
        groups = json.loads(out.getvalue())["capabilities"]
        self.assertEqual(sorted(g["rejected"] for g in groups), [2, 3])
        for group in groups:
            self.assertEqual(group["latest"]["control"], "thinking.type")
            self.assertEqual(group["latest"]["error"], dict(code=None, type=ERROR["type"]))
        self.assertEqual(ledger.read(), rows)

        send = Mock(return_value=TransportReceipt({"type": "error", "error": ERROR}, 400))
        expected = {"received_error": 2, "unsupported": 2}
        self.assertEqual(publish(plan, send, silent, clock=TestClock()), expected)
        directory = plan.study.output / plan.run_id
        self.assertEqual(resume(directory, send, silent, clock=TestClock())[1], expected)
        self.assertEqual(send.call_count, 2)
        for row in records(directory):
            field = "rejected_control" if row["attempt_count"] else "held_control"
            self.assertEqual(row[field], "thinking.type")

    def test_preview_groups_are_exhaustive_and_independent_of_terminal_limits(self):
        models = [f"example-{n}" for n in range(9)]
        study = study_text("mistral", models[0], [False, True], "web_search=[false,true]\nrepetitions=2\n")
        study = study.replace(json.dumps(models[:1]), json.dumps(models))
        pilot = compile_plan(self.study(study))
        rows = []
        for i, cell in enumerate(pilot.cells):
            model = cell.request["model"]
            if model in models[:6]:
                rows.append(observation(cell, i, {"message": "reasoning_effort is not supported."}))
            elif model == models[6]:
                rows.append(observation(cell, i, {"message": "Bad request."}))
            elif model == models[7]:
                rows.append(answer(cell, i, {}, 20))
        ledger.append(rows)
        self.write(study + 'key="new"\n')
        for verb in ("validate", "estimate"):
            with redirect_stdout(StringIO()) as out:
                self.assertEqual(main([verb, str(self.path), "--json"]), 0)
            report = json.loads(out.getvalue())
            groups = report["capability_groups"]
            self.assertEqual(report["eligible_calls"], 72)
            self.assertEqual({k: v["model_count"] for k, v in groups.items()},
                             dict(answered=1, unsupported=6, partly_tested=1, not_tested=1))
            self.assertEqual(groups["unsupported"]["rejected_cells"], 48)
            self.assertEqual([m["model"] for m in groups["unsupported"]["models"]], models[:6])
            for model in groups["unsupported"]["models"]:
                self.assertEqual([r["cells"] for r in model["rejections"]], [2, 2, 2, 2])
            self.assertEqual(groups["partly_tested"]["models"][0]["model"], models[6])
            self.assertEqual(groups["answered"]["models"][0]["model"], models[7])
            self.assertEqual(groups["not_tested"]["models"][0]["model"], models[8])

    def test_only_the_rejected_name_and_value_can_match(self):
        request = self.pilot.cells[0].request
        for message, expected in (
            (MESSAGE, "thinking.type"),
            ("'thinking.type' is not supported. Use the default.", "thinking.type"),
            ("thinking.type.disabled is unsupported!", "thinking.type"),
            ('"thinking.type.adaptive" is not supported for this model.', None),
            ('"thinking.type.disabled.extra" is not supported.', None),
            ('"thinking.budget_tokens" is not supported. Use "thinking.type.disabled".', None),
            ("Bad request. " + MESSAGE, None),
            ("I cannot respond to this request.", None),
        ):
            with self.subTest(message=message):
                body = {"error": ERROR | {"message": message}}
                self.assertEqual(rejected_control(request, received_error("anthropic", 400, body), body), expected)
        body = {"error": ERROR}
        outcome = received_error("anthropic", 400, body)
        for wire in ({}, {"thinking": {"type": "adaptive"}}, {"thinking": {"budget_tokens": 1}}):
            self.assertIsNone(rejected_control(request | {"wire": wire}, outcome, body))
        self.assertIsNone(rejected_control(request, outcome | {"status": "refused"}, body))

    def test_structured_field_must_agree_with_opening_diagnostic_before_holding_a_repeat(self):
        plan = compile_plan(self.study(study_text("anthropic", "claude-opus-5-5", [False], "repetitions=2\n")))
        cell = plan.cells[0]
        self.assertIn("max_tokens", cell.request["wire"])
        error = ERROR | {"param": "max_tokens"}
        send = Mock(return_value=TransportReceipt({"error": error}, 400))
        self.assertEqual(publish(plan, send, silent, clock=TestClock()), {"received_error": 2})
        self.assertEqual(send.call_count, 2)
        self.assertTrue(all(not row["held_control"] for row in records(plan.study.output / plan.run_id)))
        for code in ("unsupported_value", "unsupported_parameter", "unsupported_max_tokens"):
            self.assertIsNone(observation(cell, 1, {"error": error | {"code": code}})["control"])
        for param in ("thinking", "thinking.type"):
            self.assertEqual(observation(cell, 1, {"error": ERROR | {"param": param}})["control"], "thinking.type")
        aliased = dict(param="max_output_tokens", message="max_tokens is unsupported.")
        self.assertEqual(observation(cell, 1, {"error": aliased})["control"], "max_tokens")
        mismatch = ERROR | dict(param="thinking.type", code="unsupported_value",
                                message=MESSAGE.replace("disabled", "enabled"))
        self.assertIsNone(observation(cell, 1, {"error": mismatch})["control"])

    def test_unsent_coded_field_vetoes_a_matching_message_and_does_not_hold_a_repeat(self):
        for index, code in enumerate(("unsupported_thinking_budget", "thinking_budget_unsupported")):
            with self.subTest(code=code):
                study = study_text("anthropic", "claude-opus-5-5", [False], f'key="code-{index}"\nrepetitions=2\n')
                plan = compile_plan(self.study(study))
                cell = plan.cells[0]
                self.assertEqual(cell.request["wire"]["thinking"], {"type": "disabled"})
                body = {"error": ERROR | {"code": code}}
                send = Mock(return_value=TransportReceipt(body, 400))
                self.assertEqual(publish(plan, send, silent, clock=TestClock()), {"received_error": 2})
                self.assertEqual(send.call_count, 2)
                self.assertIsNone(observation(cell, 1, body)["control"])
                self.assertIsNone(observation(cell, 2, {"error": body["error"] | {"param": "thinking"}})["control"])
                saved = received_error("anthropic", 400, body) | {"error_code": "invalid_request_error"}
                self.assertIsNone(rejected_control(cell.request, saved, body))
                agrees = {"error": ERROR | {"code": code.replace("thinking_budget", "thinking")}}
                self.assertEqual(observation(cell, 3, agrees)["control"], "thinking.type")

    def test_alias_must_resolve_to_one_sent_field_in_both_directions(self):
        request = self.pilot.cells[0].request
        both = request | {"wire": {"thinking": {"type": "enabled", "budget_tokens": 1000}}}
        for left, right in (("thinking", "thinking.type"), ("thinking.type", "thinking")):
            self.assertTrue(same_control(request, left, right))
            self.assertFalse(same_control(both, left, right))
            self.assertFalse(same_control(request | {"wire": {}}, left, right))

    def test_openai_value_must_match_the_sent_effort_before_holding_a_repeat(self):
        study = study_text("openai", "gpt-6.2-sol", [False], "repetitions=2\n")
        plan = compile_plan(self.study(study))
        cell = plan.cells[0]
        self.assertEqual(cell.request["wire"]["reasoning"]["effort"], "none")
        error = dict(type="invalid_request_error", code="unsupported_value", param="reasoning.effort")
        mismatch = {"error": error | {"message": OPENAI_VALUE.replace("'none'", "'high'")}}
        send = Mock(return_value=TransportReceipt(mismatch, 400))
        self.assertEqual(publish(plan, send, silent, clock=TestClock()), {"received_error": 2})
        self.assertEqual(send.call_count, 2)
        for value, expected in (("none", "reasoning.effort"), ("high", None)):
            for quote in ("'", '"', ""):
                message = OPENAI_VALUE.replace("'none'", f"{quote}{value}{quote}")
                with self.subTest(message=message):
                    body = {"error": error | {"message": message}}
                    self.assertEqual(observation(cell, 1, body)["control"], expected)
        unnamed = {"error": {"code": "unsupported_value", "message": OPENAI_VALUE}}
        self.assertIsNone(observation(cell, 1, unnamed)["control"])

    def test_prior_error_excerpt_never_reaches_a_new_study_summary(self):
        marker = "parcel-703"
        cell = self.pilot.cells[0]
        prior = cell.request | {"prompt": "Look up the following shipment ID in the archive " + marker}
        row = observation(SimpleNamespace(request=prior, admission=cell.admission), 1,
                          {"error": ERROR | {"message": MESSAGE + " Reference " + marker}})
        self.assertNotIn(marker, json.dumps(row))
        ledger.append([row])
        self.write(STUDY + 'key="public"\n')
        for verb in ("validate", "estimate", "run"):
            with self.subTest(verb=verb), redirect_stdout(StringIO()) as out:
                self.assertEqual(main([verb, str(self.path), "--json"]), 0)
                self.assertNotIn(marker, out.getvalue())
                self.assertNotIn("provider_message", out.getvalue())
                rejected, = [p for p in json.loads(out.getvalue())["predictions"] if p.get("control")]
                self.assertEqual(rejected["diagnostic"], "Provider rejected thinking.type=disabled")

    def test_legacy_undecided_rows_cannot_distinguish_400_429_503_and_unsent_parameters(self):
        cell = self.pilot.cells[0]
        rows = [observation(cell, 1, {"error": error}, status) | dict(outcome="rejected", control=None)
                for status, error in ((400, ERROR), (429, ERROR), (503, ERROR), (400, ERROR | {"param": "unknown"}))]
        self.assertTrue(all(row == rows[0] for row in rows))
        ledger.append(rows)
        group, = rebuild(ledger.read()).values()
        self.assertEqual((group["count"], group["latest"], group["rejected"]), (1, None, 0))
        self.write(STUDY + 'key="new"\n')
        with redirect_stdout(StringIO()) as out:
            self.assertEqual(main(["validate", str(self.path), "--json"]), 0)
        report = json.loads(out.getvalue())
        self.assertEqual(report["eligible_calls"], 4)
        self.assertEqual(report["capability_groups"]["unsupported"]["rejected_cells"], 0)
        self.assertEqual(report["capability_groups"]["partly_tested"]["model_count"], 1)
        self.assertTrue(all(p["source_kind"] == "rules" for p in report["predictions"]))

    def test_vetoed_receipts_cannot_become_rejections_during_rebuild(self):
        cell = self.pilot.cells[0]
        for status, error in ((503, ERROR), (429, ERROR), (400, ERROR | {"param": "temperature"}),
                              (400, ERROR | {"code": "content_policy_violation"})):
            with self.subTest(status=status, error=error):
                row = observation(cell, 1, {"error": error}, status)
                self.assertIsNone(row["control"])
                group, = rebuild([row]).values()
                self.assertIsNone(group["latest"])
                self.assertEqual(group["rejected"], 0)
        old = observation(cell, 2) | dict(outcome="rejected", control=None)
        for controls in ({}, {"thinking.type": "adaptive"}, {"thinking.budget_tokens": 100}):
            group, = rebuild([old | {"condition": old["condition"] | {"reasoning_controls": controls}}]).values()
            self.assertIsNone(group["latest"])

    def test_sonnet_search_correction_leaves_the_disabled_rejection_in_history(self):
        study = study_text("anthropic", "claude-sonnet-5-5", [False], "web_search=[false,true]\n")
        pilot = study + '[providers.anthropic.model_settings."claude-sonnet-5-5".rules]\noff_search="disabled"'
        plain, old = compile_plan(self.study(pilot)).cells
        body = {"error": ERROR | {"message": CORRECTION}}
        rejected = observation(old, 1, body)
        self.assertEqual(rejected["control"], "thinking.type")
        self.assertEqual(rejected["condition"]["reasoning_controls"], {"thinking.type": "disabled"})
        rows = [rejected, answer(plain, 2, {}, 12)]
        ledger.append(rows)

        plan = compile_plan(self.study(study + 'key="next"\n'))
        plain, search = plan.cells
        self.assertEqual(search.request["wire"]["thinking"], {"type": "between_tools"})
        self.assertIsNone(observation(search, 3, body)["control"])
        self.assertIsNone(lookup(plan.history, search.request))
        self.assertEqual(lookup(plan.history, old.request)["latest"]["error"], dict(code=None, type=ERROR["type"]))
        self.assertEqual(lookup(plan.history, plain.request)["accepted"], 1)
        with redirect_stdout(StringIO()) as out:
            self.assertEqual(main(["validate", str(self.path), "--json"]), 0)
        report = json.loads(out.getvalue())
        groups = report["capability_groups"]
        self.assertEqual(groups["unsupported"]["rejected_cells"], 0)
        model, = groups["partly_tested"]["models"]
        self.assertEqual((model["answered_cells"], model["cells"]), (1, 2))
        prediction, = [p for p in report["predictions"] if p["condition"]["web_search"]]
        self.assertEqual((prediction["source_kind"], prediction["date"]), ("rules", "2026-12-16"))
        self.assertNotIn("outcome", prediction)
        self.assertEqual(ledger.read(), rows)
        ledger.append([answer(search, 4, {}, 25)])
        history = rebuild(ledger.read())
        self.assertEqual(lookup(history, search.request)["accepted"], 1)
        self.assertEqual(lookup(history, old.request)["rejected"], 1)

    def test_mistral_value_is_bound_to_completion_args_and_does_not_transfer_to_high(self):
        study = study_text("mistral", "mistral-small-2603", [True],
                           '[providers.mistral.model_settings."mistral-small-2603".reasoning_on]\n'
                           'reasoning_effort="low"\n')
        low, = compile_plan(self.study(study)).cells
        body = {"type": "invalid_request_error", "code": 3051, "message": EFFORT}
        row = observation(low, 1, body)
        self.assertEqual(row["control"], "reasoning_effort")
        ledger.append([row])
        self.assertEqual(compile_plan(self.study(study)).cells[0].request["capability_source"]["control"],
                         "reasoning_effort")
        high, = compile_plan(self.study(study.replace('"low"', '"high"'))).cells
        self.assertIsNone(observation(high, 2, body)["control"])
        self.assertNotEqual(high.request.get("capability_source", {}).get("source_kind"), "learned")

    def test_xai_grpc_status_without_http_status_retains_the_rejected_effort(self):
        class Failure(grpc.RpcError):
            def code(self): return grpc.StatusCode.INVALID_ARGUMENT
            def initial_metadata(self): return ()
            def trailing_metadata(self): return ()
            def details(self): return GRPC_MESSAGE

        plan = compile_plan(self.study(study_text("xai", "grok-4.7", [False], "repetitions=2\n")))
        cell = plan.cells[0]
        channel, rpc = rpc_channel(xai_body())
        rpc.with_call.side_effect = Failure()
        result = collect(cell.request, KEYS["xai"], 2, channel)
        rpc.with_call.assert_called_once()
        self.assertEqual((result["http_status"], result["grpc_status"]), (None, "INVALID_ARGUMENT"))
        body = result["raw_response"]
        self.assertEqual(body, {"code": 3, "message": GRPC_MESSAGE})
        row = observation(cell, 1, body, None, "INVALID_ARGUMENT")
        self.assertEqual(row["control"], "reasoning_effort")
        group, = rebuild([row]).values()
        self.assertEqual(group["latest"]["control"], "reasoning_effort")
        other = body | {"message": GRPC_MESSAGE.replace("none", "high")}
        self.assertIsNone(observation(cell, 2, other, None, "INVALID_ARGUMENT")["control"])
        send = Mock(return_value=TransportReceipt(body, None, grpc_status="INVALID_ARGUMENT"))
        self.assertEqual(publish(plan, send, silent, clock=TestClock()), {"received_error": 1, "unsupported": 1})
        send.assert_called_once()

    def test_endpoint_only_rejection_does_not_apply_to_a_gateway_pool_or_enabled_reasoning(self):
        for options, field in (({"reasoning": {}}, "reasoning.enabled"), ({}, "reasoning.effort")):
            with self.subTest(field=field):
                self.check_gateway(options, field)

    def test_pooled_openrouter_value_must_match_the_wire_before_holding_a_repeat(self):
        study = self.gateway_study()
        error = dict(code="unsupported_value", param="reasoning.effort")
        for index, (message, control) in enumerate((
            ("Unsupported value: 'high' is not supported. Try 'none'.", None),
            ("Unsupported value", None),
            ("Unsupported value: 'none' is not supported. Try 'high'.", "reasoning.effort"),
        )):
            with self.subTest(message=message):
                run = f'key="value-{index}"\nreasoning=[false]\nrepetitions=2'
                plan = compile_plan(self.study(study.replace("reasoning=[false,true]", run)))
                cell = plan.cells[0]
                wire = cell.request["wire"]
                self.assertEqual(wire["provider"]["only"], [PREFERRED, ALTERNATE])
                self.assertEqual(wire["reasoning"]["effort"], "none")
                body = {"error": error | {"message": message}}
                send = Mock(return_value=TransportReceipt(body, 400))
                counts = publish(plan, send, silent, clock=TestClock())
                self.assertEqual(send.call_count, 1 if control else 2)
                self.assertEqual(counts, {"received_error": 1, "unsupported": 1} if control else {"received_error": 2})
                first, second = records(plan.study.output / plan.run_id)
                self.assertEqual(first["rejected_control"], control)
                self.assertEqual(second["held_control"], control)
                self.assertEqual(observation(cell, 1, body)["control"], control)
                self.assertEqual(list(preview(plan).rejections.controls.values()), [control] if control else [])

    def test_unreadable_opening_value_cannot_fall_back_to_the_parameter(self):
        direct = compile_plan(self.study(study_text("openai", "gpt-6.2-sol", [False])))
        pooled = compile_plan(self.study(self.gateway_study()))
        for cell in (direct.cells[0], pooled.cells[0]):
            for message in ("Unsupported value", "Unsupported value:   ", "Unsupported value: 'none",
                            "Unsupported value: 'none'other", "Unsupported value: '' Try 'none'.",
                            "Unsupported value: 'reasoning.effort' does not support 'none'."):
                with self.subTest(provider=cell.request["provider"], message=message):
                    error = dict(code="unsupported_value", param="reasoning.effort", message=message)
                    self.assertIsNone(observation(cell, 1, {"error": error})["control"])

    def test_endpoint_diagnostic_without_upstream_identity_cannot_hold_a_pool(self):
        message = "reasoning.effort is not supported on this endpoint. Retry with the default."
        cfg = self.gateway_study().replace("reasoning=[false,true]", "reasoning=[false]\nrepetitions=2")
        plan = compile_plan(self.study(cfg))
        cell = plan.cells[0]
        self.assertEqual(cell.request["wire"]["provider"]["only"], [PREFERRED, ALTERNATE])
        body = {"error": {"code": 400, "message": message}}
        send = Mock(return_value=TransportReceipt(body, 400))
        self.assertEqual(publish(plan, send, silent, clock=TestClock()), {"received_error": 2})
        self.assertEqual(send.call_count, 2)
        other = {"error": dict(code="unsupported_parameter", param="reasoning_effort", message=message)}
        self.assertIsNone(observation(cell, 1, other)["control"])
        forwarded = {"error": dict(code="unsupported_parameter", param="reasoning_effort",
                                   metadata={"raw": message}, message="Unsupported input.")}
        self.assertIsNone(observation(cell, 1, forwarded)["control"])
        single = compile_plan(self.study(cfg.replace("allow_fallbacks=true", "allow_fallbacks=false")))
        self.assertEqual(observation(single.cells[0], 1, body)["control"], "reasoning.effort")

    def gateway_study(self, **options):
        listing = dict(input=["text"], output=["text"], source="https://example.org/endpoints",
                       endpoints=[endpoint(PREFERRED, "Vendor A", **options), endpoint(ALTERNATE, "Vendor B", **options)])
        data = dict(format=1, retrieved_at="2026-11-01T00:00:00Z", models={MODEL: listing})
        sidecar(self.path).write_text(json.dumps(data), encoding="utf-8")
        return ENABLED.replace('transport="direct"', "reasoning=[false,true]")

    def check_gateway(self, options, field):
        study = self.gateway_study(**options)
        body = {"error": {"code": 400, "message": MANDATORY}}
        for pooled in (True, False):
            config = study if pooled else study.replace("allow_fallbacks=true", "allow_fallbacks=false")
            for cell in compile_plan(self.study(config)).cells:
                disabled = cell.request["reasoning"]["requested"] == "off"
                expected = field if disabled and not pooled else None
                self.assertEqual(observation(cell, 1, body)["control"], expected)
                generic = {"error": {"code": 400, "message": "Model call failed: invalid request (400)"}}
                self.assertIsNone(observation(cell, 2, generic)["control"])
                limited = {"error": {"code": 429, "message": "Provider returned error"}}
                self.assertIsNone(observation(cell, 3, limited, 429)["control"])
                mismatch = {"error": body["error"] | {"metadata": {"endpoint_tag": ALTERNATE}}}
                self.assertIsNone(observation(cell, 4, mismatch)["control"])

    def test_pooled_estimate_counts_only_an_answer_with_a_matching_served_tag_and_settings(self):
        study = self.gateway_study()
        plan = compile_plan(self.study(study))
        off = next(c for c in plan.cells if c.request["reasoning"]["requested"] == "off")
        self.assertEqual(off.request["wire"]["provider"]["only"], [PREFERRED, ALTERNATE])
        for i, (body, tag) in enumerate((
            ({"provider": "Vendor A"}, None),
            ({"endpoint_tag": ALTERNATE}, ALTERNATE),
            ({"endpoint_tag": PREFERRED}, PREFERRED),
        )):
            row = answer(off, i, body, 20 + i)
            self.assertEqual(row["served_route"], tag)
            ledger.append([row])
            with redirect_stdout(StringIO()) as out:
                self.assertEqual(main(["estimate", str(self.path), "--json"]), 0)
            report = json.loads(out.getvalue())
            model, = report["capability_groups"]["partly_tested"]["models"]
            self.assertEqual(model["answered_cells"], int(tag == PREFERRED))
            prices = report["pricing"]["selected"]["groups"]
            for group in prices:
                if tag == PREFERRED and group["reasoning"] == "off":
                    tokens, = group["learned_tokens"]
                    self.assertEqual(tokens["output"], {"count": 1, "median": 22, "p90": 22})
                else:
                    self.assertFalse(group["learned_tokens"])

    def test_openai_structured_rejection_and_gemini_overload(self):
        cell, = compile_plan(self.study(study_text("openai", "gpt-6.2-sol", [False]))).cells
        error = dict(type="invalid_request_error", code="unsupported_value", param="reasoning.effort", message=OPENAI_VALUE)
        self.assertEqual(observation(cell, 1, {"error": error})["control"], "reasoning.effort")
        cell, = compile_plan(self.study(study_text("gemini", "gemini-4-hydrogen", [False]))).cells
        message = ("This model is currently experiencing high demand. Spikes in demand are usually temporary. "
                   "Please try again later.")
        error = dict(code=503, status="UNAVAILABLE", message=message)
        self.assertIsNone(observation(cell, 2, {"error": error}, 503)["control"])
