from contextlib import redirect_stdout
from dataclasses import replace
import io
import json
from unittest.mock import Mock, patch

import httpx2
import pyarrow.parquet as pq

from vectorprobe.providers.openrouter import catalog as gateway_catalog
from vectorprobe.configuration import search_locations
from vectorprobe.execution.adapter import TransportReceipt, fake_transport
from vectorprobe.execution.campaign import preview
from vectorprobe.cli import main
from vectorprobe.reporting.export_schema import EXPORT_SCHEMA_VERSION
from vectorprobe.reporting.exports import CSV_NULL, export_campaign
from vectorprobe.planning.planner import Plan, compile_plan
from vectorprobe.accounting.pricing import BUILTIN, load_catalog, quote, snapshot
from vectorprobe.evidence.location_evidence import location_record
from vectorprobe.evidence.route_evidence import gateway_mismatches
from vectorprobe.providers.sdk import collect
from vectorprobe.evidence.search_evidence import search_evidence, search_record
from vectorprobe.execution.runner import publish, resume
from vectorprobe.configuration.schema import StudyError
from vectorprobe.configuration.settings import ENDPOINTS
from vectorprobe.configuration.study import load_study
from tests.support import StudyCase
from tests.support.campaigns import image, records, silent, unpack_campaign
from tests.support.exports import csv_rows, xlsx_rows
from tests.support.openrouter import ALTERNATE, ENABLED, MODEL, PREFERRED, endpoint
from tests.support.providers import rpc_channel, xai_body
from tests.support.search import CITY, DEFINITIONS, MATRIX, SELECT, configured


class SearchLocationTests(StudyCase):
    def test_configuration_and_stable_24_cell_comparison(self):
        config = MATRIX + 'reasoning=[false,true]\nrepetitions=3\n'
        plan = compile_plan(self.study(config + SELECT + DEFINITIONS))
        self.assertEqual(len(plan.cells), 24)
        self.assertEqual(len({c.admission.coordinate for c in plan.cells}), 24)
        off = [c for c in plan.cells if not c.request["web_search"]]
        neutral = [c for c in plan.cells if c.request.get("search_location", {}).get("profile") == "none"]
        self.assertEqual((len(off), len(neutral)), (6, 6))
        unselected = compile_plan(self.study(config + DEFINITIONS))
        self.assertEqual({c.admission for c in unselected.cells}, {c.admission for c in off + neutral})
        self.assertTrue(all("tools" not in c.request["wire"] for c in off))
        for invalid in ('search_location=[]', 'search_location="none"', 'search_location=["city","city"]',
                        'search_location=["missing"]', 'search_location=[true]'):
            with self.subTest(invalid=invalid), self.assertRaises(StudyError):
                self.study(MATRIX + invalid + "\n" + DEFINITIONS)
        for invalid in ('[search_locations.x]', '[search_locations.none]\ncity="Lima"',
                        '[search_locations.x]\ncountry=" CO "', '[search_locations.x]\ncountry="ÉX"',
                        '[search_locations.x]\ncountry="USA"', '[search_locations.x]\ncity="  "',
                        '[search_locations.x]\nregion=1', '[search_locations.x]\ntimezone="Mars/City"',
                        '[search_locations.x]\nlatitude=4'):
            with self.subTest(invalid=invalid), self.assertRaises(StudyError):
                self.study(MATRIX + invalid)

    def test_all_tool_wires_and_unsent_combinations(self):
        model_ids = {"openai": "gpt-6-luna", "anthropic": "claude-haiku-4-5", "xai": "grok-4.7",
                     "gemini": "gemini-3.5-flash-lite", "mistral": "mistral-small-2603",
                     "openrouter": "qwen/qwen3.8-27b"}
        for provider, model in model_ids.items():
            with self.subTest(provider=provider):
                explicit = configured(provider, model, 'search_location=["none"]\n')
                implicit = compile_plan(self.study(configured(provider, model)))
                self.assertEqual(compile_plan(self.study(explicit)).cells, implicit.cells)
                off, neutral = implicit.cells
                self.assertNotIn("tools", off.request["wire"])
                tool, = neutral.request["wire"]["tools"]
                if provider == "openai":
                    self.assertEqual(tool, {"type": "web_search", "user_location": {"type": "approximate"}})
                elif provider == "anthropic":
                    self.assertEqual(tool, {"type": "web_search_20250305", "name": "web_search"})
                elif provider == "xai":
                    self.assertNotIn("user_location", tool["web_search"])
                else:
                    required = {"gemini": {"googleSearch": {}}, "mistral": {"type": "web_search"},
                                "openrouter": {"type": "openrouter:web_search"}}
                    self.assertEqual(tool, required[provider])
                config = configured(provider, model, 'search_location=["colombia","city"]\n')
                if provider in {"gemini", "mistral"}:
                    with self.assertRaisesRegex(StudyError, "no mapping for the supplied location"):
                        compile_plan(self.study(config))
                    continue
                plan = compile_plan(self.study(config))
                self.assertEqual(plan.cells[0], off)
                for cell, fields in zip(plan.cells[1:], ({"country": "CO"}, CITY), strict=True):
                    self.assertEqual(cell.request["search_location"]["fields"], fields)
                    if provider == "openrouter":
                        self.assertEqual(cell.admission.capability, "unverified")
                        tool, = cell.request["wire"]["tools"]
                        self.assertEqual(tool["parameters"]["user_location"], {"type": "approximate", **fields})
                    else:
                        tool, = cell.request["wire"]["tools"]
                        if provider == "xai":
                            self.assertEqual(tool["web_search"]["user_location"], fields)
                        else:
                            self.assertEqual(tool["user_location"], {"type": "approximate", **fields})

    def test_unlisted_openai_model_validates_and_sends_neutral_and_named_locations(self):
        model = "gpt-6.3-nova"
        spec = configured("openai", model, 'transport="direct"\n')
        pair = spec.replace(f'["{model}"]', f'["gpt-6.2-sol","{model}"]')
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(main(["validate", str(self.write(pair)), "--json"]), 0)
        self.assertEqual(json.loads(output.getvalue())["capabilities"], dict(supported=4, unsupported=0, unverified=0))
        for selection, fields in (("", {}), ('search_location=["none"]\n', {}), ('search_location=["city"]\n', CITY)):
            with self.subTest(selection=selection):
                spec = configured("openai", model, 'transport="direct"\n' + selection)
                off, on = compile_plan(self.study(spec)).cells
                self.assertEqual((off.admission.capability, on.admission.capability), ("supported", "supported"))
                self.assertNotIn("tools", off.request["wire"])
                send = Mock(return_value=httpx2.Response(200, json=fake_transport(on.request["wire"])))
                receipt = collect(on.request, "fixture", 20, httpx2.MockTransport(send))
                send.assert_called_once()
                wire = json.loads(send.call_args.args[0].content)
                self.assertEqual(wire["model"], model)
                self.assertEqual(wire["tools"], [{"type": "web_search", "user_location": {"type": "approximate", **fields}}])
                self.assertEqual((receipt["status"], receipt["raw_request"]), ("answered", wire))

    def test_unassigned_country_is_invalid(self):
        bad = configured("openai", "gpt-6-luna", 'search_location=["other"]\n',
                         '[search_locations.other]\ncountry="zz"')
        with self.assertRaisesRegex(StudyError, "ISO 3166"):
            compile_plan(self.study(bad))

    def test_named_hints_reach_direct_sdk_transports(self):
        for provider, model in (("anthropic", "unlisted-claude"), ("xai", "unlisted-grok")):
            spec = configured(provider, model, 'transport="direct"\nsearch_location=["city"]\n')
            req = compile_plan(self.study(spec + '\n[defaults.generation]\nmax_output_tokens=128')).cells[1].request
            with self.subTest(provider=provider):
                if provider == "xai":
                    reply = xai_body()
                    reply.model = model
                    channel, rpc = rpc_channel(reply)
                    result = collect(req, "fixture", 20, channel)
                    rpc.with_call.assert_called_once()
                    sent = rpc.with_call.call_args.args[0]
                    self.assertEqual(sent.model, model)
                    self.assertEqual({k: getattr(sent.tools[0].web_search.user_location, k) for k in CITY}, CITY)
                else:
                    sent = Mock(return_value=httpx2.Response(200, json=fake_transport(req["wire"])))
                    result = collect(req, "fixture", 20, httpx2.MockTransport(sent))
                    sent.assert_called_once()
                    self.assertEqual(json.loads(sent.call_args.args[0].content)["tools"][0]["user_location"],
                                     {"type": "approximate", **CITY})
                self.assertEqual((result["status"], result["raw_request"]), ("answered", req["wire"]))

    def test_ineligible_cells_preserve_requests_and_have_zero_exposure(self):
        spec = configured("gemini", "gemini-3.5-flash-lite", SELECT)
        spec += '\n[providers.gemini.model_settings."gemini-3.5-flash-lite"]\n'
        spec += 'skip=[{search_location="colombia"}, {search_location="city"}]\n'
        plan = compile_plan(self.study(spec))
        send = Mock(side_effect=fake_transport)
        outcomes = publish(plan, send, silent)
        self.assertEqual(outcomes, {"answered": 2, "skipped": 2})
        self.assertEqual(send.call_count, 2)
        rows = records(plan.study.output / plan.run_id)
        for row in rows[2:]:
            self.assertEqual(row["attempt_count"], 0)
            self.assertEqual(row["outstanding_exposure"], [])
            self.assertEqual(row["search_location_evidence"]["wire_state"], "not_sent")
            self.assertIsNotNone(row["search_location_requested"]["country"])
        fresh = self.write(spec.replace('id = "canopy"', 'id = "other"'))
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(main(["estimate", str(fresh)]), 0)
        self.assertIn("2 skipped", output.getvalue())
        for profile in ("colombia", "city"):
            self.assertIn(f"search location {profile}   skipped by study TOML", output.getvalue())
        path, = self.root.rglob("*.estimate.summary.json")
        details = json.loads(path.read_bytes())
        self.assertIn(dict(profile="city", status="skipped", count=1), details["locations"])
        self.assertEqual(details["pricing"]["selected"]["calls"], 2)

    def test_legacy_openai_disjoint_growth_and_resends_keep_the_admitted_wire(self):
        locator, directory = unpack_campaign("openai-pair", self.root / "legacy")
        retained = compile_plan(load_study(locator))
        before = image(directory)
        never = Mock(side_effect=AssertionError("unexpected dispatch"))
        for study in (replace(retained.study, repetitions=2),
                      replace(retained.study, queries=(replace(retained.study.queries[0], id="new-only"),))):
            proposal = compile_plan(study)
            with self.assertRaisesRegex(StudyError, r"new run\.key"):
                preview(proposal)
            with self.assertRaisesRegex(StudyError, r"new run\.key"):
                publish(proposal, never, silent)
            self.assertEqual(image(directory), before)
        self.assertEqual(preview(retained).comparison.matched, 4)
        self.assertEqual(resume(directory, never, silent, resend=True)[1], {"answered": 4})
        never.assert_not_called()
        original = next(c for c in retained.cells if c.request["web_search"])
        self.assertNotIn("user_location", original.request["wire"]["tools"][0])
        study = replace(retained.study, output=self.root / "replay", transport="fake")
        replay = Plan(study, retained.run_id, (original,))
        lost = Mock(return_value=TransportReceipt(delivery="missing", http_status=None))
        self.assertEqual(publish(replay, lost, silent), {"outcome_unknown": 1})
        send = Mock(side_effect=fake_transport)
        self.assertEqual(resume(study.output / replay.run_id, send, silent, resend=True)[1], {"answered": 1})
        send.assert_called_once_with(original.request["wire"])
        history = records(study.output / replay.run_id, "attempts.jsonl")
        self.assertEqual([a["job_id"] for a in history], [original.admission.job_id] * 2)
        self.assertEqual(history[1]["resend_of_attempt_id"], history[0]["attempt_id"])

    def test_admitted_profile_fields_are_immutable_including_disjoint_growth(self):
        base = MATRIX + 'search_location=["colombia"]\n'
        plan = compile_plan(self.study(base + DEFINITIONS))
        publish(plan, fake_transport, silent)
        grown = compile_plan(self.study(MATRIX + SELECT + DEFINITIONS))
        self.assertEqual((preview(grown).comparison.matched, len(preview(grown).additions)), (2, 2))
        publish(grown, fake_transport, silent)
        for text in (base, base.replace('id = "q1"', 'id = "disjoint"')):
            with self.subTest(text=text), self.assertRaisesRegex(StudyError, r"new run\.key"):
                preview(compile_plan(self.study(text + DEFINITIONS.replace('country="co"', 'country="NZ"'))))

    def test_provider_rejection_and_selected_evidence_in_each_export(self):
        spec = configured("openai", "gpt-6-luna", 'search_location=["city"]\n').replace("[false,true]", "[true]")
        plan = compile_plan(self.study(spec))
        directory = plan.study.output / plan.run_id
        error = TransportReceipt({"error": {"message": "Location not supported", "code": "invalid_location"}}, 400)
        self.assertEqual(publish(plan, Mock(return_value=error), silent), {"received_error": 1})
        result, = records(directory)
        attempt, = records(directory, "attempts.jsonl")
        self.assertEqual(result["http_status"], 400)
        self.assertEqual(result["search_location_requested"], CITY)
        evidence = attempt["search_location_evidence"]
        self.assertEqual(evidence["sent"], {"type": "approximate", **CITY})
        self.assertEqual(evidence["tool_path"], "$.tools[0].user_location")
        for ext in ("csv", "xlsx", "parquet"):
            path = self.root / ("sample." + ext)
            export_campaign(directory, path)
            row, = (csv_rows(path) if ext == "csv" else xlsx_rows(path) if ext == "xlsx" else pq.read_table(path).to_pylist())
            self.assertEqual((int(row["schema_version"]), row["search_location_profile"]), (EXPORT_SCHEMA_VERSION, "city"))
            self.assertEqual(json.loads(row["search_location_requested"]), CITY)
            self.assertIn(row["search_location_reported"], (None, CSV_NULL))
            self.assertEqual(json.loads(row["search_location_evidence"]), evidence)
            self.assertEqual(row["attempt_id"], attempt["attempt_id"])

    def test_engine_execution_paths_pool_filter_and_comparison_disposition(self):
        listing = {"format": 1, "retrieved_at": "2026-10-01T00:00:00Z", "models": {MODEL: {
            "source": "https://example.org/model/endpoints", "input": ["text"], "output": ["text"],
            "endpoints": [endpoint(PREFERRED, "Vendor A"), endpoint(ALTERNATE, "Vendor B")]}}}
        gateway_catalog.sidecar(self.path).write_text(json.dumps(listing), encoding="utf-8")
        spec = ENABLED.replace("web_search=[false]", 'web_search=[true]\nsearch_location=["none","city"]')
        spec += DEFINITIONS + '\n[providers.openrouter.search]\nengine="native"'
        unpaired = compile_plan(self.study(spec))
        self.assertEqual([c.admission.capability for c in unpaired.cells], ["supported", "unverified"])
        missing = compile_plan(self.study(spec.replace('["none","city"]', '["city"]')))
        send = Mock(side_effect=fake_transport)
        self.assertEqual(publish(replace(missing, study=replace(missing.study, transport="fake")), send, silent),
                         {"answered": 1})
        send.assert_called_once()
        self.assertEqual(send.call_args.args[0]["tools"][0]["parameters"]["user_location"], {"type": "approximate", **CITY})
        with patch.dict(search_locations.NATIVE_LOCATION_PROFILES, {(MODEL, PREFERRED): {tuple(sorted(CITY.items()))}}):
            plan = compile_plan(self.study(spec.replace('id = "canopy"', 'id = "qualified"')))
            neutral, named = (c.request for c in plan.cells)
            # Both arms keep the same native pool. Only the preferred endpoint
            # has location evidence, so each alternate retains its warning.
            for cell in plan.cells:
                req = cell.request
                self.assertEqual(cell.admission.capability, "supported")
                self.assertEqual(req["wire"]["provider"]["only"], [PREFERRED, ALTERNATE])
                decisions = {row["tag"]: row["disposition"] for row in req["gateway_candidates"]}
                self.assertEqual(decisions[ALTERNATE], "alternate (unconfirmed: Native location translation "
                                 "and execution evidence are unverified for this endpoint)")
                self.assertEqual(req["wire"]["tools"][0]["parameters"]["engine"], "native")
            self.assertNotIn("user_location", neutral["wire"]["tools"][0]["parameters"])
            self.assertEqual(named["wire"]["tools"][0]["parameters"]["user_location"], {"type": "approximate", **CITY})
            auto = compile_plan(self.study(spec.replace('engine="native"', 'engine="exa"').replace('id = "canopy"', 'id = "auto"')))
            self.assertEqual([c.admission.capability for c in auto.cells], ["supported", "unverified"])
            self.assertEqual(auto.cells[1].request["wire"]["tools"][0]["parameters"]["engine"], "exa")
        for engines, disposition in ((["exa", "exa"], "excluded_non_native"), (["native"], "localized_request"),
                                     ([], "engine_uncertain"), (["unrecognized"], "engine_uncertain")):
            body = {"usage": {"server_tool_use_details": {"web_search_requests": 2}},
                    "openrouter_metadata": {"pipeline": [{}, {"data": {"executed_engines": {"openrouter:web_search": engines}}}]}}
            evidence = search_evidence("openrouter", body, True)
            search = search_record(named, "received", evidence, "direct")
            self.assertEqual(search["reported_engines"], engines or None)
            record = location_record(named, named["wire"], body, "received", search)
            self.assertEqual(record["search_location_evidence"]["disposition"], disposition)
            if engines:
                signal = record["search_location_evidence"]["engine_signals"][0]
                self.assertEqual(signal["path"], '$.openrouter_metadata.pipeline[1].data.executed_engines["openrouter:web_search"][0]')
            if "exa" in engines:
                self.assertIn("returned search engine exa", gateway_mismatches(named, body))
            self.assertIsNone(record["search_location_reported"])
        for body, disposition in (({}, "search_use_uncertain"),
                                  ({"usage": {"server_tool_use_details": {"web_search_requests": 0}}}, "no_search")):
            search = search_record(named, "received", search_evidence("openrouter", body, True), "direct")
            self.assertEqual(location_record(named, named["wire"], body, "received", search)["search_location_evidence"]["disposition"], disposition)
        listing["models"][MODEL]["endpoints"][0]["native_web_search"] = False
        gateway_catalog.sidecar(self.path).write_text(json.dumps(listing), encoding="utf-8")
        non_native = spec.replace("allow_fallbacks=true", "allow_fallbacks=false").replace(
            "web_search=[true]", "web_search=[false,true]").replace('id = "canopy"', 'id = "non-native"')
        self.assertEqual([c.admission.capability for c in compile_plan(self.study(non_native)).cells],
                         ["supported", "unverified", "unverified"])

    def test_search_echo_action_conflict_and_dated_neutral_basis(self):
        neutral, named = (c.request for c in compile_plan(self.study(
            MATRIX.replace("[false,true]", "[true]") + 'search_location=["none","city"]\n' + DEFINITIONS)).cells)
        action = {"type": "web_search_call", "status": "completed", "action": {"type": "search", "user_location": {"country": "FR"}}}
        body = {"tools": named["wire"]["tools"], "output": [action]}
        search = search_record(named, "received", search_evidence("openai", body, True), "direct")
        result = location_record(named, named["wire"], body, "received", search)
        self.assertEqual([(r["scope"], r["path"]) for r in result["search_location_reported"]],
                         [("tool_configuration_echo", "$.tools[0].user_location"), ("search_action", "$.output[0].action.user_location")])
        self.assertTrue(result["search_location_evidence"]["disagreement"])
        self.assertEqual(result["search_location_evidence"]["disposition"], "reported_conflict")
        plain = location_record(neutral, neutral["wire"], {"served_region": "FR"}, "received", search)
        self.assertIsNone(plain["search_location_reported"])
        self.assertEqual(plain["search_location_evidence"]["basis"]["checked"], "2026-11-29")
        self.assertEqual(plain["search_location_evidence"]["wire_state"], "object")
        unresolved = location_record(named, None, None, None, search_record(named, None, None, "direct"), dispatch_marked=True)
        self.assertEqual(unresolved["search_location_evidence"]["wire_state"], "unknown")
        self.assertEqual(unresolved["search_location_evidence"]["disposition"], "search_use_uncertain")

    def test_selected_resend_replaces_only_the_projected_location_evidence(self):
        plan = compile_plan(self.study(MATRIX.replace("[false,true]", "[true]") + 'search_location=["colombia"]\n' + DEFINITIONS))
        directory = plan.study.output / plan.run_id
        self.assertEqual(publish(plan, lambda _: TransportReceipt(delivery="missing", http_status=None), silent),
                         {"outcome_unknown": 1})
        def answer(wire):
            action = {"type": "web_search_call", "status": "completed", "action": {"type": "search", "user_location": {"country": "CO"}}}
            body = fake_transport(wire)
            body["output"].insert(0, action)
            return body
        self.assertEqual(resume(directory, answer, silent, resend=True)[1], {"answered": 1})
        first, selected = records(directory, "attempts.jsonl")
        self.assertIsNone(first["search_location_reported"])
        self.assertEqual(selected["search_location_reported"][0]["value"]["country"], "CO")
        output = self.root / "selected.parquet"
        export_campaign(directory, output)
        row, = pq.read_table(output).to_pylist()
        self.assertEqual(row["attempt_id"], selected["attempt_id"])
        self.assertEqual(json.loads(row["search_location_reported"]), selected["search_location_reported"])
        self.assertEqual(json.loads(row["search_location_evidence"]), selected["search_location_evidence"])

    def test_calibrated_estimate_is_scoped_and_never_changes_reservation(self):
        req = compile_plan(self.study(MATRIX)).cells[1].request
        previous = load_catalog(BUILTIN.with_name("prices-2026-11-27.2.json"))
        old = quote(req, snapshot(previous, req))
        current = quote(req, snapshot(load_catalog(), req))
        self.assertEqual(old.expected_searches, 1)
        self.assertEqual((current.expected_searches, current.expected_input), (3, 24528))
        self.assertEqual(current.bound, old.bound)
        self.assertIn("12 receipts", current.search_basis)
        self.assertGreater(current.subtotal, old.subtotal)
        for model, route, searches, inputs in (("deepseek/deepseek-v4-flash-0731", "baseten/fp32", 5, 26530),
                                               ("deepseek/deepseek-v4-pro-0813", "deepseek", 3, 11933)):
            url, version = ENDPOINTS["openrouter"]
            router = req | {"provider": "openrouter", "model": model, "route": route, "endpoint": url, "api_version": version,
                            "wire": {"tools": [{"type": "openrouter:web_search", "parameters": {"engine": "exa"}}]}}
            prices = snapshot(load_catalog(), router)
            self.assertEqual(prices["search_estimate"]["receipts"], 3)
            estimate = quote(router, prices)
            self.assertEqual((estimate.expected_searches, estimate.expected_input), (searches, inputs))
            self.assertIsNone(estimate.bound)
            limited = router | {"wire": {"tools": [{"type": "openrouter:web_search",
                                                  "parameters": {"engine": "exa", "max_uses": 1}}]}}
            self.assertEqual(quote(limited, prices).expected_searches, 1)
