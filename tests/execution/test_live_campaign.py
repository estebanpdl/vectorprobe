from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from unittest.mock import Mock, patch

import httpx2

from vectorprobe.execution.adapter import fake_transport
from vectorprobe.auth.schema import Credential
from vectorprobe.auth.store import CredentialStore
from vectorprobe.cli import main
from vectorprobe.execution.journal import connect
from vectorprobe.providers.sdk import collect
from vectorprobe.execution.runner import publish
from vectorprobe.planning.planner import compile_plan
from vectorprobe.accounting.pricing import load_catalog
from tests.support import BASE, PROVIDER_KEY_VARIABLES, ROW, StudyCase, forbid_provider_key_reads
from tests.support.campaigns import Interrupted, interrupt, records, silent
from tests.support.providers import BODIES
from tests.support.studies import LIVE, PAIRED


class LiveCampaignTests(StudyCase):
    def setUp(self):
        super().setUp()
        self.output = io.StringIO()
        self.key = Credential("store", "fixture-only-secret")
        self.resolver = self.enterContext(patch.object(CredentialStore, "read", return_value={
            p: self.key.value for p in BODIES}))
        self.worker = self.enterContext(patch("vectorprobe.providers.direct.subprocess.run",
                                              side_effect=AssertionError("unmocked adapter dispatch")))

    def cli(self, command, dispatch, *args):
        with redirect_stdout(self.output), redirect_stderr(io.StringIO()):
            return main([command, str(self.path), *args], dispatch=dispatch)

    def test_six_sdk_exchanges_preflight_and_provenance_on_rebuild(self):
        plan = compile_plan(self.study(LIVE))
        directory = plan.study.output / plan.run_id
        sent = []
        def dispatch(req, credential, *, timeout):
            self.assertIn("6 calls · direct", self.output.getvalue())
            self.assertIn("3 calls with no fixed ceiling", self.output.getvalue())
            def http(request):
                raw = json.loads(request.read())
                with connect(directory, readonly=True) as db:
                    row = db.execute("""SELECT a.state,e.price_snapshot FROM attempts a JOIN exposures e
                                        USING(attempt_id) JOIN jobs j USING(job_id) WHERE j.job_id=?""",
                                     (next(c.admission.job_id for c in plan.cells if c.request == req),)).fetchone()
                    self.assertEqual((row["state"], json.loads(row["price_snapshot"])["version"]),
                                     ("dispatched", load_catalog()["version"]))
                self.assertEqual(raw, req["wire"])
                sent.append(req["provider"])
                return httpx2.Response(200, json=BODIES[req["provider"]], headers={"x-request-id": "exchange-1"})
            # Exercise the production HTTP transport branch with its network operation replaced.
            class InterceptedHTTP(httpx2.BaseTransport):
                def handle_request(self, request):
                    return http(request)
            return collect(req, credential.value, timeout, InterceptedHTTP())
        self.assertEqual(self.cli("run", dispatch), 0)
        self.assertCountEqual(sent, ["openai", "anthropic", "gemini"] * 2)
        before = records(directory)
        snapshot = json.loads((directory / "study.snapshot.json").read_text("utf-8"))
        self.assertEqual(snapshot["transport_mode"], "direct")
        for row in before:
            self.assertEqual((row["transport_mode"], row["search"]["scope"], row["raw_format"]),
                             ("direct", "direct", "http_json"))
            self.assertEqual(row["raw_request"], row["effective_request"]["wire"])
            self.assertEqual(row["request_id"], "exchange-1")
            self.assertEqual(row["token_counts"]["total"], 13)
            self.assertTrue(row["sdk_version"])
        (directory / "results.jsonl").unlink()
        self.resolver.reset_mock()
        self.assertEqual(self.cli("resume", Mock(side_effect=AssertionError)), 0)
        self.resolver.assert_not_called()
        self.assertEqual(records(directory), before)
        self.assertNotIn(self.key.value, (directory / "attempts.jsonl").read_text("utf-8"))

    def test_durable_pre_send_and_post_send_failures_have_distinct_exposure(self):
        config = BASE.replace("providers.openai", "providers.gemini").replace("gpt-6-luna", "gemini-4-argon")
        config += ROW + '\n[run]\ntransport="direct"\nweb_search=[false,true]\n'
        config += '[operations]\nrequest_timeout_seconds=2228524\nmax_attempts=1\n'
        self.write(config)
        def dispatch(req, credential, *, timeout):
            class Boundary(httpx2.BaseTransport):
                def handle_request(self, http_req):
                    if req["web_search"]:
                        http_req.extensions["trace"]("connection.connect_tcp.failed", {})
                        raise OverflowError("deadline out of range")
                    raise httpx2.ReadTimeout("read interrupted")
            return collect(req, credential.value, timeout, Boundary())
        self.assertEqual(self.cli("run", dispatch), 1)
        directory = next(self.root.rglob("results.jsonl")).parent
        rows = {r["search_requested"]: r for r in records(directory)}
        unsent, missing = rows[True], rows[False]
        self.assertEqual((unsent["status"], unsent["cost_usd"], unsent["outstanding_exposure"]),
                         ("unsent", "0", []))
        self.assertEqual((unsent["error_code"], unsent["error_message"]), ("OverflowError", "deadline out of range"))
        self.assertEqual((missing["status"], missing["cost_usd"], missing["error_code"]),
                         ("outcome_unknown", None, "ReadTimeout"))
        self.assertEqual(len(missing["outstanding_exposure"]), 1)
        for row in rows.values():
            self.assertEqual(row["request_timeout"]["transport_seconds"], 2_147_483)
            self.assertEqual(row["request_timeout"]["seconds"], 2_228_524)
            self.assertEqual(row["attempt_count"], 1)
            self.assertIn("message", row["sdk_error"])

    def test_capped_matrix_sends_four_new_cells_and_cap_removal_sends_zero_until_resume(self):
        cfg = LIVE.replace("gemini-3.5-flash-lite", "gemini-2.5-flash-lite") + '[budget]\nmax_usd="4"\n'
        self.write(cfg)
        calls = []
        def dispatch(req, credential, *, timeout):
            calls.append((req["provider"], req["web_search"]))
            body = BODIES[req["provider"]]
            if req["provider"] == "anthropic":
                body = body | {"usage": body["usage"] | {"server_tool_use": {"web_search_requests": 0}}}
            return collect(req, credential.value, timeout, httpx2.MockTransport(lambda _: httpx2.Response(200, json=body)))
        self.assertEqual(self.cli("run", dispatch), 1)
        self.assertCountEqual(calls, [("openai", False), ("anthropic", False), ("anthropic", True), ("gemini", False)])
        self.assertIn("Cap stop", self.output.getvalue())
        path, = self.root.rglob("run.summary.json")
        self.assertEqual(len(json.loads(path.read_text("utf-8"))["results"]["stops"]), 2)
        self.resolver.assert_called_once()
        self.write(cfg.replace('"4"', '"unlimited"'))
        self.assertEqual(self.cli("run", dispatch), 1)
        self.assertEqual(len(calls), 4)
        self.assertEqual(self.cli("resume", dispatch), 0)
        self.assertCountEqual(calls[4:], [("gemini", True), ("openai", True)])
        directory = next(self.root.rglob("results.jsonl")).parent
        for row in records(directory):
            self.assertEqual((row["transport_mode"], row["search"]["scope"]), ("fake", "offline"))
            self.assertEqual((row["cost_kind"], row["cost_usd"], row["outstanding_exposure"]), ("fixture", "0", []))
        self.assertEqual(self.cli("resume", Mock(side_effect=AssertionError)), 0)
        self.assertEqual(len(calls), 6)

    def test_saved_fixture_cannot_be_promoted_and_never_resolves_credentials(self):
        fixture = compile_plan(self.study(PAIRED))
        with self.assertRaises(Interrupted):
            publish(fixture, fake_transport, silent, fault=interrupt("after_prepared"))
        directory = fixture.study.output / fixture.run_id
        self.write(LIVE)
        never = Mock(side_effect=AssertionError)
        self.assertEqual(self.cli("run", never), 2)
        self.assertEqual(self.cli("resume", never), 0)
        self.resolver.assert_not_called()
        never.assert_not_called()
        rows = records(directory)
        (directory / "attempts.jsonl").unlink()
        self.assertEqual(self.cli("resume", never), 0)
        self.assertEqual(rows, records(directory))
        for row in rows + records(directory, "attempts.jsonl"):
            self.assertEqual((row["transport_mode"], row["search"]["scope"]), ("fake", "offline"))

    def test_mismatch_at_sdk_boundary_is_proven_unsent(self):
        req = compile_plan(self.study(LIVE)).cells[0].request
        raw = req | {"wire": req["wire"] | {"input": "different"}}
        sent = Mock(side_effect=AssertionError)
        report = collect(raw, self.key.value, 10, httpx2.MockTransport(sent))
        self.assertEqual((report["receipt"], report["dispatched"], report["cost_usd"]), ("unsent", False, "0"))
        self.assertIn("saved wire", report["raw_issue"])
        sent.assert_not_called()


class StorePreflightTests(StudyCase):
    def test_direct_run_and_resume_require_all_selected_keys_before_dispatch(self):
        plan = compile_plan(self.study(LIVE))
        directory = plan.study.output / plan.run_id
        ambient = dict.fromkeys(PROVIDER_KEY_VARIABLES, "ignored")
        self.enterContext(patch.dict(os.environ, ambient | {"VECTORPROBE_HOME": str(self.root / "private-store")}))
        child = self.enterContext(patch("vectorprobe.providers.direct.subprocess.run", side_effect=AssertionError))
        store = CredentialStore()
        never = Mock(side_effect=AssertionError)

        def refused(command, provider):
            err = io.StringIO()
            with redirect_stdout(io.StringIO()), redirect_stderr(err), forbid_provider_key_reads():
                self.assertEqual(main([command, str(self.path)], dispatch=never), 2)
            self.assertIn(f"vectorprobe auth set {provider}", err.getvalue())
            with connect(directory, readonly=True) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM attempts").fetchone()[0], 0)
                self.assertEqual(db.execute("SELECT count(*) FROM exposures").fetchone()[0], 0)

        refused("run", "openai")
        for provider in ("openai", "anthropic"):
            store.update(provider, "stored-" + provider)
        refused("run", "gemini")
        store.update("gemini", "stored-gemini")
        with self.assertRaises(Interrupted):
            publish(plan, fake_transport, silent, fault=interrupt("after_admission"), dispatch=never)
        store.update("gemini", None)
        refused("resume", "gemini")
        never.assert_not_called()
        store.update("gemini", "stored-gemini")

        sent = []
        def dispatch(req, credential, *, timeout):
            provider = req["provider"]
            self.assertEqual((credential.source, credential.value), ("store", "stored-" + provider))
            sent.append(provider)
            return {"receipt": "received", "http_status": 200, "raw_response": BODIES[provider],
                    "transport_mode": "fake"}

        with redirect_stdout(io.StringIO()), forbid_provider_key_reads():
            self.assertEqual(main(["resume", str(self.path)], dispatch=dispatch), 0)
        self.assertCountEqual(sent, ["openai", "anthropic", "gemini"] * 2)
        child.assert_not_called()

    def test_standalone_campaign_transport_uses_its_store_before_constructing_a_client(self):
        from vectorprobe.providers.campaign_transport import direct_transport
        req = compile_plan(self.study(LIVE)).cells[0].request
        store = CredentialStore()
        ambient = dict.fromkeys(PROVIDER_KEY_VARIABLES, "unused-ambient-key")
        with (patch.dict(os.environ, ambient | {"VECTORPROBE_HOME": str(self.root / "store")}),
              forbid_provider_key_reads()):
            send = Mock(return_value={"receipt": "received", "http_status": 200})
            with self.assertRaisesRegex(ValueError, "vectorprobe auth set openai"):
                direct_transport(req, 10, send)
            send.assert_not_called()
            store.update("openai", "store-fixture")
            direct_transport(req, 10, send)(req["wire"])
            self.assertEqual(send.call_args.args[1], Credential("store", "store-fixture"))
