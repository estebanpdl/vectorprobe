"""Capture one HTTP JSON exchange at the installed SDK transport boundary."""

from datetime import datetime, timezone
import json
import re
from time import monotonic

import httpx
import httpx2


class Exchange(httpx2.BaseTransport):
    def __init__(self, endpoint, transport, expected_wire=None):
        self.endpoint = endpoint
        self.transport = transport
        self.expected_wire = expected_wire
        self.dispatched = False
        self.request = None
        self.status = None
        self.response = None
        self.raw_issue = None
        self.text_excerpt = None
        self.request_id = None
        self.retry_after = None
        self.latency = None
        self.started_at = None
        self.ended_at = None
        self.unsent_reason = None

    def handle_request(self, request):
        if self.request is not None or request.method != "POST" or str(request.url) != self.endpoint:
            raise ValueError("Unexpected SDK operation")
        self.request = json.loads(request.read())
        if self.expected_wire is not None and self.request != self.expected_wire:
            self.raw_issue = "SDK serialization differs from the saved wire"
            raise ValueError(self.raw_issue)
        started = monotonic()
        self.started_at = datetime.now(timezone.utc).isoformat()
        previous_trace = request.extensions.get("trace")

        def trace(event, info):
            # These phases precede the first HTTP write on this single direct connection.
            if event in ("connection.connect_tcp.failed", "connection.start_tls.failed"):
                self.dispatched = False
                self.raw_issue = "connection failed before sending the HTTP request"
            if previous_trace is not None:
                previous_trace(event, info)

        request.extensions["trace"] = trace
        # Without phase evidence a transport failure may have occurred after sending.
        self.dispatched = True
        try:
            response = self.transport.handle_request(request)
            self.status = response.status_code
            self.region = response.headers.get("x-served-region")
            self.upstream = response.headers.get("x-openrouter-provider") if self.endpoint.startswith("https://openrouter.ai/") else None
            self.request_id = next((response.headers[h] for h in
                                    ("x-request-id", "request-id", "x-goog-request-id")
                                    if h in response.headers), None)
            self.retry_after = response.headers.get("retry-after")
            try:
                response.read()
                self.response = response.json()
                # The receipt stream is strict JSON. Exclude nonfinite extensions.
                json.dumps(self.response, allow_nan=False)
            except (ValueError, UnicodeError, RecursionError):
                self.response = None
                self.raw_issue = "body is unavailable as valid JSON"
                if response.headers.get("content-type", "").split(";")[0].lower() == "text/plain":
                    # A short plain diagnostic can survive JSON failure. Never
                    # copy an unparsed header block, URL, HTML or object literal.
                    if len(response.content) <= 512 and re.fullmatch(rb"[\w .,!?()'-]+", response.content):
                        self.text_excerpt = response.content.decode("ascii")
            except Exception:
                self.raw_issue = "response body read was interrupted"
                response.close()
                raise
            return response
        except (httpx2.PoolTimeout, httpx2.ConnectTimeout, httpx2.ConnectError,
                httpx.PoolTimeout, httpx.ConnectTimeout, httpx.ConnectError):
            # A single direct transport failed before an HTTP request could be sent.
            if self.status is None:
                self.dispatched = False
                self.unsent_reason = "connection was not established"
            raise
        finally:
            self.latency = monotonic() - started
            self.ended_at = datetime.now(timezone.utc).isoformat()

    def close(self):
        self.transport.close()
