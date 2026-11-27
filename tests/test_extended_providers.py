from concurrent.futures import ThreadPoolExecutor
import json
import os
from unittest import TestCase
from unittest.mock import MagicMock, Mock, patch

from tests.network_guard import sitecustomize
import grpc
import httpx
from google.protobuf.any_pb2 import Any
from google.rpc import error_details_pb2, status_pb2
from xai_sdk.proto import chat_pb2, chat_pb2_grpc

from vectorprobe.auth.schema import AuthError
from vectorprobe.providers.capabilities import assess
from vectorprobe.providers.direct import worker_environment
from vectorprobe.providers.requests import OPERATIONS, fixture_wire, prepare
from vectorprobe.providers.sdk import collect
from vectorprobe.schema import StudyError
from .support import PROVIDER_KEY_VARIABLES, forbid_provider_key_reads
from .test_providers import request


MODELS = {"xai": "grok-4.3", "mistral": "mistral-small-2603", "openrouter": "mistralai/mistral-small-2603"}
KEYS = {p: f"stored-fixture-{p}" for p in MODELS}


def target(provider, search=False, **changes):
    options = dict(model=MODELS[provider], web_search=search, search_options={},
                   route="mistral/zdr" if provider == "openrouter" else None)
    req = request(provider, **(options | changes))
    return req | {"wire": fixture_wire(req)}


def xai_body():
    return chat_pb2.GetChatCompletionResponse(
        id="rpc-id", model=MODELS["xai"], citations=["https://source.example/a"],
        outputs=[{"finish_reason": "REASON_STOP", "message": {"role": "ROLE_ASSISTANT", "content": "Oak",
                 "citations": [{"start_index": 1, "end_index": 3, "web_citation": {"url": "https://source.example/a"}}]}}],
        usage={"prompt_tokens": 19, "completion_tokens": 3, "total_tokens": 22, "cost_in_usd_ticks": 1234567,
               "server_side_tools_used": ["SERVER_SIDE_TOOL_WEB_SEARCH"]})


def http_body(provider, search=True, *, model=None, upstream="Mistral"):
    if provider == "mistral":
        items = [{"type": "tool.execution", "name": "web_search", "completed_at": "2026-11-01T10:00:00Z",
                  "info": {"sources": [{"url": "https://source.example/one"}]}}] if search else []
        parts = [{"type": "text", "text": "Oak"}]
        if search:
            parts.append({"type": "tool_reference", "tool": "web_search", "title": "Trees", "url": "https://source.example/t"})
        return {"object": "conversation.response", "conversation_id": "conversation-id",
                "outputs": items + [{"type": "message.output", "role": "assistant", "model": MODELS[provider],
                                     "content": parts}],
                "usage": {"prompt_tokens": 20, "completion_tokens": 3, "total_tokens": 23,
                          "connectors": {"web_search": int(search)}}}
    items = [{"type": "openrouter:web_search", "id": "search", "status": "completed",
              "action": {"type": "search", "query": "tree", "sources": [{"type": "url", "url": "https://source.example/t"}]}}] if search else []
    model = model or MODELS["openrouter"]
    return {"id": "gateway-id", "status": "completed", "model": model,
            "openrouter_metadata": {"region": "eu", "endpoints": {"available": [
                {"selected": True, "model": model, "provider": upstream}]}},
            "output": items + [{"type": "message", "role": "assistant", "content": [
                {"type": "output_text", "text": "Oak", "annotations": [{"type": "url_citation",
                 "url": "https://source.example/t", "start_index": 0, "end_index": 3}] if search else []}]}],
            "usage": {"input_tokens": 20, "output_tokens": 3, "total_tokens": 23, "cost": 0.007005 if search else 0.000005,
                      "is_byok": False, "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
                      "server_tool_use_details": {"web_search_requests": int(search)}}}


def rpc_channel(reply):
    channel = MagicMock()
    rpc = Mock()
    def unary(method, *args, **kwargs):
        if method == OPERATIONS["xai"]:
            return rpc
        return Mock(side_effect=AssertionError("unexpected RPC"))
    channel.unary_unary.side_effect = unary
    call = Mock(code=lambda: grpc.StatusCode.OK, initial_metadata=lambda: (("x-request-id", "rpc-header"),),
                trailing_metadata=lambda: (("x-served-region", "us"),))
    rpc.with_call.return_value = (reply, call)
    return channel, rpc


class ExtendedProviderTests(TestCase):
    def test_paired_wire_explicit_store_keys_and_receipts(self):
        ambient = dict.fromkeys(PROVIDER_KEY_VARIABLES, "ambient-fixture")
        ambient["XAI_MANAGEMENT_KEY"] = "ambient-management"
        for provider in MODELS:
            for search in (False, True):
                with self.subTest(provider=provider, search=search), patch.dict(os.environ, ambient), forbid_provider_key_reads():
                    req = target(provider, search)
                    self.assertTrue(set(ambient).isdisjoint(worker_environment()))
                    with self.assertRaises(AuthError):
                        collect(req, "", 2, Mock())
                    if provider == "xai":
                        channel, rpc = rpc_channel(xai_body())
                        receipt = collect(req, KEYS[provider], 2, channel)
                        rpc.with_call.assert_called_once()
                        self.assertEqual(rpc.with_call.call_args.kwargs["metadata"], (("authorization", "Bearer " + KEYS[provider]),))
                        self.assertEqual((receipt["grpc_status"], receipt["http_status"], receipt["raw_format"]),
                                         ("OK", None, "protobuf_json"))
                        self.assertEqual(receipt["reported_charge"]["amount"], "0.0001234567")
                        self.assertEqual(receipt["raw_request"]["n"], 1)
                        self.assertEqual(receipt["served_region"], "us")
                    else:
                        def handler(call):
                            self.assertEqual((str(call.url), call.headers["authorization"]),
                                             (req["endpoint"], "Bearer " + KEYS[provider]))
                            self.assertEqual(json.loads(call.content), req["wire"])
                            return httpx.Response(200, json=http_body(provider, search), headers={"x-request-id": "http-id"})
                        send = Mock(side_effect=handler)
                        receipt = collect(req, KEYS[provider], 2, httpx.MockTransport(send))
                        send.assert_called_once()
                        if provider == "mistral":
                            self.assertIs(req["wire"]["store"], False)
                            self.assertNotIn("agent_id", req["wire"])
                        else:
                            self.assertEqual(req["wire"]["provider"],
                                             {"only": ["mistral/zdr"], "require_parameters": True, "allow_fallbacks": False})
                            self.assertEqual(req["wire"]["plugins"], [{"id": "web", "enabled": False}])
                            self.assertNotIn("models", req["wire"])
                            self.assertEqual((receipt["returned_upstream"], receipt["served_region"]), ("Mistral", "eu"))
                    self.assertEqual((receipt["status"], receipt["answer"], receipt["raw_request"]), ("answered", "Oak", req["wire"]))
                    self.assertEqual(receipt["search"]["sent"], search)
                    self.assertEqual("tools" in req["wire"], search)
                    if search:
                        self.assertEqual(receipt["search"]["observed"], "used")
                        self.assertTrue(receipt["search"]["occurrences"])
                    self.assertNotIn(KEYS[provider], json.dumps(receipt))

    def test_gateway_or_model_deviation_keeps_actual_answer(self):
        req = target("openrouter", True)
        body = http_body("openrouter") | {"model": "alternative", "provider": "other"}
        calls = Mock(return_value=httpx.Response(200, json=body))
        receipt = collect(req, KEYS["openrouter"], 4, httpx.MockTransport(calls))
        self.assertEqual((receipt["status"], receipt["answer"], receipt["raw_response"]), ("route_mismatch", "Oak", body))
        self.assertIn("alternative", receipt["reason"])
        self.assertIn("other", receipt["reason"])
        calls.assert_called_once()

    def test_unsupported_routes_tools_models_and_saved_wire(self):
        self.assertEqual(assess(target("openrouter", True, route=None))[0], "supported")
        for provider, changes in (("openrouter", {"route": "other"}),
                                  ("openrouter", {"model": "openrouter/auto"}), ("openrouter", {"search_options": {"engine": "auto"}}),
                                  ("mistral", {"search_options": {"tool_version": "web_search_premium"}})):
            req = target(provider, True) | changes
            self.assertNotEqual(assess(req)[0], "supported")
            with self.assertRaises(StudyError):
                prepare(req)
        for provider in MODELS:
            req = target(provider) | {"wire": {"model": "changed"}}
            channel, rpc = rpc_channel(xai_body())
            http_call = Mock(side_effect=AssertionError)
            boundary = channel if provider == "xai" else httpx.MockTransport(http_call)
            r = collect(req, KEYS[provider], 2, boundary)
            self.assertEqual((r["status"], r["dispatched"]), ("unsent", False))
            rpc.with_call.assert_not_called()
            http_call.assert_not_called()

    def test_transient_http_once_and_failed_tool_exposure(self):
        for provider in ("mistral", "openrouter"):
            body = {"error": {"code": 503, "message": "temporarily unavailable",
                              "metadata": {"usage": {"cost": 0, "is_byok": False}}}}
            handler = Mock(return_value=httpx.Response(503, json=body, headers={"retry-after": "7"}))
            receipt = collect(target(provider, True), KEYS[provider], 4, httpx.MockTransport(handler))
            self.assertEqual((receipt["error_class"], receipt["retry_after"], receipt["safe_to_retry"]), ("transient", "7", False))
            self.assertIsNone(receipt["reported_charge"])
            handler.assert_called_once()

    def test_grpc_rich_status_and_local_deadline_have_distinct_delivery_evidence(self):
        hint = Any()
        hint.Pack(error_details_pb2.RetryInfo(retry_delay={"seconds": 6}))
        status = status_pb2.Status(code=8, message="per minute rate limit", details=[hint])
        for code, trailers, expected in (
                (grpc.StatusCode.RESOURCE_EXHAUSTED, (("grpc-status-details-bin", status.SerializeToString()),), "received_error"),
                (grpc.StatusCode.DEADLINE_EXCEEDED, (), "outcome_unknown"),
                (grpc.StatusCode.PERMISSION_DENIED, (), "received_error")):
            class Failure(grpc.RpcError):
                def code(self): return code
                def initial_metadata(self): return ()
                def trailing_metadata(self): return trailers
                def details(self): return status.message if trailers else "fixture"
            channel, rpc = rpc_channel(xai_body())
            rpc.with_call.side_effect = Failure()
            receipt = collect(target("xai", True), KEYS["xai"], 2, channel)
            self.assertEqual((receipt["status"], receipt["grpc_status"], receipt["raw_format"]),
                             (expected, code.name, "grpc_status_json"))
            self.assertFalse(receipt["safe_to_retry"])
            if trailers:
                self.assertEqual((receipt["retry_after"], receipt["error_class"]), (6, "transient"))
                self.assertEqual(receipt["raw_response"]["details"][0]["retry_delay"], "6s")
            rpc.with_call.assert_called_once()

    def test_omitted_search_evidence_remains_unknown_and_tool_errors_are_distinct(self):
        from vectorprobe.providers.search_evidence import search_evidence
        for provider in MODELS:
            self.assertEqual(search_evidence(provider, {}, True)["observed"], "unknown")
        examples = {"mistral": {"outputs": [{"type":"tool.execution","name":"web_search","info":{"error":"timeout"}}]},
                    "xai": {"outputs":[{"message":{"tool_calls":[{"type":"TOOL_CALL_TYPE_WEB_SEARCH_TOOL",
                                                                 "status":"TOOL_CALL_STATUS_FAILED"}]}}]},
                    "openrouter": {"output":[{"type":"openrouter:web_search","status":"failed","error":"search failed"}]}}
        for provider, body in examples.items():
            evidence = search_evidence(provider, body, True)
            self.assertEqual(evidence["observed"], "failed")
            self.assertTrue(evidence["signals"])

    def test_completed_hosted_search_without_a_text_answer_is_incomplete(self):
        body = http_body("mistral")
        thought = {"type": "message.output", "role": "assistant",
                   "content": [{"type": "thinking", "thinking": [{"type": "text", "text": "Look up the source."}]}]}
        body["outputs"] = [thought, body["outputs"][0]]
        send = Mock(return_value=httpx.Response(200, json=body))
        receipt = collect(target("mistral", True), KEYS["mistral"], 5, httpx.MockTransport(send))
        send.assert_called_once()
        self.assertEqual((receipt["status"], receipt["answer"], receipt["search"]["observed"]),
                         ("incomplete", None, "used"))

    def test_grpc_core_cannot_replay_unavailable(self):
        calls = []
        class Service(chat_pb2_grpc.ChatServicer):
            def GetCompletion(self, req, context):
                calls.append(dict(context.invocation_metadata()))
                context.set_trailing_metadata((("x-request-id", "rpc-rejection"), ("grpc-retry-pushback-ms", "1200")))
                context.abort(grpc.StatusCode.UNAVAILABLE, "temporary capacity")
        with ThreadPoolExecutor(max_workers=1) as pool:
            server = grpc.server(pool)
            chat_pb2_grpc.add_ChatServicer_to_server(Service(), server)
            port = server.add_insecure_port("127.0.0.1:0")
            self.assertGreater(port, 0)
            server.start()
            def loopback(host, credentials, *, options):
                self.assertEqual(host, "api.x.ai:443")
                self.assertEqual(dict(options)["grpc.enable_retries"], 0)
                policy = {"methodConfig": [{"name": [{}], "retryPolicy": {"maxAttempts": 5, "initialBackoff": "0.01s",
                          "maxBackoff": "0.1s", "backoffMultiplier": 2, "retryableStatusCodes": ["UNAVAILABLE"]}}]}
                return grpc.insecure_channel(f"127.0.0.1:{port}", options=[*options, ("grpc.service_config", json.dumps(policy))])
            try:
                with patch("grpc.secure_channel", side_effect=loopback):
                    receipt = collect(target("xai", True), KEYS["xai"], 2_228_524)
            finally:
                server.stop(0).wait(5)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["authorization"], "Bearer " + KEYS["xai"])
        self.assertEqual((receipt["grpc_status"], receipt["status"], receipt["error_class"], receipt["safe_to_retry"]),
                         ("UNAVAILABLE", "received_error", "transient", False))
        self.assertEqual((receipt["retry_after"], receipt["request_id"]), (1.2, "rpc-rejection"))
