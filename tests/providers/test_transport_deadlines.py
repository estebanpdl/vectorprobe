from contextvars import copy_context
from dataclasses import asdict
from http.server import BaseHTTPRequestHandler
import json
import socket
from socketserver import TCPServer
import subprocess
import sys
from threading import Thread
from unittest import TestCase
from unittest.mock import Mock, patch

import httpx
import httpx2

from vectorprobe.execution.attempts import normalize
from vectorprobe.auth.schema import Credential
from vectorprobe.providers.campaign_transport import direct_transport
from vectorprobe.providers.direct import dispatch_once
from vectorprobe.providers.sdk import collect
from vectorprobe.planning.request_policy import MAX_TRANSPORT_SECONDS, WORKER_GRACE
from vectorprobe.accounting.usage import account
from tests.network_guard.sitecustomize import loopback_tcp
from tests.support.providers import BODIES, KEY, http_body, request, rpc_channel, target, xai_body


LONG_DEADLINE = 2_228_524


class TransportDeadlineTests(TestCase):
    def test_all_sdks_receive_a_bounded_timeout(self):
        for provider in (*BODIES, "mistral", "openrouter", "xai"):
            with self.subTest(provider=provider):
                req = request(provider) if provider in BODIES else target(provider)
                if provider == "xai":
                    channel, rpc = rpc_channel(xai_body())
                    receipt = collect(req, KEY, LONG_DEADLINE, channel)
                    rpc.with_call.assert_called_once()
                    effective = rpc.with_call.call_args.kwargs["timeout"]
                else:
                    lib = httpx2 if provider in BODIES else httpx
                    body = BODIES[provider] if provider in BODIES else http_body(provider)
                    send = Mock(return_value=lib.Response(200, json=body))
                    receipt = collect(req, KEY, LONG_DEADLINE, lib.MockTransport(send))
                    send.assert_called_once()
                    effective = send.call_args.args[0].extensions["timeout"]["read"]
                self.assertEqual(receipt["status"], "answered")
                self.assertEqual(effective, MAX_TRANSPORT_SECONDS)
                policy = receipt["request_timeout"]
                self.assertEqual((policy["seconds"], policy["transport_seconds"], policy["worker_seconds"]),
                                 (LONG_DEADLINE, effective, effective + WORKER_GRACE))

    def test_worker_cutoff_includes_grace_even_for_extreme_saved_seconds(self):
        with patch("vectorprobe.providers.direct.subprocess.run", side_effect=subprocess.TimeoutExpired("worker", 1)) as child:
            result = dispatch_once(request("gemini"), Credential("store", KEY), timeout=10**15)
        self.assertEqual(child.call_args.kwargs["timeout"], MAX_TRANSPORT_SECONDS + WORKER_GRACE)
        self.assertEqual(result["request_timeout"]["seconds"], 10**15)
        self.assertEqual(result["status"], "outcome_unknown")

    def test_gemini_long_deadline_reaches_a_real_loopback_socket_once(self):
        bodies = []

        class Echo(BaseHTTPRequestHandler):
            def do_POST(self):
                bodies.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                reply = json.dumps(BODIES["gemini"]).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(reply)))
                self.end_headers()
                self.wfile.write(reply)

            def log_message(self, *args):
                pass

        with loopback_tcp(), TCPServer(("127.0.0.1", 0), Echo) as server:
            url = f"http://127.0.0.1:{server.server_address[1]}/"
            class LocalHTTP(httpx2.HTTPTransport):
                def handle_request(self, req):
                    local = httpx2.Request("POST", url, content=req.content, extensions=req.extensions)
                    return super().handle_request(local)

            class UnclampedHTTP(LocalHTTP):
                def handle_request(self, req):
                    req.extensions["timeout"] = dict.fromkeys(req.extensions["timeout"], LONG_DEADLINE)
                    return super().handle_request(req)

            if sys.platform == "win32":
                # create_connection does not close its socket on OverflowError.
                with socket.socket() as probe, patch.object(socket, "socket", return_value=probe):
                    old = collect(request("gemini", web_search=True), KEY, LONG_DEADLINE,
                                  UnclampedHTTP(retries=0, trust_env=False))
                self.assertEqual((old["error_code"], old["status"], old["cost_usd"]),
                                 ("OverflowError", "unsent", "0"))
                self.assertFalse(old["dispatched"])
            thread = Thread(target=copy_context().run, args=(server.serve_forever, 0.02))
            thread.start()
            try:
                receipt = collect(request("gemini", web_search=True), KEY, LONG_DEADLINE,
                                  LocalHTTP(retries=0, trust_env=False))
            finally:
                server.shutdown()
                thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(receipt["status"], "answered", receipt.get("sdk_error"))
        self.assertEqual(bodies, [receipt["raw_request"]])
        self.assertEqual(receipt["request_timeout"]["transport_seconds"], MAX_TRANSPORT_SECONDS)

    def test_sdk_failure_before_transport_is_uncharged_and_retains_a_redacted_cause(self):
        def failure(*args):
            try:
                raise OverflowError(f"deadline overflow {KEY}")
            except OverflowError as exc:
                raise RuntimeError("SDK rejected the call") from exc

        for provider in (*BODIES, "mistral", "openrouter", "xai"):
            with self.subTest(provider=provider):
                req = request(provider) if provider in BODIES else target(provider)
                path = ("vectorprobe.providers.xai_rpc.RpcExchange.sample" if provider == "xai"
                        else "vectorprobe.providers.sdk._send")
                with patch(path, side_effect=failure):
                    def dispatch(saved, credential, *, timeout):
                        return collect(saved, credential.value, timeout, Mock())
                    call = direct_transport(req, LONG_DEADLINE, dispatch, credential=Credential("store", KEY))
                    record = asdict(call(req.get("wire")))
                outcome = normalize(None, record)
                self.assertFalse(record["sdk_receipt"]["dispatched"])
                self.assertEqual(record["sdk_receipt"]["sdk_error"]["type"], "RuntimeError")
                self.assertEqual(outcome["error_code"], "OverflowError")
                self.assertEqual(outcome["error_message"], "deadline overflow [REDACTED]")
                self.assertEqual((outcome["status"], outcome["safe_to_retry"]), ("unsent", False))
                self.assertNotIn(KEY, json.dumps(record))
                state, cost, detail = account(req, {}, record, outcome)
                self.assertEqual((state, cost, detail["known_subtotal_usd"], detail["unbounded_exposure"]),
                                 ("uncharged", "0", "0", False))

    def test_only_connection_phase_evidence_proves_an_overflow_was_unsent(self):
        def during(event):
            def fail(req):
                req.extensions["trace"](event, {})
                raise OverflowError("timeout out of range")
            return httpx2.MockTransport(fail)

        for event, expected in (("connection.connect_tcp.failed", "unsent"),
                                ("connection.start_tls.failed", "unsent"),
                                ("http11.receive_response_headers.failed", "outcome_unknown")):
            with self.subTest(event=event):
                report = collect(request("gemini"), KEY, 10, during(event))
                self.assertEqual((report["status"], report["error_code"]), (expected, "OverflowError"))
                self.assertEqual(report["cost_usd"], "0" if expected == "unsent" else None)
                self.assertFalse(report["safe_to_retry"])
