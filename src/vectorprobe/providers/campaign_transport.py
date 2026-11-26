"""Adapt a direct SDK exchange to the durable campaign receipt boundary."""

from ..adapter import TransportReceipt
from ..auth.commands import required_credentials
from .direct import dispatch_once
from ..request_policy import WORKER_GRACE


def direct_transport(request, timeout, dispatch=None, *, credential=None):
    if credential is None:
        provider = request["provider"]
        credential = required_credentials([provider])[provider]
    send = dispatch or dispatch_once

    def call(wire):
        report = send(request | {"wire": wire}, credential, timeout=timeout)
        delivery = report["receipt"]
        metadata = {key: report[key] for key in ("transport_mode", "sdk", "sdk_version", "adapter", "raw_format",
                                                  "raw_request", "raw_issue", "raw_text_excerpt", "request_id",
                                                  "endpoint", "started_at", "ended_at", "returned_upstream",
                                                  "served_region") if key in report}
        metadata["request_timeout"] = request.get("request_timeout") or {
            "seconds": timeout, "worker_seconds": timeout + WORKER_GRACE, "basis": {"origin": "saved operations"},
            "transport": "unary-grpc" if request["provider"] == "xai" else "non-streaming-http"}
        return TransportReceipt(body=report.get("raw_response"), http_status=report.get("http_status"),
                                delivery="received" if delivery == "received_error" else delivery,
                                retry_after=report.get("retry_after"), billing_evidence=report.get("billing_evidence"),
                                issue=report.get("raw_issue"), error_class=report.get("error_class"),
                                reported_charge=report.get("reported_charge"), sdk_receipt=metadata,
                                grpc_status=report.get("grpc_status"))
    return call
