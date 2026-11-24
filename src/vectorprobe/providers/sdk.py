"""Synchronous SDK dispatch inside the isolated adapter process."""

from importlib.metadata import version

import httpx2

from ..settings import ENDPOINTS
from .evidence import received_error, response_metadata, successful
from .redaction import sanitize
from .requests import OPERATIONS, PACKAGES, prepare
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
    endpoint, arguments = prepare(request)
    wire = Exchange(endpoint, transport if transport is not None else httpx2.HTTPTransport(retries=0, trust_env=False))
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
        "requested_model": request["model"], "search_requested": False,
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
                           raw_issue=wire.unsent_reason or "request did not reach the HTTP transport",
                           billing_evidence={"kind": "proven_unsent", "source": "transport boundary"}, cost_usd="0")
    elif not 200 <= wire.status < 300 or (isinstance(body, dict) and (
            body.get("error") is not None or body.get("status") == "failed" or body.get("type") == "error")):
        receipt.update(received_error(provider, wire.status, body), receipt="received_error")
        if receipt["billing_evidence"]:
            receipt["cost_usd"] = "0"
    else:
        receipt["receipt"] = "received"
        try:
            receipt.update(successful(provider, body))
        except (AttributeError, IndexError, KeyError, TypeError, ValueError):
            receipt.update(status="parse_error")
    if isinstance(body, dict) and receipt["request_id"] is None:
        receipt["request_id"] = body.get("request_id")
    return sanitize(receipt, [key], receipt=True)
