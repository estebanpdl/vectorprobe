import json

import httpx2

from vectorprobe.execution.adapter import TransportReceipt, fake_transport
from vectorprobe.providers.sdk import collect
from .providers import BODIES


def answer(wire):
    return fake_transport(wire) | {"usage": {"input_tokens": 32, "output_tokens": 16}}


class ReceiptHTTP(httpx2.BaseTransport):
    def __init__(self, respond):
        self.respond = respond
        self.evidence = {}

    def handle_request(self, request):
        response = self.respond(json.loads(request.read()))
        receipt = response if isinstance(response, TransportReceipt) else TransportReceipt(response)
        if receipt.delivery == "missing":
            raise httpx2.ReadTimeout("response lost", request=request)
        if receipt.billing_evidence:
            self.evidence["billing_evidence"] = receipt.billing_evidence
        if receipt.reported_charge:
            self.evidence["reported_charge"] = receipt.reported_charge
        return httpx2.Response(receipt.http_status, json=receipt.body)


def dispatch_for(respond):
    def dispatch(request, credential, *, timeout):
        http = ReceiptHTTP(respond)
        return collect(request, credential.value, timeout, http) | http.evidence
    return dispatch


def paired_receipt(request, credential, *, timeout):
    provider, search = request["provider"], request["web_search"]
    if provider == "openai":
        usage = {"input_tokens": 4455 if search else 19, "output_tokens": 5 if search else 19,
                 "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 4452 if search else 0}}
    elif provider == "anthropic":
        usage = {"input_tokens": 2227 if search else 21, "output_tokens": 5}
    else:
        usage = {"promptTokenCount": 14, "candidatesTokenCount": 1, "totalTokenCount": 15}
    body = BODIES[provider] | {"usageMetadata" if provider == "gemini" else "usage": usage}
    return {"receipt": "received", "http_status": 200, "raw_response": body, "raw_request": request["wire"],
            "transport_mode": "direct", "raw_format": "http_json"}
