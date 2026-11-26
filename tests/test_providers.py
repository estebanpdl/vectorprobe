import hashlib
import json
import os
from importlib.metadata import version
from pathlib import Path
import subprocess
from unittest import TestCase, mock

from tests.network_guard import sitecustomize
import httpx2
from vectorprobe.auth.schema import AuthError, Credential
from vectorprobe.providers import direct
from vectorprobe.providers.redaction import MASK, sanitize
from vectorprobe.providers.requests import PACKAGES
from vectorprobe.providers.sdk import collect
from vectorprobe.providers.transport import Exchange
from vectorprobe.schema import StudyError
from vectorprobe.settings import ENDPOINTS
from .support import PROVIDER_KEY_VARIABLES, forbid_provider_key_reads

KEY = "synthetic-provider-key+%42"
PROMPT = "  ¿Dónde?\n🌳  "
SYSTEM = "  Answer verbatim.\n"

BODIES = {
    "openai": {"id": "response-1", "model": "returned-alias", "status": "completed", "output": [
        {"type": "message", "content": [{"type": "output_text", "text": "one"}, {"type": "output_text", "text": "two"}]}],
        "usage": {"input_tokens": 10, "output_tokens": 3, "future": 8}},
    "anthropic": {"id": "response-2", "model": "returned-alias", "type": "message", "role": "assistant",
                  "stop_reason": "end_turn", "content": [{"type": "text", "text": "one"}, {"type": "text", "text": "two"}],
                  "usage": {"input_tokens": 10, "output_tokens": 3, "future": 8}},
    "gemini": {"responseId": "response-3", "modelVersion": "returned-revision", "candidates": [
        {"finishReason": "STOP", "content": {"parts": [{"thought": True, "text": "reason"},
                                                      {"text": "one"}, {"text": "two"}]}}],
        "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 3, "future": 8}},
}


def request(provider, **changes):
    endpoint, api_version = ENDPOINTS[provider]
    return {"provider": provider, "endpoint": endpoint, "api_version": api_version, "model": "fixture-model",
            "prompt": PROMPT, "system_prompt": SYSTEM, "generation": {"max_output_tokens": 43},
            "web_search": False, **changes}


def exchange(provider, handler, **changes):
    calls = []
    def record(req):
        calls.append(req)
        return handler(req)
    result = collect(request(provider, **changes), KEY, 12, httpx2.MockTransport(record))
    return result, calls


class ProviderTests(TestCase):
    def test_exact_sdk_wire_and_raw_receipts(self):
        generation = {"max_output_tokens": 43, "temperature": 0.4, "top_p": 0.75}
        for provider in BODIES:
            with self.subTest(provider=provider):
                body = BODIES[provider] | {"unrecognized": [{"safe": None}]}
                model = "claude-haiku-4-5-20251001" if provider == "anthropic" else "fixture-model"
                settings = {"max_output_tokens": 43, "temperature": 0.4} if provider == "anthropic" else generation
                result, calls = exchange(provider, lambda _: httpx2.Response(200, json=body, headers={
                    "x-request-id": "header-id", "set-cookie": "unrelated-private-cookie",
                }), generation=settings, model=model)
                self.assertEqual(len(calls), 1)
                req = calls[0]
                payload = json.loads(req.content)
                endpoint = ENDPOINTS[provider][0]
                self.assertEqual(req.method, "POST")
                self.assertIn(KEY, (req.headers.get("x-api-key"), req.headers.get("x-goog-api-key"),
                                    req.headers.get("authorization", "").removeprefix("Bearer ")))
                if provider == "openai":
                    expected = {"model": "fixture-model", "input": PROMPT, "instructions": SYSTEM,
                                "service_tier": "default", **generation}
                elif provider == "anthropic":
                    self.assertEqual(req.headers["anthropic-version"], "2023-06-01")
                    expected = {"model": model, "messages": [{"role": "user", "content": PROMPT}],
                                "system": SYSTEM, "max_tokens": 43, "temperature": 0.4,
                                "service_tier": "standard_only"}
                else:
                    endpoint += "/fixture-model:generateContent"
                    expected = {"contents": [{"role": "user", "parts": [{"text": PROMPT}]}],
                                "systemInstruction": {"parts": [{"text": SYSTEM}]}, "serviceTier": "standard",
                                "generationConfig": {"maxOutputTokens": 43, "temperature": 0.4, "topP": 0.75}}
                self.assertEqual(str(req.url), endpoint)
                self.assertEqual(payload, expected)
                self.assertEqual((result["endpoint"], result["raw_request"], result["raw_response"]), (endpoint, payload, body))
                self.assertEqual((result["answer"], result["status"], result["request_id"]), ("onetwo", "answered", "header-id"))
                self.assertTrue(result["response_id"].startswith("response-"))
                self.assertEqual(result["usage"]["future"], 8)
                self.assertEqual(result["sdk_version"], version(PACKAGES[provider]))
                self.assertTrue(result["adapter"].endswith("/1"))
                self.assertTrue(result["finish_reason"])
                self.assertIsNone(result["cost_usd"])
                self.assertNotIn("unrelated-private-cookie", json.dumps(result))
                self.assertNotIn(KEY, json.dumps(result))

    def test_absent_system_and_auto_continuation_disabled(self):
        for provider in BODIES:
            body = BODIES[provider]
            if provider == "gemini":
                body = {"candidates": [{"finishReason": "CONTINUATION", "continuationToken": "Y29udGludWU=",
                                        "content": {"role": "model", "parts": [{"text": "partial"}]}}]}
            handle = Exchange.handle_request
            with mock.patch.object(Exchange, "handle_request", autospec=True, side_effect=handle) as attempts:
                receipt, calls = exchange(provider, lambda _: httpx2.Response(200, json=body), system_prompt=None)
            self.assertEqual(attempts.call_count, 1)
            self.assertEqual(len(calls), 1)
            self.assertFalse({"instructions", "system", "systemInstruction", "tools"} & receipt["raw_request"].keys())
            if provider == "gemini":
                self.assertEqual(receipt["status"], "incomplete")

    def test_sdk_retry_settings_are_explicit(self):
        import anthropic
        import openai
        from google import genai
        for provider, module, client_class in (("openai", openai, "OpenAI"), ("anthropic", anthropic, "Anthropic"),
                                               ("gemini", genai, "Client")):
            with mock.patch.object(module, client_class, wraps=getattr(module, client_class)) as client:
                receipt, calls = exchange(provider, lambda _: httpx2.Response(503, json={"error": {}}))
            self.assertEqual((len(calls), receipt["status"]), (1, "received_error"))
            options = client.call_args.kwargs
            self.assertEqual(options["api_key"], KEY)
            if provider == "gemini":
                self.assertEqual(options["http_options"].retry_options.attempts, 1)
                self.assertFalse(options["vertexai"])
                self.assertFalse(options["enterprise"])
            else:
                self.assertEqual(options["max_retries"], 0)

    def test_adapter_paths_never_look_up_provider_keys_or_construct_a_keyless_client(self):
        clients = {"openai": "openai.OpenAI", "anthropic": "anthropic.Anthropic", "gemini": "google.genai.Client"}
        with mock.patch.dict(os.environ, dict.fromkeys(PROVIDER_KEY_VARIABLES, "unused-ambient-key")):
            for provider, target in clients.items():
                req = request(provider)
                with self.subTest(provider=provider), mock.patch(target) as client, forbid_provider_key_reads():
                    for key in (None, ""):
                        with self.assertRaisesRegex(AuthError, f"vectorprobe auth set {provider}"):
                            collect(req, key, 10, httpx2.MockTransport(mock.Mock()))
                    with mock.patch.object(subprocess, "run") as child:
                        for credential in (Credential("missing"), Credential("environment", "unused-ambient-key")):
                            with self.assertRaisesRegex(AuthError, f"vectorprobe auth set {provider}"):
                                direct.dispatch_once(req, credential)
                        child.assert_not_called()
                    self.assertTrue(set(direct.worker_environment()).isdisjoint(PROVIDER_KEY_VARIABLES))
                    client.assert_not_called()
                    collect(req, KEY, 10, httpx2.MockTransport(mock.Mock()))
                    self.assertEqual(client.call_args.kwargs["api_key"], KEY)

    def test_unsupported_route_model_search_and_anthropic_bound_never_dispatch(self):
        from vectorprobe.providers.requests import prepare
        for change in ({"endpoint": "https://example.org/messages"}, {"api_version": "other"},
                       {"region": "other"}, {"route": "other"}, {"model": "../models/other?key=x"},
                       {"generation": {}}, {"generation": {"max_output_tokens": True}},
                       {"generation": {"max_output_tokens": 0}}, {"web_search": True, "search_options": {"tool_version": "other"}}):
            with self.subTest(change=change), self.assertRaises(StudyError):
                prepare(request("anthropic", **change))

    def test_received_errors_and_billing_sources_never_replay(self):
        cases = [
            ("openai", 429, {"code": "slow_down"}, "transient", False),
            ("openai", 503, {"code": "server_is_overloaded"}, "transient", False),
            ("openai", 429, {"code": "insufficient_quota"}, "terminal", False),
            ("anthropic", 401, {"type": "authentication_error"}, "terminal", False),
            ("anthropic", 429, {"type": "rate_limit_error"}, "transient", False),
            ("anthropic", 429, {"type": "rate_limit_error", "message": "spend limit reached"}, "terminal", False),
            ("anthropic", 529, {"type": "overloaded_error"}, "transient", False),
            ("anthropic", 504, {"type": "timeout_error"}, "transient", False),
            ("gemini", 400, {"code": 400, "status": "INVALID_ARGUMENT"}, "terminal", True),
            ("gemini", 500, {"code": 500, "status": "INTERNAL"}, "transient", True),
            ("gemini", 500, {}, "transient", False),
            ("gemini", 503, {"code": 503, "status": "UNAVAILABLE"}, "transient", False),
            ("gemini", 429, {"code": 429, "status": "RESOURCE_EXHAUSTED"}, "unclassified", False),
            ("gemini", 429, {"code": 429, "status": "RESOURCE_EXHAUSTED",
                             "message": "Requests per minute exceeded"}, "transient", False),
            ("gemini", 429, {"code": 429, "status": "RESOURCE_EXHAUSTED", "details": [
                {"violations": [{"quotaId": "RequestsPerDayPerProjectPerModel"}]}]}, "terminal", False),
        ]
        for provider, status, err, kind, unbilled in cases:
            with self.subTest(provider=provider, status=status, err=err):
                body = {"error": err, "future": 7}
                receipt, calls = exchange(provider, lambda _: httpx2.Response(status, json=body, headers={"retry-after": "2"}))
                self.assertEqual(len(calls), 1)
                self.assertEqual((receipt["status"], receipt["raw_response"], receipt["error_class"], receipt["retry_after"]),
                                 ("received_error", body, kind, "2"))
                self.assertEqual(receipt["safe_to_retry"], unbilled and kind == "transient")
                self.assertEqual(receipt["cost_usd"], "0" if unbilled else None)
                if unbilled:
                    self.assertIn("billing", receipt["billing_evidence"]["source"])
                    self.assertEqual(receipt["billing_evidence"]["date"], "2026-11-24")

    def test_openai_reasoning_and_cache_are_breakdowns(self):
        usage = {"input_tokens": 19, "input_tokens_details": {"cached_tokens": 5, "cache_write_tokens": 2,
                 "cache_write_tokens_details": {"ttl_12h_tokens": 2, "ttl_30m_tokens": 0}},
                 "output_tokens": 19, "output_tokens_details": {"reasoning_tokens": 12}}
        for totals in ({"total_tokens": 38}, {}):
            body = BODIES["openai"] | {"output": [{"type": "reasoning", "summary": []}, *BODIES["openai"]["output"]],
                                      "usage": usage | totals}
            receipt, calls = exchange("openai", lambda _: httpx2.Response(200, json=body))
            self.assertEqual(len(calls), 1)
            self.assertEqual(receipt["answer"], "onetwo")
            self.assertEqual(receipt["raw_response"], body)
            self.assertEqual(receipt["token_counts"], {"input": 19, "output": 19, "total": 38, "reasoning": 12,
                                                      "cached_input": 5, "cache_write": 2})

    def test_signed_gemini_text_and_body_id_without_http_id(self):
        part = {"text": "blue", "thoughtSignature": "c2lnbmVk"}
        body = {"responseId": "body-only", "modelVersion": "fixture-version",
                "candidates": [{"finishReason": "STOP", "content": {"parts": [part]}}],
                "usageMetadata": {"promptTokenCount": 14, "candidatesTokenCount": 2, "serviceTier": "standard"}}
        receipt, calls = exchange("gemini", lambda _: httpx2.Response(200, json=body))
        self.assertEqual(len(calls), 1)
        self.assertEqual((receipt["request_id"], receipt["response_id"], receipt["answer"]), (None, "body-only", "blue"))
        self.assertEqual(receipt["usage"]["serviceTier"], "standard")
        self.assertEqual(receipt["raw_response"], body)

    def test_confirmed_anthropic_rejections_and_lost_receipt(self):
        for status, error, safe in (
            (400, {"type": "invalid_request_error", "message": "Your credit balance is too low to access the Anthropic API."}, False),
            (429, {"type": "rate_limit_error", "message": "Requests per minute exceeded."}, True),
        ):
            body = {"type": "error", "error": error, "request_id": "rejected-request"}
            receipt, calls = exchange("anthropic", lambda _: httpx2.Response(status, json=body))
            self.assertEqual(len(calls), 1)
            self.assertEqual(receipt["raw_response"], body)
            self.assertEqual((receipt["status"], receipt["cost_usd"], receipt["safe_to_retry"]), ("received_error", "0", safe))
            self.assertEqual(receipt["error_class"], "transient" if safe else "terminal")
            self.assertEqual(receipt["billing_evidence"]["date"], "2026-11-24")
            self.assertIn("support.claude.com", receipt["billing_evidence"]["source"])
        def lost(req):
            raise httpx2.ReadTimeout("receipt lost", request=req)
        receipt, _ = exchange("anthropic", lost)
        self.assertEqual((receipt["status"], receipt["safe_to_retry"]), ("outcome_unknown", False))
        self.assertIsNone(receipt["billing_evidence"])
        self.assertIsNone(receipt["cost_usd"])

    def test_interrupted_unreadable_and_redirected_responses(self):
        def timeout(req):
            raise httpx2.ReadTimeout(KEY, request=req)
        def connect(req):
            raise httpx2.ConnectError(KEY, request=req)
        for provider in BODIES:
            for handler, status in ((timeout, "outcome_unknown"), (connect, "unsent"),
                                    (lambda _: httpx2.Response(200, content=b"{bad"), "parse_error"),
                                    (lambda _: httpx2.Response(302, headers={"Location": "https://example.org/new"}), "received_error")):
                receipt, calls = exchange(provider, handler)
                self.assertEqual(len(calls), 1)
                self.assertEqual(receipt["status"], status)
                self.assertNotIn(KEY, json.dumps(receipt))
                if status == "unsent":
                    self.assertFalse(receipt["dispatched"])
                    self.assertTrue(receipt["safe_to_retry"])
                elif status == "parse_error":
                    self.assertTrue(receipt["raw_issue"])

    def test_raw_survives_parse_errors_and_masks_configured_key(self):
        body = {"candidates": [None], "echo": KEY, "nested": [{"api_key": "other"},
                {"link": "https://user:pass@example.org/path?q=ok&access_token=other#part"}],
                "safe": "https://example.org/path?a=%25&q=keep", "usageMetadata": {"candidatesTokenCount": 1}}
        receipt, _ = exchange("gemini", lambda _: httpx2.Response(200, json=body))
        self.assertEqual(receipt["status"], "parse_error")
        self.assertEqual(receipt["usage"], body["usageMetadata"])
        self.assertEqual(receipt["raw_response"], body | {"echo": MASK})
        self.assertEqual(sanitize({"Authorization": "Bearer unrelated", KEY: "ordinary"}, [KEY]),
                         {"Authorization": MASK, MASK: "ordinary"})
        self.assertEqual(sanitize({"status": "answered", "answer": "status"}, ["status"], receipt=True),
                         {"status": "answered", "answer": MASK})
        self.assertEqual(sanitize({"transport_mode": "fake", "answer": "fake"}, ["fake"], receipt=True),
                         {"transport_mode": "fake", "answer": MASK})

    def test_model_research_text_and_provider_metadata_are_preserved(self):
        prompt = "What is basic income? Answer briefly."
        url = "https://example.org/a?token=source%2Fid&id=7&sig=ref"
        answer = f"Basic income is a policy. Bearer bonds are unregistered. See {url}."
        thinking = {"type": "thinking", "thinking": "BASIC services come first.", "signature": "provider-signature"}
        metadata = {"key": "primary", "token": "noun", "raw_issue": "Bearer bonds",
                    "link": "https://archive:public@example.org/", "sample": "sk-example-identifier"}
        for suffix, expected_suffix in (("", ""), (f" Key {KEY}.", f" Key {MASK}.")):
            with self.subTest(echoed=bool(suffix)):
                body = BODIES["anthropic"] | {"metadata": metadata, "content": [
                    thinking, {"type": "text", "text": answer + suffix}]}
                result, _ = exchange("anthropic", lambda _: httpx2.Response(200, json=body), prompt=prompt)
                self.assertEqual(result["raw_request"]["messages"][0]["content"], prompt)
                self.assertEqual(result["answer"], answer + expected_suffix)
                self.assertEqual(result["raw_response"], body | {"content": [
                    thinking, {"type": "text", "text": answer + expected_suffix}]})

    def test_pattern_rules_apply_to_each_diagnostic_field(self):
        text = ("Basic abc Bearer xyz sk-example-identifier "
                "https://reader:password@example.org/a?token=opaque&id=7&sig=signed")
        expected = (f"Basic {MASK} Bearer {MASK} {MASK} "
                    f"https://{MASK}@example.org/a?token={MASK}&id=7&sig={MASK}")
        fields = ("error_message", "raw_text_excerpt", "raw_issue")
        receipt = {field: text for field in fields}
        self.assertEqual(sanitize(receipt, [KEY], receipt=True), dict.fromkeys(fields, expected))
        nested = {"key": "value", "token": "value", "signature": "value"}
        self.assertEqual(sanitize({"raw_issue": nested}, [KEY], receipt=True),
                         {"raw_issue": dict.fromkeys(nested, MASK)})

    def test_only_the_matching_part_of_an_encoded_citation_is_masked(self):
        url = ("https://example.org/a?token=ref+%2fid&sig=before-synthetic-provider-key%2b%2542-after"
               "&token=%73ynthetic-provider-key%2B%2542&id=%30#part")
        expected = (f"https://example.org/a?token=ref+%2fid&sig=before-{MASK}-after"
                    f"&token={MASK}&id=%30#part")
        receipt = {"answer": url, "raw_request": [{KEY: url}], "raw_response": {"signature": url}}
        sanitized = sanitize(receipt, [KEY], receipt=True)
        self.assertEqual(sanitized, {"answer": expected, "raw_request": [{MASK: expected}],
                                     "raw_response": {"signature": expected}})
        self.assertEqual(sanitize(sanitized, [KEY], receipt=True), sanitized)
        # Short credentials can also occur inside the mask on a later receipt pass.
        self.assertEqual(sanitize({"answer": "ACT " + MASK}, ["ACT"], receipt=True),
                         {"answer": MASK + " " + MASK})

    def test_non_json_gateway_diagnostic_is_partial_and_has_no_billing_evidence(self):
        receipt, _ = exchange("gemini", lambda _: httpx2.Response(500, text="Service temporarily unavailable"))
        self.assertEqual(receipt["status"], "received_error")
        self.assertEqual(receipt["raw_text_excerpt"], "Service temporarily unavailable")
        self.assertIsNone(receipt["billing_evidence"])
        receipt, _ = exchange("gemini", lambda _: httpx2.Response(500, text="Authorization: Bearer unrelated"))
        self.assertIsNone(receipt["raw_text_excerpt"])

    def test_transport_refuses_second_or_wrong_request(self):
        seen = []
        def underlying(req):
            seen.append(req)
            return httpx2.Response(200, json={})
        boundary = Exchange("https://example.org/path", httpx2.MockTransport(underlying))
        with httpx2.Client(transport=boundary, trust_env=False) as client:
            with self.assertRaises(ValueError):
                client.post("https://example.org/other", json={})
            client.post("https://example.org/path", json={})
            with self.assertRaises(ValueError):
                client.post("https://example.org/path", json={})
        self.assertEqual(len(seen), 1)

    def test_lost_worker_receipt_retains_uncertain_exposure(self):
        with mock.patch.object(subprocess, "run", side_effect=BrokenPipeError(KEY)):
            result = direct.dispatch_once(request("openai"), Credential("store", KEY))
        self.assertEqual(result["status"], "outcome_unknown")
        self.assertIsNone(result["cost_usd"])
        self.assertIsNone(result["dispatched"])
        self.assertNotIn(KEY, json.dumps(result))

    def test_isolated_worker_ignores_ambient_configuration_and_exports_only_receipt(self):
        # Insert the socket guard and a mock transport before the child SDK imports.
        # All other arguments, JSON IPC and the environment are the production path.
        original_run = subprocess.run
        guard = Path(sitecustomize.__file__)
        expected_header = hashlib.sha256(KEY.encode()).hexdigest()
        def guarded(command, **kwargs):
            self.assertNotIn(KEY, str(command))
            self.assertNotIn(KEY, str(kwargs["env"]))
            provider = json.loads(kwargs["input"])[0]["provider"]
            index = command.index("-c") + 1
            command[index] = (f"import runpy; runpy.run_path({str(guard)!r}); "
                              "import hashlib, httpx2; "
                              f"body={BODIES[provider]!r}; "
                              "httpx2.HTTPTransport=lambda **kw: httpx2.MockTransport(lambda req: "
                              "httpx2.Response(200,json=body) if 'OpenAI-Project' not in req.headers "
                              "and 'OpenAI-Organization' not in req.headers and 'x-ambient' not in req.headers "
                              "and hashlib.sha256((req.headers.get('x-api-key') or req.headers.get('x-goog-api-key') "
                              f"or req.headers.get('authorization','').removeprefix('Bearer ')).encode()).hexdigest()=={expected_header!r} "
                              "else httpx2.Response(403,json={})); "
                              + command[index])
            self.assertNotIn(KEY, str(command))
            return original_run(command, **kwargs)
        ambient = {k: KEY for k in ("OPENAI_BASE_URL", "OPENAI_PROJECT_ID", "OPENAI_ORG_ID", "OPENAI_LOG",
                                     "ANTHROPIC_CUSTOM_HEADERS", "ANTHROPIC_AUTH_TOKEN", "GEMINI_API_KEY",
                                     "GOOGLE_API_KEY", "GOOGLE_GENAI_USE_VERTEXAI", "GOOGLE_GEMINI_BASE_URL",
                                     "HTTPS_PROXY", "SSLKEYLOGFILE", "OTEL_EXPORTER_OTLP_ENDPOINT", "PYTHONPATH")}
        ambient.update(dict.fromkeys(PROVIDER_KEY_VARIABLES, "unused-ambient-key"))
        with (mock.patch.dict(os.environ, ambient), mock.patch.object(subprocess, "run", side_effect=guarded),
              forbid_provider_key_reads()):
            for provider in BODIES:
                with self.subTest(provider=provider):
                    result = direct.dispatch_once(request(provider), Credential("store", KEY))
                    self.assertEqual(result["status"], "answered")
                    self.assertNotIn(KEY, json.dumps(result))
