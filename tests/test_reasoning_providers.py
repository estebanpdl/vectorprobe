import json
import subprocess
from unittest.mock import Mock, patch

import httpx
import httpx2
from xai_sdk.proto import chat_pb2

from vectorprobe.auth.schema import Credential
from vectorprobe.gateway_catalog import BUNDLED, read_snapshot, sidecar
from vectorprobe.planner import compile_plan
from vectorprobe.providers.direct import dispatch_once
from vectorprobe.providers.reasoning_evidence import reasoning_record
from vectorprobe.providers.sdk import collect
from vectorprobe.providers.search_evidence import search_evidence
from .support import BASE, ROW, StudyCase
from .test_extended_providers import rpc_channel
from .test_providers import BODIES


def study_text(provider, model, reasoning=None, extra=""):
    base = BASE.replace("providers.openai", "providers." + provider).replace("gpt-6-luna", model)
    assignment = "" if reasoning is None else "reasoning=" + json.dumps(reasoning) + "\n"
    return base + ROW + "\n[run]\n" + assignment + extra


TRACE = "fixture notes at https://trace.example/only"
SECRET = "stored-fixture-key"


def body_for(provider, model):
    if provider in ("openai", "openrouter"):
        part = {"type": "reasoning_text", "text": TRACE}
        return {"status": "incomplete", "model": model, "incomplete_details": {"reason": "max_output_tokens"},
                "output": [{"type": "reasoning", "summary": [{"type": "summary_text", "text": TRACE}],
                            "content": [part] if provider == "openrouter" else [], "encrypted_content": "opaque"}],
                "usage": {"input_tokens": 10, "output_tokens": 7, "output_tokens_details": {"reasoning_tokens": 7}}}
    if provider == "gemini":
        return {"candidates": [{"finishReason": "MAX_TOKENS", "content": {"parts": [
            {"text": TRACE, "thought": True, "thoughtSignature": "b3BhcXVl"}]}}],
                "usageMetadata": {"thoughtsTokenCount": 7}}
    if provider == "anthropic":
        return {"type": "message", "model": model, "stop_reason": "max_tokens",
                "content": [{"type": "thinking", "thinking": TRACE, "signature": "opaque-signature"}],
                "usage": {"output_tokens": 7, "output_tokens_details": {"thinking_tokens": 7}}}
    if provider == "mistral":
        return {"outputs": [{"type": "message.output", "role": "assistant", "model": model,
                             "finish_reason": "length", "content": [{"type": "thinking", "thinking": [
                                 {"type": "text", "text": TRACE}]}]}], "usage": {"completion_tokens": 7}}
    return chat_pb2.GetChatCompletionResponse(model=model, outputs=[{"finish_reason": "REASON_MAX_LEN",
        "message": {"role": "ROLE_ASSISTANT", "reasoning_content": TRACE, "encrypted_content": b"opaque"}}],
        usage={"reasoning_tokens": 7})


class ReasoningProviderTests(StudyCase):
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
