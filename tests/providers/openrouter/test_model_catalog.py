from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from decimal import Decimal
import io
import json
from unittest.mock import Mock, patch

from vectorprobe.providers.openrouter import catalog as gateway
from vectorprobe.auth.store import CredentialStore
from vectorprobe.cli import main
from vectorprobe.planning.planner import compile_plan
from vectorprobe.accounting.pricing import load_catalog, quote, snapshot
from vectorprobe.evidence.route_evidence import gateway_mismatches
from vectorprobe.execution.runner import publish
from vectorprobe.configuration.schema import StudyError
from tests.support import BASE, ROW, STUDY_HEADER, StudyCase, forbid_provider_key_reads
from tests.support.campaigns import records, silent
from tests.support.openrouter import MODEL, public_listing
from tests.support.providers import http_body


CFG = BASE + ROW + f'''
[run]
web_search=[false,true]
[defaults.generation]
max_output_tokens=32
[providers.openrouter]
models=["{MODEL}"]
zdr=true
'''


class GatewayCatalogTests(StudyCase):
    def setUp(self):
        super().setUp()
        self.write(CFG)
        self.data = public_listing()

    def refresh(self):
        fetch = Mock(side_effect=self.data.__getitem__)
        with forbid_provider_key_reads():
            path, data = gateway.refresh(self.path, [MODEL, MODEL], fetch=fetch)
        self.assertEqual([c.args[0] for c in fetch.call_args_list], list(self.data))
        return path, data

    def test_refresh_is_atomic_and_unknown_models_leave_the_saved_snapshot_intact(self):
        path, _ = self.refresh()
        first = path.read_bytes()
        self.data[f"{gateway.ROOT}/models"] = []
        with self.assertRaisesRegex(StudyError, "no public listing"):
            gateway.refresh(self.path, [MODEL], fetch=self.data.__getitem__)
        self.assertEqual(path.read_bytes(), first)
        self.assertEqual(json.loads(first)["format"], 1)

    def test_refresh_pins_only_a_literal_model_alias_from_the_endpoint_listing(self):
        rows = self.data[f"{gateway.ROOT}/models/{MODEL}/endpoints"]["endpoints"]
        rows[0]["name"] = "Example Cloud | example/model-20261016"
        rows[1]["name"] = "Example Cloud"
        rows[2]["name"] = "Other | Human-readable model name"
        _, data = self.refresh()
        endpoints = {r["tag"]: r for r in data["models"][MODEL]["endpoints"]}
        self.assertEqual(endpoints["example/fp8"]["model_alias"], "example/model-20261016")
        self.assertIsNone(endpoints["example/fp4"]["model_alias"])
        self.assertIsNone(endpoints["other/fast"]["model_alias"])

    def test_gateway_preflight_distinguishes_zdr_and_listing_predictions(self):
        for label in ("absent", "temperature", "tool_choice", "auto", "zdr", "output", "effort"):
            with self.subTest(label=label):
                self.data = public_listing()
                config = CFG.replace("web_search=[false,true]", 'web_search=[false,true]\ntransport="direct"')
                rows = self.data[f"{gateway.ROOT}/models/{MODEL}/endpoints"]["endpoints"]
                if label == "absent":
                    config = config.replace(MODEL, "example/absent")
                if label == "temperature":
                    config += "\n[providers.openrouter.generation]\ntemperature=0.5\n"
                if label == "effort":
                    config += '\n[providers.openrouter.generation]\nreasoning_effort="none"\n'
                if label == "tool_choice":
                    for row in rows:
                        row["supported_parameters"] = ["max_tokens", "tools"]
                if label == "auto":
                    for row in rows:
                        row["supports_tool_choice"] = {}
                if label == "zdr":
                    self.data[f"{gateway.ROOT}/endpoints/zdr"] = []
                if label == "output":
                    config = config.replace("max_output_tokens=32", "max_output_tokens=301")
                self.write(config)
                self.refresh()
                if label not in {"zdr", "absent"}:
                    plan = compile_plan(self.study(config))
                    cells = [c for c in plan.cells if c.request["provider"] == "openrouter"]
                    self.assertTrue(all(c.dispatchable for c in cells))
                    self.assertIn("unverified", [c.admission.capability for c in cells])
                    continue
                send = Mock(side_effect=AssertionError)
                with patch.object(CredentialStore, "read", side_effect=AssertionError), redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                    self.assertEqual(main(["run", str(self.path)], dispatch=send), 2)
                send.assert_not_called()
                self.assertFalse((self.root / "observations").exists())

    def test_paired_jobs_keep_the_selected_endpoint_price_and_timestamp_across_refresh(self):
        path, data = self.refresh()
        study = self.study(CFG)
        before = compile_plan(study)
        gateway_cells = [c for c in before.cells if c.request["provider"] == "openrouter"]
        for c in gateway_cells:
            req = c.request
            self.assertEqual(req["route"], "example/fp4")
            self.assertEqual(req["wire"]["provider"], {"only": ["example/fp4"], "allow_fallbacks": False,
                                                      "require_parameters": True, "zdr": True})
            facts = req["gateway_endpoint"]
            self.assertEqual((facts["retrieved_at"], facts["max_output"]), (data["retrieved_at"], 300))
            self.assertEqual(facts["published_prices"]["request"], "0.001")
            self.assertEqual(gateway_mismatches(req, {"provider": "Example Cloud"}), [])
            prices = snapshot(load_catalog(), req)
            quoted = quote(req, prices)
            expected = (Decimal("0.4") * quoted.expected_input + Decimal("0.8") * quoted.expected_output) / 1000000
            self.assertEqual(quoted.subtotal, expected + Decimal("0.001") + Decimal("0.007") * quoted.expected_searches)
            self.assertIsNone(quoted.bound)
        send = Mock(side_effect=lambda wire: http_body("openrouter", "tools" in wire, model=MODEL, upstream="example/fp4"))
        publish(before, send, silent)
        self.data[f"{gateway.ROOT}/models/{MODEL}/endpoints"]["endpoints"][0]["pricing"] = {"prompt": "9", "completion": "8"}
        self.refresh()
        path.unlink()
        again = compile_plan(study)
        self.assertEqual(before.cells, again.cells)
        manifest = json.loads((study.output / before.run_id / "study.snapshot.json").read_text("utf-8"))
        self.assertIn(data["retrieved_at"], json.dumps(manifest))
        self.assertEqual(publish(again, Mock(side_effect=AssertionError), silent)["answered"], 4)

    def test_optional_policy_and_operator_pin_select_an_exact_upstream(self):
        self.refresh()
        default = CFG.replace("zdr=true", "zdr=false")
        for config, expected in ((default, "other/fast"), (default + f'\n[providers.openrouter.model_settings."{MODEL}"]\nroute="example/fp8"\n', "example/fp8")):
            cell = compile_plan(self.study(config)).cells[-1]
            self.assertEqual(cell.request["wire"]["provider"], {"only": [expected], "allow_fallbacks": False, "require_parameters": True})
        _, data = self.refresh()
        broken = deepcopy(data)
        for row in broken["models"][MODEL]["endpoints"]:
            row["zdr"] = "false"
        with self.assertRaisesRegex(StudyError, "invalid endpoint capabilities"):
            gateway.select_endpoint(broken, MODEL, None, True, {}, False)

    def test_unique_prefix_pins_the_full_tag_and_exact_match_beats_variants(self):
        self.refresh()
        cfg = CFG.replace(BASE, STUDY_HEADER).replace("zdr=true", "zdr=false")
        cfg += f'\n[providers.openrouter.model_settings."{MODEL}"]\n'
        prefix = compile_plan(self.study(cfg + 'route="other"'))
        self.assertEqual(prefix.cells, compile_plan(self.study(cfg + 'route="other/fast"')).cells)
        cell = prefix.cells[-1]
        self.assertEqual(cell.request["route"], "other/fast")
        self.assertEqual(cell.request["wire"]["provider"]["only"], ["other/fast"])

        rows = self.data[f"{gateway.ROOT}/models/{MODEL}/endpoints"]["endpoints"]
        rows.append(rows[0] | {"tag": "example"})
        self.refresh()
        cfg += 'route="example"\n'
        pinned = compile_plan(self.study(cfg)).cells[-1]
        self.assertEqual(pinned.request["wire"]["provider"]["only"], ["example"])
        plan = compile_plan(self.study(cfg + "allow_fallbacks=true"))
        routing = plan.cells[-1].request["wire"]["provider"]
        self.assertEqual(routing["order"], ["example"])
        self.assertEqual(routing["only"], ["example", "example/fp4", "example/fp8", "other/fast"])
        send = Mock(side_effect=lambda wire: http_body("openrouter", "tools" in wire, model=MODEL, upstream="example/fp8"))
        publish(plan, send, silent)
        row = records(plan.study.output / plan.run_id)[-1]
        self.assertEqual(row["status"], "answered")
        self.assertEqual(row["gateway_route"]["requested_endpoint"], "example")
        self.assertEqual(row["gateway_route"]["served_tag"], "example/fp8")
        self.assertTrue(row["served_differs_from_requested"])

    def test_validate_reports_model_and_choices_before_filtering_the_pin(self):
        self.refresh()
        for route, diagnostic in (("exampel", "not found"), ("example", "is ambiguous")):
            with self.subTest(route=route):
                cfg = CFG.replace("[run]", "[run]\nreasoning=[false,true]")
                self.write(cfg + f'\n[providers.openrouter.model_settings."{MODEL}"]\nroute="{route}"\n')
                with redirect_stderr(io.StringIO()) as err, forbid_provider_key_reads():
                    self.assertEqual(main(["validate", str(self.path)]), 2)
                self.assertIn(f'route "{route}" {diagnostic} for {MODEL}', err.getvalue())
                self.assertIn("example/fp4", err.getvalue())
                self.assertIn("example/fp8", err.getvalue())
