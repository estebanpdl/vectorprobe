"""Synthetic responses and the injectable, single-call transport boundary."""

from dataclasses import dataclass
from typing import Callable


@dataclass(frozen=True)
class TransportReceipt:
    """Delivery evidence; a reported whole-request charge carries amount, currency and source."""

    body: object = None
    http_status: int | None = 200
    delivery: str = "received"
    retry_after: str | float | None = None
    billing_evidence: dict | None = None
    issue: str | None = None
    error_class: str | None = None
    reported_charge: dict | None = None
    sdk_receipt: dict | None = None
    grpc_status: str | None = None


Transport = Callable[[dict], dict | TransportReceipt]


def fake_transport(request: dict) -> dict | TransportReceipt:
    text = "Offline fixture response."
    if "n" in request and "messages" in request:
        body = {"model": request["model"], "outputs": [{"finish_reason": "REASON_STOP",
                "message": {"role": "ROLE_ASSISTANT", "content": text}}]}
        return TransportReceipt(body=body, http_status=None, grpc_status="OK")
    if "inputs" in request:
        return {"object": "conversation.response", "outputs": [{"type": "message.output",
                "role": "assistant", "model": request["model"], "content": text}]}
    if "contents" in request:
        return {"candidates": [{"finishReason": "STOP", "content": {"role": "model", "parts": [{"text": text}]}}]}
    if "messages" in request:
        return {"type": "message", "role": "assistant", "model": request["model"], "stop_reason": "end_turn",
                "content": [{"type": "text", "text": text}]}
    return {
        "object": "response",
        "status": "completed",
        "model": request["model"],
        "output": [{"type": "message", "role": "assistant", "content": [
            {"type": "output_text", "text": text, "annotations": []},
        ]}],
    }


def wire_request(request: dict) -> dict:
    wire = {"model": request["model"], "input": request["prompt"]}
    if request["system_prompt"] is not None:
        wire["instructions"] = request["system_prompt"]
    wire.update(request["generation"])
    if "reasoning_effort" in wire:
        wire["reasoning"] = {"effort": wire.pop("reasoning_effort")}
    if request["web_search"]:
        wire["tools"] = [{"type": "web_search", **request["search_options"]}]
        wire["tool_choice"] = "auto"
        wire["include"] = ["web_search_call.action.sources"]
    return wire


@dataclass
class Outcome:
    status: str
    observed: str
    answer: str | None = None
    reason: str | None = None
    error_code: str | None = None
    error_message: str | None = None


def extract(response: dict, search_requested: bool, *, observed=None) -> Outcome:
    if observed is None:
        from ..providers.search_evidence import search_evidence
        observed = search_evidence("openai", response, search_requested)["observed"]
    if not isinstance(response, dict):
        return Outcome("parse_error", "unknown", error_message="expected a response object")
    error = response.get("error")
    if error is not None or response.get("status") == "failed":
        error = error if isinstance(error, dict) else {}
        return Outcome("received_error", "unknown", error_code=error.get("code"), error_message=error.get("message"))
    output = response.get("output")
    if not isinstance(output, list):
        return Outcome("parse_error", "unknown", error_message="missing response output array")
    answers = []
    refusals = []
    for item in output:
        if not isinstance(item, dict):
            return Outcome("parse_error", observed, error_message="invalid response output item")
        if item.get("type") == "message":
            content = item.get("content")
            if not isinstance(content, list):
                return Outcome("parse_error", observed, error_message="invalid message content")
            for part in content:
                if not isinstance(part, dict):
                    return Outcome("parse_error", observed, error_message="invalid content part")
                if part.get("type") == "output_text" and isinstance(part.get("text"), str):
                    answers.append(part["text"])
                if part.get("type") == "refusal" and isinstance(part.get("refusal"), str):
                    refusals.append(part["refusal"])
    answer = "".join(answers) if answers else None
    if response.get("status") == "incomplete":
        details = response.get("incomplete_details")
        reason = details.get("reason") if isinstance(details, dict) else None
        if not isinstance(reason, str):
            reason = None
        status = {"max_output_tokens": "truncated", "content_filter": "filtered"}.get(reason, "incomplete")
        return Outcome(status, observed, answer, reason)
    if refusals:
        return Outcome("refused", observed, answer, "".join(refusals))
    if response.get("status") != "completed" or answer is None:
        return Outcome("parse_error", observed, answer, error_message="missing completed assistant text")
    return Outcome("answered", observed, answer)


def capture(wire: dict, transport: Transport) -> TransportReceipt:
    try:
        response = transport(wire)
    except OSError:
        return TransportReceipt(http_status=None, delivery="missing", issue="No reliable transport receipt")
    return response if isinstance(response, TransportReceipt) else TransportReceipt(body=response)
