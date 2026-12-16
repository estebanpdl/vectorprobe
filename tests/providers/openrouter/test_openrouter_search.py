from contextlib import redirect_stdout
from dataclasses import replace
from decimal import Decimal
import csv
import io
import json
from unittest.mock import Mock, patch

import httpx

from vectorprobe.providers.openrouter import catalog as gateway_catalog
from vectorprobe.cli import main
from vectorprobe.reporting.exports import export_campaign
from vectorprobe.providers.openrouter.search import FIELDS, TOOL, wire_fields
from vectorprobe.planning.planner import compile_plan
from vectorprobe.accounting.pricing import load_catalog, quote, snapshot
from vectorprobe.providers.capabilities import assess
from vectorprobe.evidence.evidence import successful
from vectorprobe.providers.requests import fixture_wire
from vectorprobe.evidence.route_evidence import gateway_mismatches
from vectorprobe.providers.sdk import collect
from vectorprobe.execution.runner import publish, resume
from vectorprobe.configuration.schema import StudyError
from vectorprobe.configuration.settings import search_settings
from vectorprobe.accounting.usage import account
from tests.support import ROW, StudyCase, forbid_provider_key_reads
from tests.support.campaigns import Interrupted, image, interrupt, silent
from tests.support.openrouter import MODEL, public_listing
from tests.support.providers import KEYS, http_body


CFG = f'''schema_version=1
[study]
id="gateway-search"
languages=["en"]
[output]
directory="observations"
[run]
web_search=[false,true]
[providers.openrouter]
models=["{MODEL}"]
zdr=true
''' + ROW

LIMITS = {"engine": "exa", "mode": "deep", "max_uses": 2, "max_results": 15, "max_tool_calls": 3}
HISTORICAL = {"engine": "exa", "mode": "fast", "max_uses": 1, "max_results": 1, "max_tool_calls": 1}


class GatewaySearchTests(StudyCase):
    def refresh(self, *, native=False):
        listings = public_listing()
        for row in listings[f"{gateway_catalog.ROOT}/models/{MODEL}/endpoints"]["endpoints"]:
            row["native_tools"] = {TOOL: {"type": "web_search"}} if native else {}
            row["pricing"]["web_search"] = "0.013"
        gateway_catalog.refresh(self.path, [MODEL], fetch=listings.__getitem__)

    def test_sdk_serialization_and_returned_engine(self):
        self.refresh(native=True)
        plan = compile_plan(self.study(CFG))
        base = next(c.request for c in plan.cells if c.request["web_search"])
        for options in ({}, {"engine": "native"}, LIMITS):
            with self.subTest(options=options):
                req = base | {"search_options": options}
                req["wire"] = fixture_wire(req)
                body = http_body("openrouter", True, model=MODEL, upstream=req["route"])
                body["output"][0]["action"]["engine"] = options.get("engine", "parallel")
                send = Mock(return_value=httpx.Response(200, json=body))
                receipt = collect(req, KEYS["openrouter"], 2, httpx.MockTransport(send))
                wire = json.loads(send.call_args.args[0].content)
                params = {k: v for k, v in options.items() if k != "max_tool_calls"}
                self.assertEqual(wire["tools"], [{"type": TOOL, **({"parameters": params} if params else {})}])
                self.assertEqual(wire.get("max_tool_calls"), options.get("max_tool_calls"))
                self.assertEqual(receipt["status"], "answered")
                self.assertEqual(receipt["search"]["settings"], {k: options.get(k, "provider default") for k in FIELDS})
                if options:
                    body["output"][0]["action"]["engine"] = "parallel"
                    self.assertIn("returned search engine parallel", gateway_mismatches(req, body))
        unsupported = base["gateway_endpoint"] | {"native_web_search": False}
        self.assertEqual(assess(base | {"search_options": {"engine": "native"}, "gateway_endpoint": unsupported})[0],
                         "unverified")
        prior = {k: v for k, v in base["gateway_endpoint"].items() if k != "native_web_search"}
        possible = "openai/gpt-5"
        unknown = base | {"model": possible, "gateway_endpoint": prior | {"model": possible},
                          "search_options": {"engine": "native"}}
        self.assertEqual(assess(unknown)[0], "unverified")

    def test_validation_overrides_and_native_endpoint_selection(self):
        self.refresh(native=True)
        config = CFG + f'\n[providers.openrouter.search]\nmax_uses=2\n[providers.openrouter.model_settings."{MODEL}".search]\nengine="native"\n'
        study = self.study(config)
        enabled = next(c.request for c in compile_plan(study).cells if c.request["web_search"])
        self.assertEqual(enabled["wire"]["tools"][0]["parameters"], {"engine": "native", "max_uses": 2})
        prices = snapshot(load_catalog(), enabled)
        self.assertEqual(quote(enabled, prices).expected_tool_usd, Decimal("0.013"))
        self.assertIsNone(quote(enabled, prices, gateway_credits_confirmed=True).bound)
        self.refresh(native=False)
        cell = next(c for c in compile_plan(study).cells if c.request["web_search"])
        self.assertEqual(cell.admission.capability, "unverified")
        self.assertIn("does not support native", cell.request["capability_reason"])
        self.assertEqual(cell.request["wire"]["tools"][0]["parameters"]["engine"], "native")
        for options in ({"engine": "other"}, {"mode": "unknown"}, {"max_results": 26},
                        {"max_uses": False}, {"max_tool_calls": 31}, {"engine": "native", "mode": "fast"}):
            with self.subTest(options=options), self.assertRaises(StudyError):
                search_settings(options, "openrouter", "search")

    def test_mode_and_result_prices_and_enforced_bounds(self):
        self.refresh()
        req = next(c.request for c in compile_plan(self.study(CFG)).cells if c.request["web_search"])
        entry = snapshot(load_catalog(), req)
        entry["entry"]["usd_per_million"]["cached"] = "0"
        q = quote(req, entry, gateway_credits_confirmed=True)
        self.assertEqual((q.expected_tool_usd, q.expected_searches, q.assumed_search_engine), (Decimal("0.035"), 5, "exa"))
        self.assertIn("search has no enforced invocation limit", q.limits)
        for options, rate, bounded in ((LIMITS, "0.017", True),
                                       (LIMITS | {"max_results": 25, "mode": "deep-reasoning"}, "0.030", True),
                                       ({"engine": "exa", "max_uses": 2}, "0.007", False),
                                       ({"engine": "exa", "max_results": 10, "max_tool_calls": 2}, "0.007", False)):
            with self.subTest(options=options):
                new = req | {"wire": req["wire"] | wire_fields(options), "search_options": options}
                q = quote(new, entry, gateway_credits_confirmed=True)
                self.assertEqual(q.expected_searches, 2)
                self.assertEqual(q.expected_tool_usd, Decimal(rate) * 2)
                self.assertEqual(q.bound is not None, bounded)
                self.assertIsNone(quote(new, entry).bound)
        req = req | {"wire": req["wire"] | wire_fields(LIMITS)}
        body = http_body("openrouter", True, model=MODEL, upstream=req["route"])
        outcome = successful("openrouter", body, True, request=req)
        state, _, details = account(req, entry, {"body": body}, outcome)
        self.assertEqual(state, "unpriced")
        self.assertEqual(Decimal(details["components_usd"]["search"]), Decimal("0.012"))
        self.assertIn("number of billable extra search results", details["missing"])

    def test_estimate_without_a_cap_and_with_a_cap(self):
        self.refresh()
        for capped in (False, True):
            with self.subTest(capped=capped):
                config = CFG.replace("web_search=[false,true]", 'web_search=[true]\ntransport="direct"')
                self.write(config + ('\n[budget]\nmax_usd="50"\n' if capped else ""))
                output = io.StringIO()
                with redirect_stdout(output), forbid_provider_key_reads():
                    self.assertEqual(main(["estimate", str(self.path)]), 0)
                self.assertIn("1 call with no fixed ceiling", output.getvalue())
                self.assertEqual("Cannot reserve 1 of 1 call" in output.getvalue(), capped)

    def test_saved_one_result_journal_remains_readable_and_refuses_dispatch(self):
        self.refresh()
        study = self.study(CFG.replace("web_search=[false,true]", "web_search=[true]"))
        legacy_fields = wire_fields(HISTORICAL)
        send = Mock(side_effect=AssertionError("unexpected dispatch"))
        with patch("vectorprobe.providers.openrouter.search.wire_fields", return_value=legacy_fields):
            old = compile_plan(study)
            with self.assertRaises(Interrupted):
                publish(old, send, silent, fault=interrupt("after_admission"))
        directory = study.output / old.run_id
        before = image(directory)
        restored = compile_plan(study)
        self.assertEqual(restored.cells[0].request["wire"], old.cells[0].request["wire"])
        self.assertEqual(restored.cells[0].admission, old.cells[0].admission)
        path = self.root / "legacy.csv"
        export_campaign(directory, path)
        with path.open(encoding="utf-8-sig", newline="") as stream:
            row, = csv.DictReader(stream)
        self.assertEqual(json.loads(row["openrouter_search_settings"]), HISTORICAL)
        self.assertEqual(image(directory), before)
        with self.assertRaisesRegex(StudyError, "Saved wire serialization changed"):
            resume(directory, send, silent)
        send.assert_not_called()
        new = compile_plan(replace(study, key="new-defaults"))
        self.assertNotEqual(new.cells[0].admission.request_digest, old.cells[0].admission.request_digest)
        self.assertEqual(new.cells[0].request["wire"]["tools"], [{"type": TOOL}])
