"""A Responses-shaped offline adapter with one injectable transport call per cell."""

from dataclasses import dataclass
from typing import Callable


@dataclass(frozen=True)
class TransportReceipt:
    """Evidence observed at the transport boundary, independent of response parsing."""

    body: object = None
    http_status: int | None = 200
    delivery: str = "received"
    retry_after: str | float | None = None
    billing_evidence: dict | None = None
    issue: str | None = None
    error_class: str | None = None


Transport = Callable[[dict], dict | TransportReceipt]


def fake_transport(request: dict) -> dict:
    return {
        "object": "response",
        "status": "completed",
        "model": request["model"],
        "output": [{"type": "message", "role": "assistant", "content": [
            {"type": "output_text", "text": "Offline fixture response.", "annotations": []},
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


def extract(response: dict, search_requested: bool) -> Outcome:
    if not isinstance(response, dict):
        return Outcome("parse_error", "unknown", error_message="expected a response object")
    error = response.get("error")
    if error is not None or response.get("status") == "failed":
        error = error if isinstance(error, dict) else {}
        return Outcome("received_error", "unknown", error_code=error.get("code"), error_message=error.get("message"))
    output = response.get("output")
    if not isinstance(output, list):
        return Outcome("parse_error", "unknown", error_message="missing response output array")
    observed = "unknown" if search_requested else "not_used"
    answers = []
    refusals = []
    for item in output:
        if not isinstance(item, dict):
            return Outcome("parse_error", observed, error_message="invalid response output item")
        if item.get("type") == "web_search_call":
            if item.get("status") == "failed":
                observed = "failed"
            elif item.get("status") == "completed" and observed != "failed":
                observed = "used"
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
