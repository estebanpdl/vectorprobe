"""Synchronous SDK dispatch inside the isolated adapter process."""

from importlib.metadata import version

import httpx2

from ..auth.schema import require_key
from ..settings import ENDPOINTS
from .evidence import is_error_response, received_error, response_metadata, successful
from .redaction import sanitize
from .requests import OPERATIONS, PACKAGES, prepare
from .search_evidence import search_evidence, search_record
from .transport import Exchange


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
            client.messages.with_raw_response.create(**arguments)
    else:
        from google import genai
        from google.genai import types
        options = types.HttpOptions(
            base_url="https://generativelanguage.googleapis.com", api_version="v1beta",
            timeout=timeout * 1000, retry_options=types.HttpRetryOptions(attempts=1),
            httpx_client=http, async_client_args={"trust_env": False},
        )
        with genai.Client(api_key=key, vertexai=False, enterprise=False, http_options=options) as client:
            client.models.generate_content(**arguments)


def collect(request, key, timeout, transport=None):
    provider = request["provider"]
    key = require_key(provider, key)
    endpoint, arguments = prepare(request)
    boundary = transport if transport is not None else httpx2.HTTPTransport(retries=0, trust_env=False)
    fixture = isinstance(boundary, httpx2.MockTransport)
    wire = Exchange(endpoint, boundary, request.get("wire"))
    with httpx2.Client(transport=wire, trust_env=False, follow_redirects=False, timeout=timeout) as http:
        try:
            _send(provider, arguments, key, http, timeout)
        except Exception:
            # SDK exceptions can include credentials and discard valid error bodies.
            # Classify using the evidence observed before SDK parsing or wrapping.
            pass
    package = PACKAGES[provider]
    body = wire.response
    receipt = {
        "provider": provider, "adapter": f"{provider}-direct/1", "sdk": package, "sdk_version": version(package),
        "operation": OPERATIONS[provider], "api_version": request["api_version"], "endpoint": endpoint,
        "requested_model": request["model"], "search_requested": request["web_search"],
        "transport_mode": "fake" if fixture else "direct",
        "dispatched": wire.dispatched, "http_status": wire.status, "request_id": wire.request_id,
        "retry_after": wire.retry_after, "latency_seconds": wire.latency, "raw_format": "http_json",
        "started_at": wire.started_at, "ended_at": wire.ended_at,
        "raw_request": wire.request, "raw_response": body, "raw_issue": wire.raw_issue,
        "raw_text_excerpt": wire.text_excerpt,
        "billing_evidence": None, "cost_usd": None, "safe_to_retry": False,
        "answer": None, **response_metadata(provider, body),
    }
    if wire.status is None:
        if wire.dispatched:
            receipt.update(status="outcome_unknown", receipt="missing", raw_issue="no reliable HTTP receipt")
        else:
            receipt.update(status="unsent", receipt="unsent", error_class="transient" if wire.unsent_reason else "local",
                           safe_to_retry=bool(wire.unsent_reason),
                           raw_issue=wire.unsent_reason or wire.raw_issue or "request did not reach the HTTP transport",
                           billing_evidence={"kind": "proven_unsent", "source": "transport boundary"}, cost_usd="0")
    elif is_error_response(wire.status, body):
        receipt.update(received_error(provider, wire.status, body, search_requested=request["web_search"]),
                       receipt="received_error")
        if isinstance(body, dict):
            receipt["search_evidence"] = search_evidence(provider, body, request["web_search"])
        if receipt["billing_evidence"]:
            receipt["cost_usd"] = "0"
    else:
        receipt["receipt"] = "received"
        receipt.update(successful(provider, body, request["web_search"]))
    receipt["search"] = search_record(request | {"wire": wire.request}, receipt["receipt"],
                                      receipt.pop("search_evidence", None), "offline" if fixture else "direct")
    if isinstance(body, dict) and receipt["request_id"] is None:
        receipt["request_id"] = body.get("request_id")
    return sanitize(receipt, [key], receipt=True)
