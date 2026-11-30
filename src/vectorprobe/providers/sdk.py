"""Synchronous SDK dispatch inside the isolated adapter process."""

from importlib.metadata import version

import httpx
import httpx2

from ..auth.schema import require_key
from ..planning.request_policy import transport_deadlines
from ..configuration.settings import ENDPOINTS
from ..evidence.evidence import is_error_response, received_error, response_metadata, successful, transport_error_fields
from ..evidence.redaction import sanitize
from ..evidence.reasoning_evidence import reasoning_record
from .requests import OPERATIONS, PACKAGES, prepare
from ..evidence.route_evidence import reported_charge
from ..evidence.search_evidence import search_evidence, search_record
from .transport import Exchange


class _NoAsyncTransport:
    def build_request(self, *args, **kwargs):
        raise RuntimeError("Only synchronous provider operations are allowed")

    async def send(self, *args, **kwargs):
        raise RuntimeError("Only synchronous provider operations are allowed")

    async def aclose(self):
        pass


def _send(provider, arguments, key, http, timeout):
    if provider == "openai":
        from openai import OpenAI
        with OpenAI(api_key=key, base_url="https://api.openai.com/v1", max_retries=0,
                    timeout=timeout, http_client=http) as client:
            client.responses.with_raw_response.create(**arguments)
    elif provider == "anthropic":
        from anthropic import Anthropic
        with Anthropic(api_key=key, base_url="https://api.anthropic.com", max_retries=0,
                       default_headers={"anthropic-version": ENDPOINTS["anthropic"][1]},
                       timeout=timeout, http_client=http) as client:
            client.messages.with_raw_response.create(**arguments, timeout=timeout)
    elif provider == "gemini":
        from google import genai
        from google.genai import types
        options = types.HttpOptions(
            base_url="https://generativelanguage.googleapis.com", api_version="v1beta",
            timeout=timeout * 1000, retry_options=types.HttpRetryOptions(attempts=1),
            httpx_client=http, async_client_args={"trust_env": False},
        )
        with genai.Client(api_key=key, vertexai=False, enterprise=False, http_options=options) as client:
            client.models.generate_content(**arguments)
    else:
        config = dict(api_key=key, client=http, async_client=_NoAsyncTransport(), retry_config=None,
                      timeout_ms=timeout * 1000)
        if provider == "mistral":
            from mistralai.client import Mistral
            client = Mistral(server_url="https://api.mistral.ai", **config)
            client.beta.conversations.start(**arguments, retries=None)
        else:
            from openrouter import OpenRouter
            client = OpenRouter(server_url="https://openrouter.ai/api/v1", **config)
            client.beta.responses.send(**arguments, retries=None, x_open_router_metadata="enabled")


def collect(request, key, timeout, transport=None):
    provider = request["provider"]
    key = require_key(provider, key)
    endpoint, arguments = prepare(request)
    deadlines = transport_deadlines(request, timeout)
    timeout = deadlines["transport_seconds"]
    if provider == "xai":
        from .xai.rpc import RpcExchange
        fixture = transport is not None
        wire = RpcExchange(endpoint, request.get("wire"), key, timeout)
    else:
        lib = httpx if provider in ("openrouter", "mistral") else httpx2
        fixture = isinstance(transport, (httpx.MockTransport, httpx2.MockTransport))
        wire = Exchange(endpoint, transport, request.get("wire"))
    sdk_error = None
    try:
        if provider == "xai":
            wire.sample(arguments, transport)
        else:
            if wire.transport is None:
                wire.transport = lib.HTTPTransport(retries=0, trust_env=False)
            with lib.Client(transport=wire, trust_env=False, follow_redirects=False, timeout=timeout) as http:
                _send(provider, arguments, key, http, timeout)
    except Exception as exc:
        # Keep the SDK diagnostic alongside any response the transport actually received.
        sdk_error = {"type": type(exc).__name__, "message": str(exc)}
        cause = exc.__cause__ or (None if exc.__suppress_context__ else exc.__context__)
        if cause is not None:
            sdk_error["cause"] = {"type": type(cause).__name__, "message": str(cause)}
    package = PACKAGES[provider]
    body = wire.response
    receipt = {
        "provider": provider, "adapter": f"{provider}-direct/1", "sdk": package, "sdk_version": version(package),
        "operation": OPERATIONS[provider], "api_version": request["api_version"], "endpoint": endpoint,
        "requested_model": request["model"], "search_requested": request["web_search"],
        "transport_mode": "fake" if fixture else "direct",
        "request_timeout": deadlines,
        "dispatched": wire.dispatched, "http_status": wire.status, "request_id": wire.request_id,
        "retry_after": wire.retry_after, "latency_seconds": wire.latency, "raw_format": getattr(wire, "raw_format", "http_json"),
        "started_at": wire.started_at, "ended_at": wire.ended_at,
        "raw_request": wire.request, "raw_response": body, "raw_issue": wire.raw_issue,
        "raw_text_excerpt": wire.text_excerpt,
        "billing_evidence": None, "cost_usd": None, "safe_to_retry": False,
        "answer": None, **response_metadata(provider, body),
    }
    if sdk_error is not None:
        receipt["sdk_error"] = sdk_error
    grpc_status = getattr(wire, "grpc_status", None)
    if provider == "xai":
        receipt["grpc_status"] = grpc_status
    receipt["served_region"] = getattr(wire, "region", None) or receipt.get("served_region")
    if getattr(wire, "upstream", None):
        receipt["returned_upstream"] = wire.upstream
        receipt["upstream_header"] = wire.upstream
    if not (wire.status is not None or getattr(wire, "received", False)):
        if wire.dispatched:
            receipt.update(status="outcome_unknown", receipt="missing", raw_issue="no reliable provider receipt")
        else:
            receipt.update(status="unsent", receipt="unsent", error_class="transient" if wire.unsent_reason else "local",
                           safe_to_retry=bool(wire.unsent_reason),
                           raw_issue=wire.unsent_reason or wire.raw_issue or "request did not reach the transport",
                           billing_evidence={"kind": "proven_unsent", "source": "transport boundary"}, cost_usd="0")
        receipt.update(transport_error_fields(sdk_error, receipt["raw_issue"]))
    elif is_error_response(wire.status, body, grpc_status):
        receipt.update(received_error(provider, wire.status, body, search_requested=request["web_search"], grpc_status=grpc_status),
                       receipt="received_error")
        if isinstance(body, dict):
            receipt["search_evidence"] = search_evidence(provider, body, request["web_search"])
        if receipt["billing_evidence"]:
            receipt["cost_usd"] = "0"
    else:
        receipt["receipt"] = "received"
        receipt.update(successful(provider, body, request["web_search"], request=request,
                                  upstream=receipt.get("returned_upstream")))
    receipt["reported_charge"] = reported_charge(provider, body, failed=receipt["receipt"] == "received_error",
                                                 search=request["web_search"])
    delivery = "received" if receipt["receipt"] == "received_error" else receipt["receipt"]
    receipt["reasoning"] = reasoning_record(request, delivery, body, upstream=receipt.get("returned_upstream"))
    receipt["search"] = search_record(request | {"wire": wire.request}, receipt["receipt"],
                                      receipt.pop("search_evidence", None), "offline" if fixture else "direct")
    if isinstance(body, dict) and receipt["request_id"] is None:
        receipt["request_id"] = body.get("request_id")
    return sanitize(receipt, [key], receipt=True)
