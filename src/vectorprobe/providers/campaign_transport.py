"""Adapt a direct SDK exchange to the durable campaign receipt boundary."""

from ..adapter import TransportReceipt
from ..auth.commands import resolve
from ..auth.schema import AuthError
from .direct import dispatch_once


def direct_transport(request, timeout, dispatch=None):
    credential = resolve(request["provider"])
    if credential.value is None:
        raise AuthError(f"Missing {request['provider']} credential. Configure it and resume the campaign.")
    send = dispatch or dispatch_once

    def call(wire):
        report = send(request | {"wire": wire}, credential, timeout=timeout)
        delivery = report["receipt"]
        metadata = {key: report[key] for key in ("transport_mode", "sdk", "sdk_version", "adapter", "raw_format",
                                                  "raw_request", "raw_issue", "raw_text_excerpt", "request_id",
                                                  "endpoint", "started_at", "ended_at") if key in report}
        return TransportReceipt(body=report.get("raw_response"), http_status=report.get("http_status"),
                                delivery="received" if delivery == "received_error" else delivery,
                                retry_after=report.get("retry_after"), billing_evidence=report.get("billing_evidence"),
                                issue=report.get("raw_issue"), error_class=report.get("error_class"),
                                reported_charge=report.get("reported_charge"), sdk_receipt=metadata)
    return call
