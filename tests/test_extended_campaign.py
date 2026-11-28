from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from decimal import Decimal
import io
import json
import os
from unittest.mock import Mock, patch

import httpx
from google.protobuf.json_format import MessageToDict
from vectorprobe import planner
from vectorprobe.adapter import fake_transport
from vectorprobe.auth.store import CredentialStore
from vectorprobe.campaign import preview
from vectorprobe.cli import main
from vectorprobe.journal import connect
from vectorprobe.pricing import load_catalog, quote, snapshot, token_rate
from vectorprobe.providers.evidence import successful
from vectorprobe.providers.route_evidence import reported_charge
from vectorprobe.providers.sdk import collect
from vectorprobe.reconcile import reconcile
from vectorprobe.runner import publish, resume
from vectorprobe.schema import StudyError
from vectorprobe.usage import account
from .support import PROVIDER_KEY_VARIABLES, ROW, StudyCase, forbid_provider_key_reads
from .test_campaign import Interrupted, interrupt, records, silent
from .test_extended_providers import KEYS, MODELS, http_body, rpc_channel, target, xai_body


MATRIX = '''schema_version=1
[study]
id="route-pair"
languages=["en"]
[output]
directory="observations"
[defaults.generation]
max_output_tokens=48
[run]
web_search=[false,true]
transport="direct"
[operations]
max_attempts=1
max_in_flight=1
[providers.xai]
models=["grok-4.3"]
[providers.xai.generation]
reasoning_effort="none"
[providers.mistral]
models=["mistral-small-2603"]
[providers.openrouter]
models=["mistralai/mistral-small-2603"]
[providers.openrouter.model_settings."mistralai/mistral-small-2603"]
route="mistral/zdr"
''' + ROW


def direct_fixture(req, credential, *, timeout):
    provider = req["provider"]
    if credential.value != KEYS[provider] or credential.source != "store":
        raise AssertionError("Credential did not come from the store")
    if provider == "xai":
        body = xai_body()
        if not req["web_search"]:
            del body.usage.server_side_tools_used[:]
            del body.citations[:]
            del body.outputs[0].message.citations[:]
        channel, rpc = rpc_channel(body)
        channel.__enter__.return_value = channel
        with patch("grpc.secure_channel", return_value=channel):
            receipt = collect(req, credential.value, timeout)
        if rpc.with_call.call_count != 1 or rpc.with_call.call_args.kwargs["metadata"] != (("authorization", "Bearer " + KEYS[provider]),):
            raise AssertionError("Unexpected chat RPC")
        return receipt
    class LocalBoundary(httpx.BaseTransport):
        def handle_request(self, call):
            if call.headers["authorization"] != "Bearer " + KEYS[provider]:
                raise AssertionError("Unexpected HTTP credential")
            return httpx.Response(200, json=http_body(provider, req["web_search"]))
    return collect(req, credential.value, timeout, LocalBoundary())


class ExtendedCampaignTests(StudyCase):
    def test_store_preflight_refuses_before_any_send_then_uses_all_three_store_keys(self):
        self.write(MATRIX)
        with (patch.dict(os.environ, dict.fromkeys(PROVIDER_KEY_VARIABLES, "ambient-only")),
              patch.object(CredentialStore, "read", return_value={}) as store, forbid_provider_key_reads(),
              redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as diagnostics):
            dispatch = Mock(side_effect=direct_fixture)
            for provider in MODELS:
                store.return_value = {p: key for p, key in KEYS.items() if p != provider}
                diagnostics.seek(0)
                diagnostics.truncate()
                self.assertEqual(main(["run", str(self.path)], dispatch=dispatch), 2)
                self.assertIn(provider, diagnostics.getvalue())
            dispatch.assert_not_called()
            store.return_value = KEYS
            self.assertEqual(main(["run", str(self.path)], dispatch=dispatch), 0)
            self.assertEqual(dispatch.call_count, 6)
            directory = planner.compile_plan(self.study(MATRIX)).study.output
            folder, = directory.iterdir()
            rows = records(folder)
            self.assertEqual({r["raw_format"] for r in rows}, {"protobuf_json", "http_json"})
            gateway = next(r for r in rows if r["provider"] == "openrouter")
            self.assertEqual((gateway["route_evidence"], gateway["served_region"]), ("provider_only", "eu"))
            self.assertEqual(main(["resume", str(self.path)], dispatch=dispatch), 0)
            self.assertEqual(dispatch.call_count, 6)
            self.assertEqual(records(folder), rows)
            for key in (*KEYS.values(), "ambient-only"):
                self.assertNotIn(key, (folder / "attempts.jsonl").read_text("utf-8"))

    def test_old_pinned_catalog_then_one_upgrade_and_one_resume(self):
        legacy = load_catalog()
        legacy["entries"] = [e for e in legacy["entries"] if e["provider"] not in MODELS]
        legacy["version"] = "prior-rates"
        path = self.root / "catalog.json"
        path.write_text(json.dumps(legacy), "utf-8")
        config = MATRIX + '\n[budget]\nmax_usd="4"\nprice_catalog="catalog.json"\n'
        never = Mock(side_effect=AssertionError("unexpected dispatch"))
        with patch.object(planner, "assess", return_value=("unverified", "No offline mapping for this provider")):
            old = planner.compile_plan(self.study(config))
            self.assertEqual(publish(old, never, silent), {"unverified": 6})
        directory = old.study.output / old.run_id
        ids = [r["job_id"] for r in records(directory)]
        new = planner.compile_plan(self.study(config.replace('price_catalog="catalog.json"', '')))
        self.assertEqual(len(preview(new).upgrades), 6)
        with self.assertRaisesRegex(StudyError, "Pinned catalog"):
            publish(new, never, silent)
        self.assertEqual([r["active_revision"] for r in records(directory)], [1]*6)
        path.write_text(json.dumps(load_catalog()), "utf-8")
        upgraded = planner.compile_plan(self.study(config))
        self.assertEqual(publish(upgraded, never, silent), {"pending": 6})
        self.assertEqual(len(preview(upgraded).upgrades), 0)
        direct = Mock(side_effect=direct_fixture)
        with patch.object(CredentialStore, "read", return_value=KEYS):
            self.assertEqual(resume(directory, never, silent, dispatch=direct)[1], {"answered": 2, "pending": 4})
            resume(directory, never, silent, dispatch=direct)
        self.assertEqual(direct.call_count, 2)
        final = records(directory)
        self.assertEqual([r["job_id"] for r in final], ids)
        with connect(directory, readonly=True) as db:
            versions = [json.loads(r[0])["policy"]["budget"]["catalog"]["version"] for r in
                        db.execute("SELECT manifest FROM revisions ORDER BY revision")]
        self.assertEqual(versions, ["prior-rates", load_catalog()["version"]])
        never.assert_not_called()

    def test_gateway_rejection_keeps_reported_upstream_and_charge(self):
        study = self.study(MATRIX)
        plan = planner.compile_plan(replace(study, targets=(study.targets[-1],), search=(True,)))
        error = {"error": {"code": 503, "message": "Upstream unavailable", "metadata": {
            "provider_name": "alternate", "usage": {"cost": 0.007, "is_byok": False,
                                                    "cost_details": {"server_tool_cost": 0.007}}}}}
        def failed(req, credential, *, timeout):
            class LocalBoundary(httpx.BaseTransport):
                def handle_request(self, call):
                    return httpx.Response(503, json=error)
            return collect(req, credential.value, timeout, LocalBoundary())
        never = Mock(side_effect=AssertionError("unexpected dispatch"))
        with patch.object(CredentialStore, "read", return_value=KEYS):
            send = Mock(side_effect=failed)
            self.assertEqual(publish(plan, never, silent, dispatch=send), {"received_error": 1})
            directory = study.output / plan.run_id
            resume(directory, never, silent, dispatch=never)
        send.assert_called_once()
        never.assert_not_called()
        row, = records(directory)
        self.assertEqual((row["returned_upstream"], row["route_evidence"], Decimal(row["cost_usd"])),
                         ("alternate", "mismatch", Decimal("0.007")))
        self.assertEqual(row["raw_response"], error)
        with connect(directory) as db, db:
            db.execute("""UPDATE exposures SET accounting=json_set(accounting,
                          '$.known_subtotal_usd','0','$.unbounded_exposure',json('true'))""")
        self.assertEqual(reconcile(directory)[1], 1)
        rebuilt, = records(directory)
        self.assertEqual(rebuilt["status"], "received_error")
        self.assertEqual(rebuilt["accounting"]["known_subtotal_usd"], rebuilt["cost_usd"])
        self.assertIs(rebuilt["accounting"]["unbounded_exposure"], False)
        self.assertEqual(rebuilt["gateway_route"]["reported_provider"], "alternate")
        self.assertEqual(reconcile(directory)[1], 0)

    def test_rebuild_and_reconcile_grpc_receipt_without_resend(self):
        study = self.study(MATRIX)
        plan = planner.compile_plan(replace(study, targets=(study.targets[0],), search=(True,)))
        directory = study.output / plan.run_id
        direct = Mock(side_effect=direct_fixture)
        never = Mock(side_effect=AssertionError)
        with patch.object(CredentialStore, "read", return_value=KEYS):
            with self.assertRaises(Interrupted):
                publish(plan, never, silent, dispatch=direct, fault=interrupt("after_receipt"))
            resume(directory, never, silent, dispatch=never)
        direct.assert_called_once()
        with connect(directory) as db, db:
            row = db.execute("SELECT attempt_id,outcome,observation FROM attempts").fetchone()
            previous = json.loads(row["outcome"])
            previous.update(observed="unknown", search_evidence={"observed": "unknown", "signals": [], "occurrences": []})
            db.execute("UPDATE attempts SET outcome=?", (json.dumps(previous),))
        self.assertEqual(reconcile(directory)[1], 1)
        attempt, = records(directory, "attempts.jsonl")
        self.assertEqual((attempt["attempt_id"], attempt["grpc_status"], attempt["http_status"], attempt["search"]["observed"]),
                         (row["attempt_id"], "OK", None, "used"))
        self.assertEqual(attempt["accounting"]["reconciliation_history"][0]["previous"]["observed"], "unknown")
        files = [(directory / name) for name in ("results.jsonl", "attempts.jsonl")]
        original = [f.read_bytes() for f in files]
        self.assertEqual(reconcile(directory)[1], 0)
        self.assertEqual([f.read_bytes() for f in files], original)
        with connect(directory, readonly=True) as db:
            self.assertEqual(db.execute("SELECT observation FROM attempts").fetchone()[0], row["observation"])
        never.assert_not_called()

    def test_explicit_resend_keeps_the_first_grpc_reservation(self):
        study = self.study(MATRIX)
        plan = planner.compile_plan(replace(study, targets=(study.targets[0],), search=(False,)))
        never = Mock(side_effect=AssertionError)
        lost = {"receipt": "missing", "transport_mode": "direct", "grpc_status": "UNAVAILABLE",
                "raw_format": "grpc_status_json", "raw_issue": "no remote receipt"}
        direct = Mock(side_effect=lambda req, key, timeout: lost if direct.call_count == 1 else direct_fixture(req, key, timeout=timeout))
        directory = study.output / plan.run_id
        with patch.object(CredentialStore, "read", return_value=KEYS):
            self.assertEqual(publish(plan, never, silent, dispatch=direct), {"outcome_unknown": 1})
            resume(directory, never, silent, dispatch=never)
            self.assertEqual(resume(directory, never, silent, resend=True, dispatch=direct)[1], {"answered": 1})
        a, b = records(directory, "attempts.jsonl")
        self.assertEqual((a["exposure"], b["exposure"], b["resend_of_attempt_id"]), ("unresolved","settled",a["attempt_id"]))
        self.assertGreater(Decimal(a["reservation_usd"]), 0)
        self.assertEqual(direct.call_count, 2)
        never.assert_not_called()

    def test_cost_units_missing_counters_partial_failure_and_bounds(self):
        catalog = load_catalog()
        for p in MODELS:
            req = target(p, True)
            prices = snapshot(catalog, req)
            body = MessageToDict(xai_body(), preserving_proto_field_name=True) if p == "xai" else http_body(p)
            charge = reported_charge(p, body)
            for key in ("cost_in_usd_ticks", "server_side_tools_used", "server_tool_use_details", "connectors", "cost"):
                body["usage"].pop(key, None)
            outcome = successful(p, body, True, request=req)
            state, amount, partial = account(req, prices, {"body": body}, outcome)
            self.assertIsNone(partial["counts"]["search"])
            self.assertIsNone(amount)
            self.assertIsNone(quote(req, prices).bound)
            if charge:
                self.assertEqual(account(req, prices, {"body": body, "reported_charge": charge}, outcome)[:2],
                                 ("settled", charge["amount"]))
        x = target("xai")
        self.assertIsNone(quote(x, snapshot(catalog, x)).bound)
        x = target("xai", generation={"max_output_tokens": 43, "reasoning_effort": "none"})
        rates = snapshot(catalog, x)["entry"]
        self.assertEqual([token_rate(rates, "output", n) for n in (199999, 200000)], [Decimal("2.50"), Decimal("5")])
        self.assertEqual(quote(x, snapshot(catalog, x)).bound, Decimal("2.500215"))
        gateway = target("openrouter", True)
        self.assertIsNone(snapshot(catalog, gateway | {"route": "mistral/eu"})["entry"])
        usage = {"cost": 0, "is_byok": False, "cost_details": {"server_tool_cost": 0.007}}
        failed = {"error": {"code": 503, "metadata": {"usage": usage}}}
        self.assertIsNone(reported_charge("openrouter", failed, failed=True, search=True))
        state, cost, info = account(gateway, snapshot(catalog,gateway), {"body": failed}, {"status": "received_error"})
        self.assertEqual((state, cost, Decimal(info["known_subtotal_usd"])), ("unresolved", None, Decimal("0.007")))
        body = http_body("openrouter", False)
        body["usage"].pop("is_byok")
        state, cost, info = account(gateway, snapshot(catalog, gateway), {"body": body}, {"status": "answered"})
        self.assertEqual((state, cost, info["unbounded_exposure"]), ("unpriced", None, True))
        body = http_body("openrouter", True)
        body["usage"]["is_byok"] = True
        outcome = successful("openrouter", body, True, request=gateway)
        state, cost, info = account(gateway, snapshot(catalog, gateway), {"body": body}, outcome)
        self.assertIn("search price", info["missing"])
        self.assertEqual((state, cost, Decimal(info["known_subtotal_usd"])), ("unpriced", None, Decimal(0)))
        body["output"][0]["action"]["engine"] = "exa"
        outcome = successful("openrouter", body, True, request=gateway)
        state, cost, info = account(gateway, snapshot(catalog, gateway), {"body": body}, outcome)
        self.assertEqual((state, cost, Decimal(info["known_subtotal_usd"])), ("unpriced", None, Decimal("0.007")))
        body["usage"].update(cost=0, is_byok=False)
        self.assertIsNone(reported_charge("openrouter", body, search=True))
        for provider in MODELS:
            req = target(provider)
            _, _, info = account(req, snapshot(catalog, req), {"body": {"id": "incomplete"}}, {"status": "parse_error"})
            self.assertIsNone(info["counts"]["search"])
        details = successful("mistral", {"outputs": [{"type": "message.output", "content": "Oak"}]}, False)
        req = target("mistral")
        body = {"usage": {"prompt_tokens": 188, "completion_tokens": 55, "total_tokens": 7355,
                          "connector_tokens": 7112, "connectors": {"web_search": 1}}}
        state, cost, info = account(req, snapshot(catalog, req), {"body": body}, details)
        self.assertEqual((state, cost, info["counts"]["output"]), ("unpriced", None, 55))
        self.assertGreater(Decimal(info["components_usd"]["input_lower_bound"]), 0)
