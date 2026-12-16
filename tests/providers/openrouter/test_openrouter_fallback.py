from contextlib import redirect_stdout
from copy import deepcopy
from dataclasses import replace
import io
import json
from unittest.mock import Mock, patch

import httpx
import pyarrow as pa
import pyarrow.parquet as pq

from vectorprobe.providers.openrouter import catalog as gateway_catalog
from vectorprobe.auth.store import CredentialStore
from vectorprobe.execution.campaign import preview
from vectorprobe.cli import main
from vectorprobe.reporting.export_schema import EXPORT_SCHEMA_VERSION
from vectorprobe.reporting.exports import CSV_NULL, export_campaign
from vectorprobe.execution.journal import connect
from vectorprobe.planning.planner import compile_plan
from vectorprobe.accounting.pricing import load_catalog, quote, snapshot
from vectorprobe.evidence.evidence import successful
from vectorprobe.evidence.route_evidence import gateway_mismatches, serving_evidence
from vectorprobe.providers.sdk import collect
from vectorprobe.execution.runner import publish, resume
from vectorprobe.configuration.schema import StudyError
from vectorprobe.configuration.study import load_study
from vectorprobe.accounting.usage import account
from tests.support import BASE, ROW, SECOND, StudyCase
from tests.support.campaigns import Interrupted, TestClock, interrupt, records, silent, unpack_campaign
from tests.support.exports import csv_rows, xlsx_rows
from tests.support.openrouter import ALTERNATE, DEEPSEEK_PRO, ENABLED, MODEL, PREFERRED, ROUTER, STUDY, deepseek_listing, endpoint, receipt
from tests.support.reasoning import study_text


class FallbackTests(StudyCase):
    def test_unpinned_model_selects_the_route_covering_the_scoped_effort(self):
        deepseek_listing(self.path)
        section = f'providers.openrouter.model_settings."{DEEPSEEK_PRO}"'
        cfg = study_text("openrouter", DEEPSEEK_PRO, [False, True],
                         f'[providers.openrouter.generation]\nreasoning_effort="medium"\n'
                         f'[{section}.reasoning_on]\nreasoning_effort="high"\n'
                         f'[{section}.reasoning_off]\nreasoning_effort="none"')
        plan = compile_plan(self.study(cfg))
        for cell in plan.cells:
            self.assertEqual(cell.admission.capability, "supported")
            self.assertEqual(cell.request["route"], "deepseek")
            self.assertEqual(cell.request["reasoning"]["origins"]["reasoning.effort"], "explicit TOML")

    def setUp(self):
        super().setUp()
        self.rows = [endpoint(PREFERRED, "Vendor A"), endpoint(ALTERNATE, "Vendor B", model_alias="example/alternate-build")]
        self.snapshot = {"format": 1, "retrieved_at": "2026-10-01T00:00:00Z", "models": {MODEL: {
            "source": "https://example.org/model/endpoints", "input": ["text"], "output": ["text"], "endpoints": self.rows}}}
        self.save_listing()

    def save_listing(self):
        gateway_catalog.sidecar(self.path).write_text(json.dumps(self.snapshot), encoding="utf-8")

    def test_settings_wire_identity_and_preferred_only_pool(self):
        def cell(config):
            return compile_plan(self.study(config)).cells[0]
        pinned = cell(STUDY)
        self.assertEqual(pinned, cell(STUDY.replace(ROUTER, ROUTER + '\nallow_fallbacks=false')))
        self.assertEqual(pinned, cell(ENABLED + 'allow_fallbacks=false\n'))
        on = cell(ENABLED)
        self.assertEqual(on, cell(STUDY + 'allow_fallbacks=true\n'))
        self.assertNotEqual(pinned.admission.job_id, on.admission.job_id)
        self.assertEqual(pinned.request["wire"]["provider"], {"only": [PREFERRED], "allow_fallbacks": False,
                                                              "require_parameters": True})
        self.assertEqual(on.request["wire"]["provider"], {"only": [PREFERRED, ALTERNATE], "order": [PREFERRED],
                                                          "allow_fallbacks": True, "require_parameters": True})
        for invalid in (STUDY.replace(ROUTER, ROUTER + '\nallow_fallbacks=1'), STUDY + 'allow_fallbacks="yes"',
                        BASE + 'allow_fallbacks=true' + ROW, STUDY + 'quantizations=["fp8"]'):
            with self.assertRaises(StudyError):
                self.study(invalid)
        self.rows.pop()
        self.save_listing()
        self.assertEqual(cell(ENABLED).request["wire"]["provider"]["only"], [PREFERRED])

    def test_mandatory_reasoning_keeps_matching_off_arm_alternates(self):
        for row in self.rows:
            row["reasoning"] = {"mandatory": True, "default_effort": "medium"}
        self.rows.append(endpoint("no-tools", "Text Only", auto_tools=False, reasoning={"mandatory": True}))
        self.save_listing()
        config = ENABLED.replace("web_search=[false]", "web_search=[false,true]\nreasoning=[false]")
        plan = compile_plan(self.study(config))
        self.assertEqual(len(plan.cells), 2)
        for cell in plan.cells:
            req = cell.request
            with self.subTest(search=req["web_search"]):
                self.assertEqual(cell.admission.capability, "unverified")
                self.assertEqual(req["wire"]["reasoning"], {"enabled": False})
                expected = [PREFERRED, ALTERNATE] if req["web_search"] else [PREFERRED, "no-tools", ALTERNATE]
                self.assertEqual(req["wire"]["provider"]["only"], expected)
                self.assertEqual([e["tag"] for e in req["gateway_pool"]], expected)
                decisions = {e["tag"]: e["disposition"] for e in req["gateway_candidates"]}
                self.assertEqual(decisions[PREFERRED], "preferred")
                self.assertEqual(decisions[ALTERNATE],
                                 "alternate (unconfirmed: reasoning off may be rejected on this endpoint)")
                if req["web_search"]:
                    self.assertIn("cannot use automatic OpenRouter web search", decisions["no-tools"])

    def test_cell_qualification_and_quote_report_every_candidate(self):
        self.rows.extend([
            endpoint("vendor-a", "Vendor A"),
            endpoint("short", "Short", max_output=1), endpoint("limit-unknown", "Unlisted", max_output=None),
            endpoint("no-zdr", "Retaining", zdr=False), endpoint("no-tools", "Text Only", auto_tools=False),
            endpoint("no-native", "Hosted", native_web_search=False),
            endpoint("no-temperature", "Limited", parameters=["max_tokens", "tools", "tool_choice"]),
            endpoint("no-off", "Reasoning", reasoning={"mandatory": True, "default_effort": "medium"}),
            endpoint("unknown-effort", "Unknown", reasoning={}),
            endpoint("different-default", "High", reasoning={"mandatory": True, "default_effort": "high"}),
        ])
        self.rows[1]["quantization"] = "fp6"
        self.rows[1]["prices"]["completion"] = "15"
        self.save_listing()
        config = ENABLED.replace('web_search=[false]', 'web_search=[false,true]\nreasoning=[false,true]').replace(
            ROUTER, ROUTER + '\nzdr=true') + '''
[providers.openrouter.generation]
max_output_tokens=32
temperature=0.3
[providers.openrouter.search]
engine="native"
'''
        plan = compile_plan(self.study(config))
        for cell in plan.cells:
            req = cell.request
            pool = set(req["wire"]["provider"]["only"])
            self.assertTrue({PREFERRED, ALTERNATE}.issubset(pool))
            self.assertIn("vendor-a", pool)
            self.assertIn("limit-unknown", pool)
            self.assertEqual(cell.admission.capability, "supported")
            self.assertTrue({"short", "no-zdr", "no-temperature", "unknown-effort"}.isdisjoint(pool))
            self.assertEqual("no-tools" in pool, not req["web_search"])
            self.assertEqual("no-native" in pool, not req["web_search"])
            self.assertEqual("no-off" in pool, cell.admission.coordinate.reasoning_requested)
            self.assertNotIn("different-default", pool)
            self.assertIs(req["wire"]["provider"]["zdr"], True)
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(main(["estimate", str(self.path)]), 0)
        self.assertIn("A fallback can cost more", output.getvalue())
        self.assertNotIn("guardrails", output.getvalue())
        path, = self.root.rglob("*.estimate.summary.json")
        details = json.loads(path.read_bytes())
        self.assertIn("guardrails", details["warnings"][0])
        pool = details["gateway_pools"][0]
        candidates = {item["tag"]: item for item in pool["candidates"]}
        self.assertEqual(candidates[ALTERNATE]["precision"], "fp6")
        self.assertEqual(candidates[ALTERNATE]["precision_source"], "snapshot.quantization")
        self.assertIn("strict ZDR", candidates["no-zdr"]["disposition"])
        self.assertEqual(candidates["limit-unknown"]["disposition"],
                         "alternate (unconfirmed: output or context limit is unverified)")
        alternate = next(e for e in pool["endpoints"] if e["tag"] == ALTERNATE)
        self.assertEqual(alternate["prices"]["completion"], "15")
        self.assertIn("aggregate billing bound", json.dumps(details["pricing"]["selected"]["groups"]))
        self.rows[0]["context"] = 20
        self.save_listing()
        for cell in compile_plan(self.study(config)).cells:
            self.assertEqual(cell.admission.capability, "unverified")
            self.assertEqual(cell.request["wire"]["max_output_tokens"], 32)

    def test_final_route_source_aliases_and_provider_only_comparisons(self):
        req = compile_plan(self.study(ENABLED)).cells[0].request
        for name, differs, precision in (("fallback", True, "fp4"), ("preferred", False, "fp8")):
            body = receipt(name)
            evidence = serving_evidence(req, body)
            self.assertEqual((evidence["granularity"], evidence["served_differs_from_requested"],
                              evidence["served_route_precision"]), ("exact_endpoint", differs, precision))
            self.assertIn("endpoints.available", evidence["tag_source"])
            self.assertEqual(successful("openrouter", body, False, request=req)["status"], "answered")
        for name, differs in (("Vendor A", False), ("Vendor B", True)):
            route = serving_evidence(req, {"provider": name})
            self.assertEqual((route["granularity"], route["served_tag"], route["provider_source"],
                              route["served_differs_from_requested"], route["served_route_precision"]),
                             ("provider_only", None, "$.provider", differs, None))
        self.rows.append(endpoint("vendor-a/region", "Vendor A"))
        self.rows.append(endpoint("vendor-b/region", "Vendor B"))
        self.save_listing()
        req = compile_plan(self.study(ENABLED)).cells[0].request
        alias_only = {"provider": "Vendor B", "model": "example/alternate-build"}
        self.assertFalse(gateway_mismatches(req, alias_only))
        self.assertIsNone(serving_evidence(req, alias_only)["served_tag"])
        for data in ({}, {"provider": "Vendor A"}, {"openrouter_metadata": {"attempts": [{"tag": ALTERNATE}]}},
                     {"error": {"metadata": {"provider_name": "Vendor B", "endpoint_tag": ALTERNATE}}}):
            route = serving_evidence(req, data)
            self.assertIsNone(route["served_differs_from_requested"])
            self.assertIsNone(route["served_route_precision"])
            self.assertIsNone(route["served_tag"])
        body = receipt("fallback")
        for field, wrong in (("model", "example/wrong"), ("endpoint_tag", "outside/fp8"), ("provider", "Vendor A")):
            bad = deepcopy(body)
            bad["openrouter_metadata"]["endpoints"]["available"][1][field] = wrong
            self.assertEqual(successful("openrouter", bad, False, request=req)["status"], "route_mismatch")
        body["endpoint_tag"] = PREFERRED
        self.assertEqual(serving_evidence(req, body)["granularity"], "conflicting")
        self.assertIsNone(serving_evidence(req, body)["served_differs_from_requested"])
        off = compile_plan(self.study(STUDY)).cells[0].request
        self.assertTrue(gateway_mismatches(off, receipt("fallback")))
        route = serving_evidence(req, {"provider": "Vendor B", "quantization": "bf16"})
        self.assertEqual((route["served_route_precision"], route["served_precision_source"]), ("bf16", "$.quantization"))

    def test_receipts_settle_only_the_verified_credit_total(self):
        req = compile_plan(self.study(ENABLED)).cells[0].request
        prices = snapshot(load_catalog(), req)
        body = receipt("fallback")
        outcome = successful("openrouter", body, False, request=req)
        self.assertEqual(account(req, prices, {"body": body}, outcome)[:2], ("settled", "0.0123456789"))
        for change in ({"cost": None}, {"cost": "-1"}, {"is_byok": True}, {"cost_details": {"server_tool_cost": "1"}},
                       {"cost_details": {"server_tool_cost": "invalid"}}):
            modified = body | {"usage": body["usage"] | change}
            state, cost, ledger = account(req, prices, {"body": modified}, outcome)
            self.assertEqual((state, cost, ledger["unbounded_exposure"]), ("unpriced", None, True))
            self.assertIsNone(ledger["calculated_usd"])
        conflicting = {"currency": "USD", "source": "receipt", "amount": "1"}
        self.assertEqual(account(req, prices, {"body": body, "reported_charge": conflicting}, outcome)[0], "unpriced")
        body["openrouter_metadata"]["attempts"][0]["is_byok"] = True
        self.assertEqual(account(req, prices, {"body": body}, outcome)[0], "unpriced")
        error = {"status": "received_error", "billing_evidence": {"kind": "measured_unbilled"}}
        self.assertEqual(account(req, prices, {"body": {"error": {"code": 429}}}, error)[0], "unresolved")
        self.assertIsNone(quote(req, prices, gateway_credits_confirmed=True).bound)

    def test_search_engine_limits_privacy_and_refusal(self):
        config = ENABLED.replace("web_search=[false]", "web_search=[true]").replace(ROUTER, ROUTER + "\nzdr=true")
        search = '\n[providers.openrouter.search]\nengine="exa"\nmax_uses=2\nmax_results=3\nmax_tool_calls=4\n'
        req = compile_plan(self.study(config + search)).cells[0].request
        self.assertEqual(req["wire"]["max_tool_calls"], 4)
        body = receipt("fallback")
        for selected in ({"zdr": False}, {"provider": "Vendor A"}):
            bad = deepcopy(body)
            bad["openrouter_metadata"]["endpoints"]["available"][1].update(selected)
            self.assertTrue(gateway_mismatches(req, bad))
        bad = body | {"output": [{"type": "openrouter:web_search", "action": {"engine": "native"}}]}
        self.assertIn("returned search engine native", gateway_mismatches(req, bad))
        body["output"] = [{"type": "message", "content": [{"type": "refusal", "refusal": "Cannot answer."}]}]
        self.assertEqual(successful("openrouter", body, True, request=req)["status"], "refused")
        blocked = compile_plan(self.study(config + search.replace('"exa"', '"native"'))).cells[0]
        self.assertTrue(blocked.dispatchable)
        self.assertIn("cannot enforce", blocked.request["capability_reason"])

    def test_error_hop_stays_unserved_and_resend_keeps_the_pool_and_original_debt(self):
        plan = compile_plan(self.study(ENABLED))
        directory = plan.study.output / plan.run_id
        clock = TestClock()
        failure = {"error": {"code": 429, "message": "Rate limited", "metadata": {
            "provider_name": "Vendor B", "endpoint_tag": ALTERNATE, "limit_source": "upstream_provider_shared_pool",
            "is_byok": False}}}
        first = {"receipt": "received_error", "http_status": 429, "raw_response": failure}
        second = {"receipt": "received", "http_status": 200, "raw_response": receipt("preferred")}
        dispatch = Mock(side_effect=[first, second])
        with patch.object(CredentialStore, "read", return_value={"openrouter": "fixture"}):
            self.assertEqual(publish(plan, Mock(), silent, dispatch=dispatch, clock=clock), {"received_error": 1})
            original, = records(directory, "attempts.jsonl")
            self.assertEqual(original["outcome"]["retry_policy"]["decision"], "unbounded prior exposure")
            self.assertEqual(original["outcome"]["error_class"], "transient")
            self.assertIsNone(original["served_differs_from_requested"])
            self.assertEqual(original["gateway_route"]["granularity"], "unreported")
            self.assertEqual(original["gateway_route"]["reported_provider"], "Vendor B")
            self.assertIsNone(original["gateway_route"]["served_provider"])
            self.assertIsNone(original["gateway_route"]["served_tag"])
            self.assertEqual(original["gateway_route"]["attempt_evidence"][0]["endpoint_tag"], ALTERNATE)
            self.rows.pop()
            self.save_listing()
            self.assertEqual(resume(self.path, Mock(), silent, dispatch=dispatch, clock=clock)[1], {"received_error": 1})
            clock.t += 10
            self.assertEqual(resume(self.path, Mock(), silent, resend=True, dispatch=dispatch, clock=clock)[1], {"answered": 1})
        self.assertEqual([call.args[0]["wire"]["provider"]["only"] for call in dispatch.call_args_list],
                         [[PREFERRED, ALTERNATE], [PREFERRED, ALTERNATE]])
        old, new = records(directory, "attempts.jsonl")
        self.assertEqual((old, new["resend_of_attempt_id"]), (original, original["attempt_id"]))
        row, = records(directory)
        self.assertEqual((row["attempt_id"], row["served_differs_from_requested"]), (new["attempt_id"], False))
        self.assertIsNone(row["outstanding_exposure"][0]["upper_usd"])

    def test_capped_call_stays_pending_without_an_attempt(self):
        plan = compile_plan(self.study(ENABLED + '\n[budget]\nmax_usd="500"\n'))
        dispatch = Mock(side_effect=AssertionError)
        with patch.object(CredentialStore, "read", return_value={"openrouter": "fixture"}):
            self.assertEqual(publish(plan, dispatch, silent, dispatch=dispatch), {"pending": 1})
        dispatch.assert_not_called()
        with connect(plan.study.output / plan.run_id, readonly=True) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM exposures").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM attempts").fetchone()[0], 0)

    def test_request_identity_growth_and_replay_use_the_admitted_pool(self):
        plan = compile_plan(self.study(ENABLED))
        with patch.object(CredentialStore, "read", return_value={"openrouter": "fixture"}), self.assertRaises(Interrupted):
            publish(plan, Mock(), silent, fault=interrupt("after_admission"))
        self.snapshot["retrieved_at"] = "2026-11-01T00:00:00Z"
        self.rows.reverse()
        self.save_listing()
        grown = preview(compile_plan(self.study(ENABLED + SECOND)))
        self.assertEqual((grown.comparison.matched, len(grown.additions)), (1, 1))
        self.assertEqual(grown.cells[0], plan.cells[0])
        self.rows.pop(0)
        self.save_listing()
        for config in (STUDY, ENABLED):
            with self.assertRaisesRegex(StudyError, "changed overlapping cell.*new run.key"):
                preview(compile_plan(self.study(config)))
        observed = []
        def dispatch(req, credential, *, timeout):
            observed.append(req["wire"]["provider"]["only"])
            return {"receipt": "received", "http_status": 200, "raw_response": receipt("fallback")}
        with patch.object(CredentialStore, "read", return_value={"openrouter": "fixture"}):
            self.assertEqual(resume(self.path, Mock(), silent, dispatch=dispatch)[1], {"answered": 1})
        self.assertEqual(observed, [[PREFERRED, ALTERNATE]])

    def test_disjoint_fallback_growth_versions_a_historical_export_and_keeps_joins(self):
        locator, directory = unpack_campaign("gateway-ledger", self.root / "historical")
        prior = records(locator.parent / "expected")
        old = load_study(locator)
        addition = self.study(ENABLED)
        study = replace(addition, id=old.id, key=old.key, output=old.output,
                        queries=(replace(addition.queries[0], id="another-query"),))
        plan = compile_plan(study)
        with patch.object(CredentialStore, "read", return_value={"openrouter": "fixture"}), self.assertRaises(Interrupted):
            publish(plan, Mock(side_effect=AssertionError), silent, fault=interrupt("after_admission"))
        path = self.root / "grown.parquet"
        export_campaign(directory, path)
        rows = pq.read_table(path).to_pylist()
        self.assertEqual([row["schema_version"] for row in rows], [5] * (len(prior) + 1))
        self.assertEqual([row["attempt_id"] for row in rows[:-1]], [row["attempt_id"] for row in prior])
        self.assertIsNone(rows[-1]["served_differs_from_requested"])
        sources = pq.read_table(self.root / "grown.sources.parquet").to_pylist()
        self.assertTrue(sources)
        self.assertTrue(all(any((s["job_id"], s["attempt_id"]) == (r["job_id"], r["attempt_id"])
                                for r in prior) for s in sources))

    def test_sdk_dispatch_and_export_the_same_selected_attempt_in_every_format(self):
        plan = compile_plan(self.study(ENABLED + SECOND + ROW.replace('"q1"', '"q3"')))
        directory = plan.study.output / plan.run_id
        unreported = receipt("preferred")
        del unreported["openrouter_metadata"]
        bodies = iter([receipt("fallback"), receipt("preferred"), unreported])
        calls = []
        class LocalResponse(httpx.BaseTransport):
            def handle_request(self, request):
                calls.append(json.loads(request.content))
                if request.headers.get("x-openrouter-metadata") != "enabled":
                    raise AssertionError("Expected serving metadata")
                return httpx.Response(200, json=next(bodies))

        def dispatch(req, credential, *, timeout):
            return collect(req, credential.value, timeout, LocalResponse())
        with patch.object(CredentialStore, "read", return_value={"openrouter": "fixture"}):
            self.assertEqual(publish(plan, Mock(side_effect=AssertionError), silent, dispatch=dispatch), {"answered": 3})
        self.assertEqual(calls, [c.request["wire"] for c in plan.cells])
        results, attempts = records(directory), records(directory, "attempts.jsonl")
        self.assertEqual([row["attempt_id"] for row in results], [row["attempt_id"] for row in attempts])
        self.assertEqual([row["cost_usd"] for row in results], ["0.0123456789", "0.000001", "0.000001"])
        for ext in ("csv", "xlsx", "parquet"):
            export_campaign(directory, self.root / ("cells." + ext))
        table = pq.read_table(self.root / "cells.parquet")
        self.assertEqual(table.schema.field("served_differs_from_requested").type, pa.bool_())
        self.assertTrue(table.schema.field("served_differs_from_requested").nullable)
        for rows in (results, attempts, table.to_pylist(), xlsx_rows(self.root / "cells.xlsx"),
                     csv_rows(self.root / "cells.csv")):
            for index, row in enumerate(rows):
                flag = row["served_differs_from_requested"]
                if isinstance(flag, str):
                    flag = None if flag == CSV_NULL else json.loads(flag)
                self.assertIs(flag, [True, False, None][index])
                precision = row["served_route_precision"]
                self.assertEqual(None if precision == CSV_NULL else precision, ["fp4", "fp8", None][index])
                self.assertEqual(row["attempt_id"], attempts[index]["attempt_id"])
        self.assertEqual(table.column("schema_version").to_pylist(), [EXPORT_SCHEMA_VERSION] * 3)
        self.assertEqual(table.column("listed_route_precision").to_pylist(), ["fp8", "fp8", "fp8"])
        source, = pq.read_table(self.root / "cells.sources.parquet").to_pylist()
        for field in ("run_id", "job_id", "attempt_id"):
            self.assertEqual(source[field], results[0][field])
