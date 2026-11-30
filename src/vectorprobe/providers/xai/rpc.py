"""Capture the single unary Grok chat exchange before the SDK interprets it."""

from contextlib import nullcontext
from datetime import datetime, timezone
from time import monotonic

import grpc
from google.protobuf.json_format import MessageToDict
from google.protobuf.message import DecodeError
from google.rpc import error_details_pb2, status_pb2
from xai_sdk import chat, tools
from xai_sdk.proto import chat_pb2, chat_pb2_grpc
from xai_sdk.sync.chat import Chat


def arguments(model, prompt, system, generation, search, location=None):
    messages = [chat.system(system)] if system is not None else []
    settings = generation.copy()
    if "reasoning_effort" in settings:
        settings["reasoning_effort"] = "EFFORT_" + settings["reasoning_effort"].upper()
    if "max_output_tokens" in settings:
        settings["max_tokens"] = settings.pop("max_output_tokens")
    if search:
        tool = tools.web_search(**{f"user_location_{key}": value for key, value in (location or {}).items()})
        settings.update(tools=[tool], tool_choice={"mode": "TOOL_MODE_AUTO"},
                        include=["INCLUDE_OPTION_WEB_SEARCH_CALL_OUTPUT", "INCLUDE_OPTION_INLINE_CITATIONS"])
    return {"messages": [*messages, chat.user(prompt)], "model": model, "service_tier": "SERVICE_TIER_DEFAULT",
            "store_messages": False, **settings}


def _json(message):
    # Preserve proto field names and presence. Printing absent fields would manufacture zeros.
    return MessageToDict(message, preserving_proto_field_name=True)


def request_wire(settings):
    return _json(chat_pb2.GetCompletionsRequest(n=1, **settings))


def _utc():
    return datetime.now(timezone.utc).isoformat()


class RpcExchange:
    """Only GetCompletion may cross this stub, once, with the selected key and deadline."""

    def __init__(self, endpoint, expected_wire, key, timeout):
        self.endpoint = endpoint
        self.expected = expected_wire
        self.key = key
        self.timeout = timeout
        self.request = self.response = self.status = self.grpc_status = None
        self.raw_issue = self.request_id = self.retry_after = self.unsent_reason = self.text_excerpt = None
        self.started_at = self.ended_at = self.latency = None
        self.dispatched = self.received = False
        self.raw_format = "protobuf_json"

    def _metadata(self, call):
        initial = dict(call.initial_metadata() or ())
        trailers = dict(call.trailing_metadata() or ())
        self.request_id = next((data[k] for data in (trailers, initial) for k in ("x-request-id", "request-id")
                                if isinstance(data.get(k), str)), None)
        self.region = next((data["x-served-region"] for data in (trailers, initial)
                            if isinstance(data.get("x-served-region"), str)), None)
        delay = trailers.get("grpc-retry-pushback-ms")
        if isinstance(delay, str) and delay.isascii() and delay.isdecimal() and len(delay) <= 12:
            self.retry_after = int(delay) / 1000
        binary = trailers.get("grpc-status-details-bin")
        if isinstance(binary, bytes):
            try:
                rich = status_pb2.Status.FromString(binary)
                if rich.code == call.code().value[0]:
                    for detail in rich.details:
                        hint = error_details_pb2.RetryInfo()
                        if detail.Unpack(hint):
                            self.retry_after = max(self.retry_after or 0, hint.retry_delay.ToTimedelta().total_seconds())
                    return _json(rich)
            except (DecodeError, ValueError, TypeError):
                pass
        return None

    def GetCompletion(self, message):
        if self.request is not None:
            raise ValueError("Only one chat RPC is allowed per attempt")
        self.request = _json(message)
        if self.expected is not None and self.request != self.expected:
            self.raw_issue = "SDK serialization differs from the saved wire"
            raise ValueError(self.raw_issue)
        self.started_at = _utc()
        started = monotonic()
        self.dispatched = True
        try:
            reply, call = self._rpc.with_call(message, timeout=self.timeout,
                                              metadata=(("authorization", "Bearer " + self.key),),
                                              wait_for_ready=False)
            self.grpc_status = call.code().name
            self.received = True
            self.response = _json(reply)
            self._metadata(call)
            return reply
        except grpc.RpcError as err:
            self.grpc_status = err.code().name
            rich = self._metadata(err)
            # A local deadline or disconnect cannot establish provider delivery.
            self.received = bool(rich or self.request_id or self.retry_after is not None or self.grpc_status in {
                "INVALID_ARGUMENT", "NOT_FOUND", "ALREADY_EXISTS", "FAILED_PRECONDITION",
                "ABORTED", "OUT_OF_RANGE", "DATA_LOSS", "PERMISSION_DENIED", "UNAUTHENTICATED",
            })
            self.response = rich or {"code": err.code().value[0], "message": err.details()}
            self.raw_format = "grpc_status_json"
            raise
        finally:
            self.ended_at = _utc()
            self.latency = monotonic() - started

    def sample(self, settings, channel=None):
        options = (("grpc.enable_retries", 0), ("grpc.service_config_disable_resolution", 1),
                   ("grpc.enable_http_proxy", 0), ("grpc.max_receive_message_length", 20 * 1024 * 1024))
        # The aggregate SDK client discovers a management key and installs a five-attempt retry policy.
        context = nullcontext(channel) if channel is not None else grpc.secure_channel(
            self.endpoint, grpc.ssl_channel_credentials(), options=options)
        with context as active:
            self._rpc = chat_pb2_grpc.ChatStub(active).GetCompletion
            Chat(self, None, None, **settings).sample()
