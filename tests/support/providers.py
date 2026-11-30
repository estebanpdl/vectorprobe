from unittest.mock import MagicMock, Mock, patch

import grpc
import httpx
import httpx2
from xai_sdk.proto import chat_pb2

from vectorprobe.providers.requests import OPERATIONS, fixture_wire
from vectorprobe.providers.sdk import collect
from vectorprobe.configuration.settings import ENDPOINTS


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


def direct_fixture(req, credential, *, timeout):
    provider = req["provider"]
    if credential.value != KEYS[provider] or credential.source != "store":
        raise AssertionError("Credential did not come from the store")
    if provider == "xai":
        body = xai_body()
        if not req["web_search"]:
            del body.usage.server_side_tools_used[:]
            del body.citations[:]
            del body.outputs[0].message.citations[:]
        channel, rpc = rpc_channel(body)
        channel.__enter__.return_value = channel
        with patch("grpc.secure_channel", return_value=channel):
            receipt = collect(req, credential.value, timeout)
        if rpc.with_call.call_count != 1 or rpc.with_call.call_args.kwargs["metadata"] != (("authorization", "Bearer " + KEYS[provider]),):
            raise AssertionError("Unexpected chat RPC")
        return receipt
    class LocalBoundary(httpx.BaseTransport):
        def handle_request(self, call):
            if call.headers["authorization"] != "Bearer " + KEYS[provider]:
                raise AssertionError("Unexpected HTTP credential")
            return httpx.Response(200, json=http_body(provider, req["web_search"]))
    return collect(req, credential.value, timeout, LocalBoundary())
