from dataclasses import replace
from decimal import Decimal
import json
from unittest.mock import Mock, patch

import httpx

from vectorprobe.execution.campaign import preview
from vectorprobe.planning.planner import compile_plan
from vectorprobe.accounting.pricing import BUILTIN, load_catalog, quote, snapshot
from vectorprobe.providers.capabilities import assess
from vectorprobe.providers.requests import prepare
from vectorprobe.providers.sdk import collect
from vectorprobe.execution.runner import publish
from vectorprobe.configuration.schema import StudyError
from tests.support import StudyCase
from tests.support.campaigns import records, silent
from tests.support.openrouter import BEAM, NEBIUS, SKY
from tests.support.providers import KEYS, MODELS, http_body, target
from tests.support.studies import MATRIX


PREVIOUS_CATALOG = BUILTIN.with_name("prices-2026-11-26.2.json")


class BeamTests(StudyCase):
    def test_responses_sdk_serializes_both_pinned_requests(self):
        controls = {"max_output_tokens": 48, "temperature": 0.2, "top_p": 0.9}
        for search in (False, True):
            with self.subTest(search=search):
                req = target("openrouter", search, model=BEAM, route=NEBIUS,
                             generation=controls | {"reasoning_effort": "max"}, gateway_zdr=True,
                             search_options={"engine": "exa"} if search else {})
                body = http_body("openrouter", search, model=BEAM, upstream=NEBIUS)
                send = Mock(return_value=httpx.Response(200, json=body))
                receipt = collect(req, KEYS["openrouter"], 2, httpx.MockTransport(send))
                send.assert_called_once()
                posted = send.call_args.args[0]
                self.assertEqual((posted.method, str(posted.url)), ("POST", "https://openrouter.ai/api/v1/responses"))
                wire = json.loads(posted.content)
                self.assertEqual(wire, req["wire"])
                self.assertEqual({k: wire[k] for k in controls}, controls)
                self.assertEqual(wire["reasoning"], {"effort": "max"})
                self.assertEqual(wire["model"], BEAM)
                self.assertEqual(wire["provider"], {"only": [NEBIUS], "require_parameters": True,
                                                    "allow_fallbacks": False, "zdr": True})
                self.assertEqual(wire["plugins"], [{"id": "web", "enabled": False}])
                self.assertIs(wire["store"], False)
                self.assertEqual((receipt["status"], receipt["returned_upstream"]), ("answered", NEBIUS))
                self.assertEqual(receipt["search"]["sent"], search)
                if search:
                    self.assertEqual(wire["tools"], [{"type": "openrouter:web_search", "parameters": {"engine": "exa"}}])
                    self.assertEqual(wire["tool_choice"], "auto")
                    self.assertNotIn("max_tool_calls", wire)
                    self.assertEqual((receipt["search"]["version"], receipt["search"]["observed"]), ("exa", "used"))
                else:
                    self.assertTrue({"tools", "tool_choice", "max_tool_calls"}.isdisjoint(wire))

    def test_unqualified_model_route_engine_and_controls_refuse_dispatch(self):
        req = target("openrouter", True, model=BEAM, route=NEBIUS)
        for changes, outcome in (
            ({"route": "nebius/absent"}, "unsupported"),
            ({"route": "mistral/zdr"}, "unsupported"), ({"model": MODELS["openrouter"]}, "unsupported"),
            ({"model": "reflection/unlisted"}, "unsupported"),
            ({"search_options": {"engine": "auto"}}, "unsupported"),
            ({"generation": {"unknown_control": "high"}}, "unverified"),
        ):
            with self.subTest(changes=changes):
                self.assertEqual(assess(req | changes)[0], outcome)
                with self.assertRaises(StudyError):
                    prepare(req | changes)

    def test_exported_gateway_evidence_distinguishes_the_endpoint_from_the_vendor(self):
        config = MATRIX.replace(MODELS["openrouter"], BEAM).replace("mistral/zdr", NEBIUS)
        config += '\n[providers.openrouter.search]\nengine="exa"\n'
        study = self.study(config)
        cases = {
            "exact": (NEBIUS, "exact_endpoint"), "vendor": ("Nebius", "provider_only"),
            "missing": (None, "unreported"), "variant": ("nebius/bf16", "mismatch"),
            "other": ("CoreWeave", "mismatch"), "fallback": (NEBIUS, "mismatch"),
            "engine": (NEBIUS, "mismatch"), "model": (NEBIUS, "mismatch"),
        }
        queries = tuple(replace(study.queries[0], id=case, text=case) for case in cases)
        plan = compile_plan(replace(study, transport="fake", targets=(study.targets[-1],), queries=queries, search=(True,)))

        def respond(wire):
            case = wire["input"]
            upstream, _ = cases[case]
            body = http_body("openrouter", True, model=BEAM, upstream=upstream)
            if upstream is None:
                del body["openrouter_metadata"]
            if case == "fallback":
                body["openrouter_metadata"]["strategy"] = "fallback"
            if case == "engine":
                body["output"][0]["action"]["engine"] = "parallel"
            if case == "model":
                body["model"] = "reflection/other"
            return body

        transport = Mock(side_effect=respond)
        self.assertEqual(publish(plan, transport, silent), {"answered": 3, "route_mismatch": 5})
        self.assertEqual(transport.call_count, len(cases))
        for row in records(plan.study.output / plan.run_id):
            case = row["query_id"]
            with self.subTest(case=case):
                self.assertEqual((row["returned_upstream"], row["route_evidence"]), cases[case])
                self.assertEqual(row["answer"], "Oak")
                self.assertEqual(row["returned_model"], row["raw_response"]["model"])

    def test_output_control_respects_the_endpoint_limit(self):
        req = target("openrouter", model=BEAM, route=NEBIUS)
        maximum = snapshot(load_catalog(), req)["entry"]["output_limit"]
        at_limit = req | {"generation": {"max_output_tokens": maximum}}
        self.assertEqual(prepare(at_limit)[1]["max_output_tokens"], maximum)
        above_limit = req | {"generation": {"max_output_tokens": maximum + 1}}
        self.assertEqual(assess(above_limit)[0], "unsupported")
        with self.assertRaisesRegex(StudyError, str(maximum)):
            prepare(above_limit)

    def test_beam_prices_only_the_qualified_endpoint(self):
        current = load_catalog()
        previous = load_catalog(PREVIOUS_CATALOG)
        self.assertEqual(previous["version"], "2026-11-26.2")
        self.assertNotEqual(current["version"], previous["version"])
        for search, expected in ((False, "0.00006275"), (True, "0.0416805")):
            req = target("openrouter", search, model=BEAM, route=NEBIUS, prompt=SKY, system_prompt=None,
                         generation={"max_output_tokens": 48})
            prices = snapshot(current, req)
            self.assertEqual(prices["version"], current["version"])
            entry = prices["entry"]
            self.assertEqual(entry["usd_per_million"], {"input": "0.25", "cached": "0.05", "output": "1.00"})
            self.assertEqual((entry["input_limit"], entry["output_limit"]), (1048576, 131072))
            self.assertEqual(quote(req, prices).subtotal, Decimal(expected))
            self.assertIsNone(quote(req, prices).bound)
            self.assertIsNone(snapshot(previous, req)["entry"])
            self.assertIsNone(snapshot(current, req | {"route": "coreweave/nvfp4"})["entry"])
        archived = load_catalog(BUILTIN.with_name("prices-2026-11-27.1.json"))
        for entry in previous["entries"]:
            self.assertIn(entry, archived["entries"])
            if entry["provider"] != "openrouter":
                self.assertIn(entry, current["entries"])

    def test_earlier_implicit_beam_zdr_retains_the_original_requests(self):
        config = MATRIX.replace(MODELS["openrouter"], BEAM).replace("mistral/zdr", NEBIUS).replace('transport="direct"', 'transport="fake"')
        original = self.study(config.replace("[providers.openrouter]", "[providers.openrouter]\nzdr=true"))
        first = compile_plan(replace(original, targets=(original.targets[-1],)))
        legacy = []
        for cell in first.cells:
            request = {k: v for k, v in cell.request.items() if k not in {"gateway_endpoint", "gateway_zdr"}}
            legacy.append(replace(cell, request=request))
        old = replace(first, cells=tuple(legacy))
        publish(old, Mock(side_effect=lambda wire: http_body("openrouter", "tools" in wire, model=BEAM, upstream=NEBIUS)), silent)
        current = self.study(config)
        proposed = compile_plan(replace(current, targets=(current.targets[-1],)))
        self.assertEqual(preview(proposed).comparison.matched, 2)
        for prior, next_cell in zip(old.cells, proposed.cells, strict=True):
            self.assertEqual(prior.admission, next_cell.admission)
            self.assertEqual(prior.request["wire"], next_cell.request["wire"])

    def test_existing_mistral_pair_keeps_its_identities_and_saved_catalog(self):
        config = MATRIX.replace('transport="direct"', 'transport="fake"')
        previous = self.study(config + f'\n[budget]\nprice_catalog="{PREVIOUS_CATALOG.as_posix()}"\n')
        old_tool = {"type": "openrouter:web_search", "parameters": {
            "engine": "exa", "mode": "fast", "max_uses": 1, "max_results": 1}}
        with patch("vectorprobe.providers.openrouter.search.wire_fields", return_value={
                "tools": [old_tool], "tool_choice": "auto", "max_tool_calls": 1}):
            old = compile_plan(replace(previous, targets=(previous.targets[-1],)))
            publish(old, Mock(side_effect=lambda wire: http_body("openrouter", "tools" in wire)), silent)
        current = self.study(config)
        plan = compile_plan(replace(current, targets=(current.targets[-1],)))
        comparison = preview(plan)
        self.assertEqual(comparison.budget["catalog"], load_catalog(PREVIOUS_CATALOG))
        self.assertFalse(comparison.upgrades)
        expected = {
            False: ("0b5abaaf74966a6428934f7f9c5cb1a608352b54f82623fc1256c7535607deaa",
                    "d73d71f85ce157cd4954f0b5ca4b5212d632d09422e97239db5b3346f43e27d8"),
            True: ("7cecdf3cb6c2c135edb7f33a5976899cecbf1d0341e6f408f6dd28b0f041bbe4",
                   "123dc93647a5697fc3e4d512c8e602337c0f078f9d5a3aca6fddd49c909cc447"),
        }
        for cell in plan.cells:
            self.assertEqual((cell.admission.job_id, cell.admission.request_digest),
                             expected[cell.request["web_search"]])
