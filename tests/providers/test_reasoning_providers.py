import json
import subprocess
from unittest.mock import Mock, patch

import httpx
import httpx2

from vectorprobe.auth.schema import Credential
from vectorprobe.providers.openrouter.catalog import BUNDLED, read_snapshot, sidecar
from vectorprobe.planning.planner import compile_plan
from vectorprobe.providers.direct import dispatch_once
from vectorprobe.evidence.reasoning_evidence import reasoning_record
from vectorprobe.knowledge.evidence import prediction_source
from vectorprobe.providers.sdk import collect
from vectorprobe.evidence.search_evidence import search_evidence
from vectorprobe.model_metadata.reasoning_modes import gateway_modes, model_modes
from tests.support import StudyCase
from tests.support.openrouter import DEEPSEEK_PRO, deepseek_listing
from tests.support.providers import BODIES, rpc_channel
from tests.support.reasoning import TRACE, body_for, study_text


SECRET = "stored-fixture-key"


class ReasoningProviderTests(StudyCase):
    def test_scoped_effort_reaches_mistral_and_deepseek_sdk_and_receipts(self):
        deepseek_listing(self.path)
        for provider, model, path in (("mistral", "mistral-small-2603", "completion_args.reasoning_effort"),
                                      ("openrouter", DEEPSEEK_PRO, "reasoning.effort")):
            section = f'providers.{provider}.model_settings."{model}"'
            extra = 'web_search=[false,true]\n'
            if provider == "openrouter":
                extra += f'[{section}]\nroute="deepseek"\nallow_fallbacks=true\n'
            base = study_text(provider, model, [False, True], extra)
            old = {c.admission.coordinate: c for c in compile_plan(self.study(base)).cells}
            plan = compile_plan(self.study(base + f'[{section}.reasoning_on]\nreasoning_effort="high"'))
            for cell in plan.cells:
                coord, req = cell.admission.coordinate, cell.request
                with self.subTest(provider=provider, coordinate=coord):
                    on = coord.reasoning_requested
                    self.assertEqual(cell.admission.capability, "supported")
                    if on:
                        self.assertEqual(old[coord].admission.capability, "unverified")
                        if provider == "openrouter":
                            self.assertEqual(old[coord].request["wire"]["reasoning"], {"enabled": True})
                        else:
                            args = {"reasoning_effort": "high"}
                            if coord.search_requested:
                                args["tool_choice"] = "auto"
                            self.assertEqual(old[coord].request["wire"]["completion_args"], args)
                    else:
                        self.assertEqual(cell, old[coord])
                    if provider == "openrouter":
                        self.assertEqual(req["wire"]["provider"]["only"], ["deepseek"] if on else ["deepseek", "alternate"])
                    reason = self.exchange(req, body_for(provider, model))["reasoning"]
                    self.assertEqual(reason["requested"], "on" if on else "off")
                    self.assertEqual(reason["effective_enabled"], on)
                    self.assertEqual(reason["controls_sent"][path], "high" if on else "none")
                    self.assertEqual(reason["origins"][path], "explicit TOML" if on else "documented assignment")

    def test_scoped_gemini_budget_and_level_preserve_the_selected_arm(self):
        for model, control, field, expected in (("gemini-2.5-flash", "thinking_budget=2048", "thinkingBudget", 2048),
                                                ("gemini-4-argon", 'thinking_level="low"', "thinkingLevel", "LOW")):
            extra = f'[providers.gemini.model_settings."{model}".reasoning_on]\n{control}'
            req = self.wire("gemini", model, True, extra)
            self.assertEqual(req["wire"]["generationConfig"]["thinkingConfig"][field], expected)
            self.assertEqual(req["reasoning"]["origins"]["thinkingConfig." + field], "explicit TOML")

    def test_unconfirmed_reasoning_controls_reach_all_six_sdk_boundaries(self):
        deepseek_listing(self.path)
        cases = [
            ("openai", "reasoning", {"effort": "none"}, {"effort": "medium"}),
            ("xai", "reasoning_effort", "EFFORT_NONE", "EFFORT_MEDIUM"),
            ("mistral", "completion_args", {"reasoning_effort": "none"}, {"reasoning_effort": "high"}),
            ("gemini", "generationConfig", {"thinkingConfig": {"thinkingBudget": 0}},
             {"thinkingConfig": {"thinkingBudget": -1}}),
            ("anthropic", "thinking", {"type": "disabled"}, {"type": "adaptive"}),
            ("openrouter", "reasoning", {"effort": "none"}, {"enabled": True}),
        ]
        for provider, field, off, on in cases:
            model = DEEPSEEK_PRO if provider == "openrouter" else "future-model"
            extra = "[defaults.generation]\nmax_output_tokens=8192" if provider == "anthropic" else ""
            for enabled, expected in ((False, off), (True, on)):
                with self.subTest(provider=provider, enabled=enabled):
                    req = self.wire(provider, model, enabled, extra)
                    if provider != "openrouter" or enabled:
                        self.assertEqual(req["reasoning"]["eligibility"]["status"], "unverified")
                        self.assertIn("generic provider control", req["reasoning"]["origins"].values())
                    self.assertEqual(req["wire"][field], expected)
                    self.exchange(req, body_for(provider, model))

    def wire(self, provider, model, mode, extra=""):
        assignments = None if mode is None else [mode]
        return compile_plan(self.study(study_text(provider, model, assignments, extra))).cells[0].request

    def exchange(self, req, body):
        provider = req["provider"]
        if provider == "xai":
            channel, rpc = rpc_channel(body)
            report = collect(req, SECRET, req["request_timeout"]["seconds"], channel)
            rpc.with_call.assert_called_once()
            self.assertEqual(rpc.with_call.call_args.kwargs["timeout"], req["request_timeout"]["seconds"])
        else:
            lib = httpx if provider in ("mistral", "openrouter") else httpx2
            sent = Mock(return_value=lib.Response(200, json=body))
            report = collect(req, SECRET, req["request_timeout"]["seconds"], lib.MockTransport(sent))
            sent.assert_called_once()
            self.assertEqual(json.loads(sent.call_args.args[0].content), req["wire"])
        self.assertEqual(report["raw_request"], req["wire"])
        return report

    def test_capture_at_all_six_sdk_boundaries(self):
        cases = [("openai", "gpt-6-luna", "summary"),
                 ("anthropic", "claude-opus-4-7", "summary"),
                 ("gemini", "gemini-3.5-flash-lite", "summary"),
                 ("xai", "grok-4.7", "summary"), ("mistral", "mistral-large-4-0", "full"),
                 ("openrouter", "qwen/qwen3.8-27b", "full")]
        for provider, model, kind in cases:
            for mode in (None, True):
                with self.subTest(provider=provider, mode=mode):
                    extra = "[providers.anthropic.generation]\nmax_output_tokens=65536" if provider == "anthropic" else ""
                    req = self.wire(provider, model, mode, extra)
                    report = self.exchange(req, body_for(provider, model))
                    self.assertEqual((report["status"], report["answer"]), ("truncated", None))
                    reason = report["reasoning"]
                    self.assertEqual(reason["requested"], "provider_default" if mode is None else "on")
                    self.assertIn(kind, reason["kinds"])
                    self.assertEqual(reason["kind"], kind)
                    self.assertEqual(reason["observed"], "used")
                    self.assertIn(TRACE, reason["text"])
                    self.assertNotIn("opaque-signature", json.dumps(reason))
                    self.assertEqual(reason["reported_tokens"], None if provider == "mistral" else 7)
                    self.assertFalse(report["search"]["occurrences"])
                    if provider == "openai":
                        self.assertEqual(req["wire"]["reasoning"], {"summary": "auto"})
                        self.assertIn("reasoning.encrypted_content", req["wire"]["include"])
                    if provider == "anthropic":
                        self.assertEqual(req["wire"]["thinking"], {"type": "adaptive", "display": "summarized"})
                    if provider == "gemini":
                        self.assertEqual(req["wire"]["generationConfig"]["thinkingConfig"], {"includeThoughts": True})
                    if provider == "xai":
                        self.assertTrue(req["wire"]["use_encrypted_content"])
                        self.assertNotIn("reasoning_effort", req["wire"])

    def test_gateway_visibility_uses_the_upstream_model_and_returned_identity(self):
        catalog = read_snapshot(BUNDLED)
        model = "openai/gpt-6-luna"
        catalog["models"][model] = catalog["models"]["qwen/qwen3.8-27b"]
        sidecar(self.path).write_text(json.dumps(catalog), encoding="utf-8")
        for mode in (None, True):
            req = self.wire("openrouter", model, mode)
            self.assertEqual(req["wire"]["reasoning"], {"summary": "auto"})
            receipt = self.exchange(req, body_for("openrouter", model))
            self.assertEqual(receipt["reasoning"]["kind"], "summary")
        req = self.wire("openrouter", "qwen/qwen3.8-27b", True)
        for model, upstream in [("model/changed", None), (req["model"], "different-upstream")]:
            body = body_for("openrouter", model)
            body["output"][0]["summary"] = []
            result = reasoning_record(req, "received", body, upstream=upstream)
            self.assertIsNone(result["kind"])
            self.assertEqual(result["text"], TRACE)

    def test_direct_default_effort_and_search_reasoning_combinations(self):
        # Off is supported only for the listed search settings.
        both = (False, True)
        cases = [
            ("anthropic", "claude-haiku-5-5", "medium", both),
            ("anthropic", "claude-sonnet-5-5", "high", both),
            ("anthropic", "claude-opus-5-5", "medium", ()),
            ("openai", "gpt-6-luna", "medium", both),
            ("openai", "gpt-6.1-terra", "medium", both),
            ("openai", "gpt-6.2-sol", None, ()),
            ("gemini", "gemini-4-neon", "high", ()),
            ("gemini", "gemini-4-hydrogen", "high", ()),
            ("gemini", "gemini-4-argon", "medium", ()),
            ("mistral", "mistral-large-4", "high", ()),
            ("mistral", "mistral-medium-3-5", "none", both),
            ("mistral", "mistral-small-2603", "none", both),
            ("xai", "grok-4.7", "high", ()),
        ]
        for provider, model, default_effort, off_search in cases:
            plan = compile_plan(self.study(study_text(provider, model, [False, True], "web_search=[false,true]")))
            self.assertEqual(len(plan.cells), 4)
            for cell in plan.cells:
                requested = cell.admission.coordinate.reasoning_requested
                search = cell.request["web_search"]
                with self.subTest(model=model, requested=requested, search=search):
                    default = cell.request["reasoning"]["provider_default"]
                    self.assertEqual(default["effort"], default_effort)
                    self.assertEqual(default["enabled"], default_effort != "none")
                    eligible = default["enabled"] if requested else search in off_search
                    self.assertEqual(cell.admission.capability, "supported" if eligible else "unverified")
                    self.assertIsNotNone(cell.request["wire"])
                    if model == "claude-sonnet-5-5":
                        date = "2026-12-16" if search and not requested else "2026-12-15"
                        self.assertEqual(default["date"], "2026-12-15")
                        self.assertEqual(cell.request["reasoning"]["date"], date)
                        self.assertEqual(prediction_source(cell.request)["date"], date)
                    if requested and eligible:
                        effective = cell.request["generation_policy"]["effective"]
                        self.assertFalse({"reasoning_effort", "thinking_level", "thinking_budget"} & effective.keys())

    def test_messages_off_with_search_uses_the_model_control_at_the_sdk_boundary(self):
        for model, control, status in (("claude-sonnet-5-5", "between_tools", "supported"),
                                       ("claude-opus-5-5", "disabled", "unverified")):
            with self.subTest(model=model):
                study = study_text("anthropic", model, [False], "web_search=[true]")
                cell, = compile_plan(self.study(study)).cells
                self.assertTrue(cell.dispatchable)
                self.assertEqual(cell.admission.capability, status)
                req = cell.request
                self.assertEqual(req["wire"]["thinking"], {"type": control})
                self.assertEqual(req["wire"]["tools"][0]["name"], "web_search")
                result = self.exchange(req, body_for("anthropic", model))["reasoning"]
                self.assertEqual(result["controls_sent"], {"thinking.type": control})
                self.assertEqual(result["requested"], "off")
                self.assertFalse(result["effective_enabled"])
                self.assertEqual(result["kind"], "between_tools" if control == "between_tools" else "summary")

    def test_saved_between_tools_wire_distinguishes_updates_from_an_on_assignment(self):
        request = dict(provider="anthropic", model="example-model", wire={"thinking": {"type": "between_tools"}})
        record = reasoning_record(request, "received", body_for("anthropic", request["model"]))
        self.assertEqual(record["requested"], "provider_default")
        self.assertFalse(record["effective_enabled"])
        self.assertEqual(record["kind"], "between_tools")
        self.assertEqual(record["text"], TRACE)

    def test_disabled_messages_and_explicit_conversations_effort_reach_sdk(self):
        for model, control in (("claude-haiku-5-5", "disabled"), ("claude-sonnet-5-5", "between_tools")):
            with self.subTest(model=model):
                req = self.wire("anthropic", model, False)
                self.assertEqual(req["wire"]["thinking"], {"type": control})
                self.assertNotIn("output_config", req["wire"])
                self.assertNotIn("tools", req["wire"])
                self.exchange(req, body_for("anthropic", model))
        for model in ("mistral-medium-3-5", "mistral-small-2603"):
            with self.subTest(model=model):
                off = self.wire("mistral", model, False)
                self.assertEqual(off["wire"]["completion_args"], {"reasoning_effort": "none"})
                self.exchange(off, body_for("mistral", model))
                attempted = self.wire("mistral", model, True)
                self.assertEqual(attempted["reasoning"]["eligibility"]["status"], "unverified")
                self.assertEqual(attempted["wire"]["completion_args"], {"reasoning_effort": "high"})
                explicit = self.wire("mistral", model, None, '[providers.mistral.generation]\nreasoning_effort="high"')
                self.assertEqual(explicit["wire"]["completion_args"], {"reasoning_effort": "high"})
                self.exchange(explicit, body_for("mistral", model))
        self.assertEqual(model_modes("mistral", "mistral-medium-3.5").off, "unverified")

    def test_gateway_boolean_disable_is_independent_of_effort_selection(self):
        model = "qwen/qwen3.8-27b"
        catalog = read_snapshot(BUNDLED)
        listing = catalog["models"][model]
        endpoint = next(row for row in listing["endpoints"] if row["tag"] == "near-ai/fp8")
        listing["endpoints"] = [endpoint]
        endpoint["parameters"].remove("reasoning_effort")
        metadata = {"mandatory": False, "default_enabled": True, "supports_max_tokens": True}
        endpoint["reasoning"] = metadata
        sidecar(self.path).write_text(json.dumps(catalog), encoding="utf-8")
        for mode in (False, True):
            with self.subTest(mode=mode):
                req = self.wire("openrouter", model, mode)
                self.assertEqual(req["wire"].get("reasoning"), None if mode else {"enabled": False})
                self.assertEqual(req["wire"]["provider"]["only"], ["near-ai/fp8"])
                self.exchange(req, body_for("openrouter", model))
        cases = [
            (metadata | {"mandatory": True}, ["reasoning"], "unsupported"),
            (metadata | {"supported_efforts": None}, ["reasoning_effort"], "none"),
            (metadata, ["reasoning_effort"], "unverified"),
            ({"default_enabled": True}, ["reasoning"], "unverified"),
            (metadata, ["include_reasoning"], "unverified"),
        ]
        for facts, parameters, expected in cases:
            with self.subTest(facts=facts, parameters=parameters):
                self.assertEqual(gateway_modes({"reasoning": facts, "parameters": parameters}).off, expected)

    def test_paired_controls_required_maxima_and_capped_overrides(self):
        cases = [
            ("openai", "gpt-6-luna", "reasoning", {"effort": "none"}, {"summary": "auto"}),
            ("anthropic", "claude-haiku-4-5", "thinking", {"type": "disabled"},
             {"type": "enabled", "budget_tokens": 63999, "display": "summarized"}),
            ("anthropic", "claude-sonnet-4-6", "thinking", {"type": "disabled"}, {"type": "adaptive", "display": "summarized"}),
            ("gemini", "gemini-2.5-flash-lite", "generationConfig",
             {"thinkingConfig": {"thinkingBudget": 0}}, {"thinkingConfig": {"thinkingBudget": -1, "includeThoughts": True}}),
            ("xai", "grok-4.3", "reasoning_effort", "EFFORT_NONE", None),
            ("openrouter", "qwen/qwen3.8-27b", "reasoning", {"effort": "none"}, None),
            ("openrouter", "mistralai/mistral-small-2603", "reasoning", {"effort": "none"}, {"enabled": True}),
        ]
        for provider, model, field, off, on in cases:
            for mode, expected in ((False, off), (True, on)):
                with self.subTest(provider=provider, model=model, mode=mode):
                    req = self.wire(provider, model, mode)
                    self.assertEqual(req["wire"].get(field), expected)
                    self.exchange(req, body_for(provider, model))
                    if not mode:
                        self.assertEqual(req["reasoning"]["capture"], {})
                    if provider == "anthropic":
                        self.assertEqual(req["wire"]["max_tokens"], 64000 if "haiku" in model else 128000)
                        self.assertIn("model maximum", req["generation_policy"]["origins"]["max_output_tokens"])
        for provider, model in [("anthropic", "claude-haiku-4-5"), ("gemini", "gemini-2.5-flash-lite"),
                                ("openai", "gpt-4.1"), ("mistral", "mistral-small-2603")]:
            req = self.wire(provider, model, None)
            self.assertEqual((req["reasoning"]["controls"], req["reasoning"]["capture"]), ({}, {}))
        self.assertEqual(self.wire("mistral", "mistral-small-2603", False)["wire"]["completion_args"],
                         {"reasoning_effort": "none"})
        manual = self.wire("anthropic", "claude-haiku-4-5", True, "[defaults.generation]\nmax_output_tokens=1200")
        self.assertEqual(manual["wire"]["thinking"]["budget_tokens"], 1199)
        manual = self.wire("anthropic", "claude-haiku-4-5", True, "[defaults.generation]\nmax_output_tokens=1200\nthinking_budget=1024")
        self.assertEqual(manual["wire"]["thinking"]["budget_tokens"], 1024)
        self.assertEqual(manual["generation_policy"]["origins"]["thinking_budget"], "explicit TOML")

    def test_deadline_boundary_survives_long_generation_and_classifies_expiry(self):
        req = self.wire("anthropic", "claude-sonnet-4-6", True)
        policy = req["request_timeout"]
        self.assertEqual(policy["seconds"], 128300)
        def response(call):
            deadline = call.extensions["timeout"]["read"]
            if deadline < 121:
                raise httpx2.ReadTimeout("fixture read deadline", request=call)
            return httpx2.Response(200, json=BODIES["anthropic"])
        for seconds, status in [(policy["seconds"], "answered"), (120, "outcome_unknown")]:
            transport = Mock(side_effect=response)
            receipt = collect(req, SECRET, seconds, httpx2.MockTransport(transport))
            self.assertEqual(receipt["status"], status)
            transport.assert_called_once()
        with patch("vectorprobe.providers.direct.subprocess.run", side_effect=subprocess.TimeoutExpired("worker", 0)) as child:
            result = dispatch_once(req, Credential("store", SECRET))
        self.assertEqual(result["status"], "outcome_unknown")
        self.assertEqual(child.call_args.kwargs["timeout"], policy["worker_seconds"])
        self.assertEqual(json.loads(child.call_args.kwargs["input"])[2], policy["seconds"])

    def test_missing_zero_opaque_and_conflicting_evidence(self):
        req = self.wire("gemini", "gemini-3.5-flash-lite", None)
        body = {"candidates": [{"content": {"parts": [{"thoughtSignature": "opaque"}]}}]}
        r = reasoning_record(req, "received", body)
        self.assertEqual((r["kind"], r["observed"], r["reported_tokens"]), ("encrypted-redacted", "unknown", None))
        self.assertIsNone(r["blocks"][0]["text"])
        for value, observation in [(0, "not_used"), (2, "used"), (False, "unknown")]:
            r = reasoning_record(req, "received", body | {"usageMetadata": {"thoughtsTokenCount": value}})
            self.assertEqual(r["observed"], observation)
        raw = body_for("gemini", req["model"]) | {"usageMetadata": {"thoughtsTokenCount": 0}}
        self.assertTrue(reasoning_record(req, "received", raw)["conflicting_evidence"])
        self.assertEqual(reasoning_record(req, "received", {"candidates": []})["kind"], "none")
        for delivery, observed in [("missing", "unknown"), (None, "not_applicable"), ("unsent", "not_applicable")]:
            r = reasoning_record(req, delivery)
            self.assertEqual((r["observed"], r["kind"]), (observed, None))
