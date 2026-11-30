import contextlib
import io
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, mock

from tests.network_guard import sitecustomize
import httpx2
from tools.smoke_probe import MODELS, OUTPUT_LIMIT, PROMPT, smoke
from vectorprobe.auth import protection
from vectorprobe.auth.schema import AuthError
from vectorprobe.auth.store import CredentialStore
from vectorprobe.providers.sdk import collect
from tests.support import PROVIDER_KEY_VARIABLES, forbid_provider_key_reads
from tests.support.providers import BODIES


class SmokeTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.dest = self.root / "private-receipts"
        self.env = self.enterContext(mock.patch.dict(os.environ, {"VECTORPROBE_HOME": str(self.root / "store")}))
        for name in PROVIDER_KEY_VARIABLES:
            self.env.pop(name, None)
        self.store = CredentialStore()
        for provider, _ in MODELS:
            self.store.update(provider, "offline-sentinel-" + provider)
        self.out = self.enterContext(contextlib.redirect_stdout(io.StringIO()))

    def test_three_sdk_posts_and_private_sanitized_receipts(self):
        sends = []
        requests = []
        citation = {"token": "source-id", "text": "Basic income", "url": "https://example.org/?sig=ref"}
        def dispatch(req, key):
            provider = req["provider"]
            self.assertEqual((key.source, key.value), ("store", "offline-sentinel-" + provider))
            requests.append(req)
            def reply(wire):
                sends.append((provider, wire))
                return httpx2.Response(200, json=BODIES[provider] | {"echo": "offline-sentinel-gemini",
                                                                    "citation": citation})
            return collect(req, key.value, 12, httpx2.MockTransport(reply))
        self.assertEqual(smoke(self.dest, dispatch=dispatch), 0)
        self.assertEqual(len(sends), 3)
        self.assertEqual([(r["provider"], r["model"]) for r in requests], list(MODELS))
        self.assertTrue(all(r["prompt"] == PROMPT and r["system_prompt"] is None and r["web_search"] is False
                            and r["generation"] == {"max_output_tokens": OUTPUT_LIMIT} for r in requests))
        path = self.dest / "receipts.jsonl"
        protection.check_private(path)
        protection.check_private(self.dest, directory=True)
        stored = path.read_text("utf-8")
        self.assertNotIn("offline-sentinel-", stored + self.out.getvalue())
        rows = [json.loads(line) for line in stored.splitlines()]
        self.assertEqual(len(rows), 3)
        self.assertTrue(all(row["status"] == "answered" and row["raw_response"]["echo"] == "[REDACTED]" for row in rows))
        self.assertEqual([row["raw_response"]["citation"] for row in rows], [citation] * len(rows))
        with self.assertRaises(ValueError):
            smoke(self.dest, dispatch=dispatch)
        self.assertEqual(len(sends), 3)

    def test_unknown_stops_after_one_and_is_retained(self):
        def timeout(req):
            raise httpx2.ReadTimeout("synthetic timeout", request=req)
        def dispatch(req, key):
            return collect(req, key.value, 12, httpx2.MockTransport(timeout))
        with mock.patch(__name__ + ".collect", wraps=collect) as calls:
            self.assertEqual(smoke(self.dest, dispatch=dispatch), 1)
            calls.assert_called_once()
        self.assertEqual(json.loads((self.dest / "receipts.jsonl").read_text("utf-8"))["status"], "outcome_unknown")

    def test_invalid_destination_or_missing_key_prevents_all_calls(self):
        from vectorprobe.providers.direct import dispatch_once
        dispatch = mock.create_autospec(dispatch_once)
        for dest in (Path("relative"), Path(__file__).resolve().parents[1] / "invalid-probe-output", self.root):
            with self.assertRaises(ValueError):
                smoke(dest, dispatch=dispatch)
        self.store.update("gemini", None)
        with (mock.patch.dict(os.environ, dict.fromkeys(PROVIDER_KEY_VARIABLES, "ignored-environment-value")),
              forbid_provider_key_reads(), self.assertRaisesRegex(AuthError, "vectorprobe auth set gemini")):
            smoke(self.dest, dispatch=dispatch)
        self.assertFalse(self.dest.exists())
        dispatch.assert_not_called()
