"""Render stored API evidence through both CLI views and the shared preflight."""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
import re
from unittest.mock import patch

from rich.console import Console

from tests.execution.test_rejection_messages import observation
from tests.support import BASE, ROW, StudyCase, forbid_provider_key_reads
from tests.support.forecast_history import make_request, receipt
from tests.support.search import DEFINITIONS, configured
from vectorprobe.cli import main
from vectorprobe.knowledge import catalog, ledger
from vectorprobe.knowledge.evidence import lookup, rebuild
from vectorprobe.knowledge.observations import scope
from vectorprobe.knowledge.reliability import summarize
from vectorprobe.knowledge.setups import model_setups, rejected_setting, rejection_rows
from vectorprobe.planning.planner import compile_plan


def record(index, mode="off", search=False, *, model="sample", provider="openai", route=None,
           served=None, outcome="accepted", control=None, message=None, usage=(11, 3), **changes):
    req = dict(provider=provider, model=model, endpoint="example", api_version="v1", route=route,
               reasoning={"requested": mode, "effective_enabled": mode == "on"}, web_search=search, generation={})
    fields = scope(req)
    fields["condition"].update(changes)
    error = dict(code=400, type=None, message=message) if outcome != "accepted" else None
    return dict(version=1, kind="api", **fields, served_route=served, served_provider=provider,
                outcome=outcome, control=control, error=error, study_id="example-study",
                campaign="b" * 64, receipt=f"{index:064x}", observed_at=f"2026-02-{index:02}T01:00:00Z",
                imports=[], usage=dict(input=4, output=usage[0], reasoning=usage[1]), cost_usd=None, cost_kind=None)


class KnowledgeShowTests(StudyCase):
    def show(self, *args):
        with redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err, forbid_provider_key_reads():
            self.assertEqual(main(["knowledge", "show", *args]), 0, err.getvalue())
        self.assertEqual(err.getvalue(), "")
        self.assertNotIn("\x1b", out.getvalue())
        return out.getvalue()

    def test_knowledge_show_model_keeps_legacy_views(self):
        args = ("--model", "orchard")
        self.assertIn("No matching API observations", self.show(*args))
        self.assertNotIn("reliability", json.loads(self.show(*args, "--json")))
        ledger.append([record(1, model="orchard")])
        self.assertNotIn("Dispatch reliability", self.show(*args))
        first, second = [receipt(make_request(), i) for i in range(2)]
        first["attempt"]["latency_seconds"] = 2
        second["attempt"]["latency_seconds"] = 4
        other = receipt(make_request(generation={"max_output_tokens": 256}), 2)
        other["attempt"]["latency_seconds"] = None
        ledger.append([first, second, other, receipt(make_request(model="grove"), 3)])
        self.assertNotIn("Dispatch reliability", self.show())
        text = self.show(*args)
        self.assertIn("4 observations", text)
        self.assertIn("Dispatch reliability", text)
        self.assertIn("3.00/4.00", text)
        result = json.loads(self.show(*args, "--json"))
        self.assertEqual(result["observations"], 4)
        received = [row for row in ledger.read() if row["model"] == "orchard"]
        self.assertEqual(result["capabilities"], list(rebuild(received).values()))
        measured = result["reliability"]["providers"]["openai"]
        self.assertEqual((measured["attempts"], list(measured["models"])), (3, ["orchard"]))
        model = measured["models"]["orchard"]
        self.assertEqual(sorted(s["attempts"] for s in model["setups"]), [1, 2])
        self.assertEqual(model["latency_seconds"], dict(count=2, missing=1, p50=3, p90=4))
        self.assertNotIn(first["attempt"]["prompt_digest"], json.dumps(measured))

    def test_unknown_delivery_has_no_capability_or_imputed_time(self):
        missing = receipt(make_request())
        missing.update(outcome=None, served_route=None, served_provider=None)
        missing["attempt"].update(delivery="missing", outcome="outcome_unknown", transport_started_at=None,
                                  latency_seconds=None)
        ledger.append([missing])
        with patch("vectorprobe.knowledge.display.console", return_value=Console(width=54, color_system=None)):
            text = self.show("--model", "orchard")
        self.assertIn("no received API observations", text)
        self.assertIn("unknown 1", text)
        self.assertIn("p50/p90 s —", text)
        result = json.loads(self.show("--json"))
        self.assertEqual(result["capabilities"], [])
        data = result["reliability"]["providers"]["openai"]
        self.assertEqual(data["outcomes"]["missing"], 1)
        self.assertIsNone(data["rates"]["rejected"]["pct"])
        self.assertEqual(data["retries"]["censored_chains"], 1)

    def test_mixed_providers_separate_refusal_evidence_from_dispatch_share(self):
        refusal = receipt(make_request())
        refusal["outcome"] = refusal["attempt"]["outcome"] = "refused"
        other = receipt(make_request("gemini"), 1)
        rate = summarize([refusal, other])["rates"]["refused"]
        self.assertEqual(rate, dict(count=1, denominator=2, evidence_n=1, availability="partial",
                                    pct=100, dispatch_pct=50))

    def test_provider_filters_and_incomplete_responses_are_not_refusals(self):
        rows = [receipt(make_request("gemini"), i) for i in range(3)]
        for row, outcome in zip(rows, ("filtered", "incomplete", "truncated"), strict=True):
            row["outcome"] = row["attempt"]["outcome"] = outcome
        rows[0]["attempt"].update(transport_started_at="2026-11-30T23:59:59Z", latency_seconds=5)
        ledger.append([*rows, receipt(make_request(), 3)])
        result = json.loads(self.show("--provider", "gemini", "--json"))["reliability"]
        self.assertEqual(list(result["providers"]), ["gemini"])
        data = result["providers"]["gemini"]
        for name in ("filtered", "incomplete", "truncated"):
            self.assertEqual(data["outcomes"][name], 1)
        self.assertEqual(data["rates"]["refused"],
                         dict(count=0, denominator=3, pct=None, dispatch_pct=None, evidence_n=0, availability="none"))
        self.assertEqual(data["latency_seconds"], dict(count=2, missing=1, p50=0, p90=0))

    def test_reliability_preserves_requested_route_and_excludes_replacements_from_retries(self):
        req = make_request("openrouter", "example/orchard", route="pool")
        first, second, unsent = [receipt(req, i, route="alternate") for i in range(3)]
        first.update(outcome="rejected", control="reasoning.effort", error=dict(code=400, type=None, message=None))
        first["attempt"].update(outcome="received_error", error_class="terminal")
        second["outcome"] = second["attempt"]["outcome"] = "route_mismatch"
        second["attempt"].update(job_id=first["attempt"]["job_id"], ordinal=2, reason="retry_unsupported",
                                 previous_attempt_id=first["receipt"], wait_seconds=90)
        unsent.update(outcome=None, served_route=None, served_provider=None, cost_usd="0", cost_kind="proven_unsent")
        unsent["attempt"].update(delivery="unsent", outcome="unsent", error_class="transient",
                                 exposure="uncharged", settled_usd="0")
        ledger.append([first, second, unsent])
        result = json.loads(self.show("--model", "example/orchard", "--json"))["reliability"]
        setup, = result["providers"]["openrouter"]["models"]["example/orchard"]["setups"]
        self.assertEqual((setup["route"], setup["attempts"]), ("pool", 3))
        self.assertEqual((setup["outcomes"]["route_mismatch"], setup["outcomes"]["unsent"]), (1, 1))
        self.assertEqual((setup["unsent_transient"], setup["rates"]["transient"]["count"]), (1, 1))
        retries = setup["retries"]
        self.assertEqual((retries["completed_chains"], retries["censored_chains"]), (1, 1))
        self.assertEqual((retries["explicit_replacements"], retries["repeat"]["pct"]), (1, 0))
        self.assertEqual(retries["wait_seconds"]["count"], 0)

    def test_grid_sorts_routes_and_distinguishes_errors_from_undecided_and_superseded_rejections(self):
        data = [
            record(1, "on", True, model="zeta", provider="openrouter", route="pool", served="alternate"),
            record(2, model="zeta", provider="openrouter", route="pool", outcome="received_error"),
            record(3, model="zeta", provider="openrouter", route="pool", outcome="rejected"),
            record(4, model="alpha", outcome="rejected", control="reasoning.effort"),
            record(5, model="alpha"),
            record(6, model="alpha", outcome="received_error"),
            record(7, model="beta"),
        ]
        ledger.append(reversed(data))
        with patch.dict(os.environ, FORCE_COLOR="1"), patch.object(catalog, "inventory", return_value=[
            {"file": "openrouter-20260205T150000.000000Z.json", "bytes": 550000},
            {"file": "openrouter-20260206T192030.000000Z.json", "bytes": 1200000},
        ]):
            text = self.show()
        self.assertIn("7 observations · 4 model setups · last run 7 Feb (example-study)", text)
        self.assertIn("reasoning off", text)
        self.assertIn("reasoning on", text)
        self.assertEqual(text.count("search off"), 2)
        self.assertEqual(text.count("search on"), 2)
        self.assertLess(text.index("alpha"), text.index("beta"))
        self.assertLess(text.index("beta"), text.index("openrouter"))
        self.assertRegex(text, r"alpha +✓ 1 +· +· +·")
        self.assertRegex(text, r"served by alternate +· +· +· +✓ 1")
        self.assertRegex(text, r"pinned pool +\? 2 +· +· +·")
        self.assertNotIn("Rejected settings", text)
        self.assertNotIn("tokens", text)
        self.assertNotIn(".json", text)
        self.assertIn("2 snapshots, 1.8 MB, latest 6 Feb 19:20 UTC", text)

    def test_variant_labels_come_from_controls_and_do_not_combine_different_settings(self):
        rows = [
            record(1), record(2, search=True),
            record(3, search=True, location="south", location_fields={"city": "Cali"}),
            record(4, generation={"temperature": 0.25}),
            record(5, generation={"max_output_tokens": 400}),
            record(6, "on", effort="high", generation={"reasoning_effort": "high"}),
            record(7, "on", effort="low", generation={"reasoning_effort": "low"}),
        ]
        ledger.append(rows)
        text = self.show()
        self.assertIn("6 model setups", text)
        for name in ("location south, city Cali", "temperature 0.25", "max_output_tokens 400", "effort low", "effort high"):
            self.assertRegex(text, rf"\n +{re.escape(name)} +")
        self.assertNotIn("✓ 2", text)
        self.assertIn("location south", self.show("--model", "sample"))

    def test_arm_mappings_stay_in_their_columns_without_hiding_a_changed_mapping(self):
        rows = [
            record(1, reasoning_controls={"thinking.type": "between_tools"}),
            record(2, search=True, reasoning_controls={"thinking.type": "disabled"}),
            record(3, "on", True, reasoning_controls={"thinking.type": "adaptive"}),
            record(4, search=True, reasoning_controls={"thinking.type": "between_tools"}),
        ]
        ledger.append(rows)
        text = self.show()
        self.assertIn("2 model setups", text)
        self.assertRegex(text, r"sample +✓ 1 +✓ 1 +· +✓ 1")
        self.assertRegex(text, r"thinking.type \w+ +· +✓ 1 +· +·")

    def test_pool_changes_merge_but_serving_routes_and_search_options_stay_distinct(self):
        pool = ["first", "willow/served", *(f"other/{i}" for i in range(21))]
        common = dict(provider="openrouter", route="first", search=True, allow_fallbacks=True)
        rows = [record(1, **common, served="first", allowed_routes=pool[:-1]),
                record(2, **common, served="first", allowed_routes=pool),
                record(3, **common, served="first", allowed_routes=pool, search_options={"engine": "exa"}),
                record(4, **common, served="willow/served", allowed_routes=pool)]
        ledger.append(reversed(rows))
        text = self.show()
        self.assertIn("3 model setups", text)
        self.assertIn("fallbacks on (23 endpoints)", text)
        self.assertIn("served by willow/served", text)
        self.assertIn("engine exa", text)
        self.assertEqual((text.count("✓ 2"), text.count("✓ 1")), (1, 2))
        for view in text, self.show("--provider", "openrouter"):
            self.assertNotIn("other/", view)
            self.assertNotIn("via ", view)
        details = self.show("--model", "sample")
        self.assertIn("preferred first", details)
        self.assertIn("served by willow/served", details)
        self.assertIn("other/20", details)
        self.assertIn("22 endpoints", details)
        self.assertIn("23 endpoints", details)
        report = json.loads(self.show("--json"))
        group, = [g for g in report["capabilities"] if g["count"] == 2]
        self.assertEqual(group["condition"]["allowed_routes"], pool)
        self.assertEqual(group["tokens"]["output"]["count"], 2)
        self.assertEqual([p["allowed_routes"] for p in group["routing"]], [pool[:-1], pool])
        self.assertEqual(ledger.read(), rows[::-1])

    def test_untagged_pool_answers_never_teach_a_preference_or_split_by_pool_size(self):
        def untagged(i, preferred, *others):
            return record(i, provider="openrouter", route=preferred, allow_fallbacks=True,
                          allowed_routes=[preferred, *others])
        data = [untagged(1, "a"), untagged(2, "a", "b"), untagged(3, "b", "a")]
        history = rebuild(data)
        self.assertEqual(sorted(g["count"] for g in history.values()), [1, 2])
        self.assertTrue(all(g["route"] is None for g in history.values()))
        self.assertEqual(len(model_setups(history.values())), 2)
        req = make_request("openrouter", "sample", route="a", endpoint="example", api_version="v1",
                           generation={}, reasoning={"requested": "off", "effective_enabled": False},
                           wire={"provider": {"only": ["a"], "allow_fallbacks": True}})
        self.assertIsNone(lookup(history, req))

    def test_grid_truncates_long_labels_only_in_the_overview(self):
        tag = "provider/" + "x" * 70
        ledger.append([record(1, model="sample", provider="openrouter", route=tag,
                              served=tag, allowed_routes=[tag])])
        for width in (80, 120, 200):
            with self.subTest(width=width), patch("vectorprobe.knowledge.display.console",
                                                  return_value=Console(width=width, color_system=None)):
                text = self.show()
                row, = [s for s in text.splitlines() if "✓ 1" in s]
                self.assertIn("…", row)
                self.assertLessEqual(len(row.partition("✓")[0].strip().removeprefix("openrouter").strip()), 40)
                self.assertRegex(row, r"✓ 1 +· +· +·")
                self.assertLessEqual(len(row), min(width, 110))
        self.assertIn(tag, self.show("--model", "sample"))

    def test_arm_label_does_not_repeat_the_rejected_control(self):
        ledger.append([record(1, search=True, reasoning_controls={"thinking.type": "between_tools"}),
                       record(2, search=True, outcome="rejected", control="thinking.type",
                              reasoning_controls={"thinking.type": "disabled"})])
        rejected = self.show().split("Rejected settings")[1]
        self.assertEqual(rejected.count("thinking.type"), 1)
        self.assertRegex(rejected, r"reasoning off \+ search on +thinking.type = disabled")

    def test_terminal_widths_keep_identifiers_and_show_colored_outcomes(self):
        model = "sample-reasoner-01"
        ledger.append([record(1, model=model), record(2, "on", model=model, outcome="received_error"),
                       record(3, "on", True, model=model, outcome="rejected", control="reasoning.effort",
                              reasoning_controls={"reasoning.effort": "high"})])
        for width in (54, 80):
            with self.subTest(width=width), patch.dict(os.environ, TERM="xterm", COLUMNS=str(width)), \
                    patch("vectorprobe.terminal_display.interactive", return_value=True), \
                    redirect_stdout(StringIO()) as stream:
                os.environ.pop("NO_COLOR", None)
                self.assertEqual(main(["knowledge", "show"]), 0)
                self.assertEqual(main(["knowledge", "show", "--model", model]), 0)
                text = stream.getvalue()
                for code in ("32", "31", "33", "2"):
                    self.assertIn(f"\x1b[{code}m", text)
                self.assertNotIn("…", text)
                self.assertIn(model, text)
                self.assertIn("reasoning.effort = high", text)

    def test_details_keep_receipt_references_without_legacy_provider_messages(self):
        message = 'Unsupported "low". [red]\n' + "More. " * 40 + "\x1b[31m"
        refused = dict(outcome="rejected", control="reasoning_effort", message=message,
                       effort="low", generation={"reasoning_effort": "low"},
                       reasoning_controls={"completion_args.reasoning_effort": "low"})
        data = [record(1, usage=(604, 4)), record(2, usage=(691, 7)),
                record(3, "on", **refused), record(4, "on", True, **refused)]
        ledger.append(data + [record(5, provider="xai", model="other")])
        text = self.show()
        self.assertRegex(text, r"sample +reasoning on +reasoning_effort = low")
        self.assertEqual(text.count("reasoning_effort = low"), 1)
        self.assertNotIn("More.", text)
        for args in (("--provider", "openai"), ("--model", "sample")):
            details = self.show(*args)
            self.assertNotIn("other", details)
            self.assertIn("3 setups · 4 observations · 4 Feb", details)
            self.assertRegex(details, r"✓ 2 answers +2 Feb +648 / 691 +6 / 7")
            self.assertEqual(details.count("✗ 1 rejected"), 2)
            self.assertIn("Rejected: reasoning_effort = low", details)
            self.assertNotIn("More.", details)
            self.assertIn("See the campaign receipt", details)
            for row in data[2:]:
                self.assertIn(f"example-study · campaign bbbbbbbb · receipt {row['receipt']}", details)
        report = self.show("--model", "sample", "--json")
        self.assertNotIn("More.", report)
        for row in data[2:]:
            row["error"].pop("message")
        self.assertEqual(json.loads(report), dict(
            version=1, command="knowledge", action="show", observations=4, snapshots=[], snapshot_bytes=0,
            capabilities=list(rebuild(data).values()), recovered_incomplete_record=False))

    def rejected_location_views(self, profiles):
        self.enterContext(forbid_provider_key_reads())
        study = self.study(BASE + ROW + '[run]\ntransport="direct"\nweb_search=[true]\nreasoning=[false]\n' + profiles)
        cells = compile_plan(study).cells
        error = dict(code="unsupported_parameter", param="user_location", message="Unsupported user_location.")
        rows = [observation(cell, i, {"error": error}) for i, cell in enumerate(cells, 1)]
        self.assertEqual(ledger.append(rows), len(cells))
        with redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
            self.assertEqual(main(["validate", str(self.path)]), 0, err.getvalue())
        views = {"overview": self.show(), "detail": self.show("--model", cells[0].request["model"]),
                 "validate": out.getvalue()}
        sent = {row["condition"]["location"]: cell.request["wire"]["tools"][0]["user_location"]
                for row, cell in zip(rows, cells, strict=True)}
        return sent, views

    def test_rejected_locations_match_openai_requests_in_overview_detail_and_validation(self):
        locations, views = self.rejected_location_views('search_location=["none","city"]\n' + DEFINITIONS)
        self.assertEqual(set(locations), {"none", "city"})
        for sent in locations.values():
            expected = "user_location = " + json.dumps(sent, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            for view, text in views.items():
                with self.subTest(view=view, sent=sent):
                    self.assertIn(expected, text)

    def test_rejected_location_with_nonbreaking_space_round_trips_in_all_views(self):
        locations, views = self.rejected_location_views(
            'search_location=["south"]\n[search_locations.south]\ncity="São\\u00a0Paulo"\ncountry="BR"\n')
        sent = locations["south"]
        self.assertEqual(sent["city"], "São\u00a0Paulo")
        prefix = "user_location = "
        for view, text in views.items():
            with self.subTest(view=view):
                value, = [line.partition(prefix)[2] for line in text.splitlines() if prefix in line]
                self.assertEqual(json.loads(value), sent)

    def test_named_location_keeps_the_provider_encoding(self):
        for provider, model, nested in [("anthropic", "claude-haiku-4-5", None),
                                        ("openrouter", "qwen/qwen3.8-27b", "parameters"),
                                        ("xai", "grok-4.7", "web_search")]:
            with self.subTest(provider=provider):
                spec = configured(provider, model, 'search_location=["city"]\n')
                _, cell = compile_plan(self.study(spec)).cells
                tool, = cell.request["wire"]["tools"]
                sent = (tool[nested] if nested else tool)["user_location"]
                label = rejected_setting(scope(cell.request) | {"control": "user_location"})
                self.assertEqual(json.loads(label.removeprefix("user_location = ")), sent)

    def test_missing_message_is_not_reconstructed_and_default_arm_is_not_assumed_off(self):
        self.assertIn("0 observations", self.show())
        self.assertIn("No matching API observations", self.show("--provider", "gemini"))
        ledger.append([record(1, "provider_default", outcome="rejected", control="temperature",
                              generation={"temperature": 0})])
        text = self.show()
        self.assertIn("reasoning default", text)
        self.assertNotIn("reasoning off", text)
        self.assertIn("temperature = 0", text)
        self.assertIn("See the campaign receipt", self.show("--model", "sample"))

    def test_rejection_names_use_recorded_aliases_and_encoded_values_even_when_false_or_zero(self):
        for name, path, value in [
            ("reasoning_effort", "completion_args.reasoning_effort", "low"),
            ("reasoning_effort", "reasoning_effort", "EFFORT_NONE"),
            ("reasoning", "reasoning.effort", "none"),
            ("thinking.type", "thinking.type", "disabled"),
            ("thinkingLevel", "thinkingConfig.thinkingLevel", "HIGH"),
            ("thinking_budget", "thinkingConfig.thinkingBudget", 0),
            ("reasoning.enabled", "reasoning.enabled", False),
        ]:
            with self.subTest(name=name, path=path):
                condition = dict(reasoning_controls={path: value})
                expected = value if isinstance(value, str) else json.dumps(value)
                self.assertEqual(rejected_setting(dict(control=name, condition=condition)), f"{name} = {expected}")
        self.assertEqual(rejected_setting(dict(control="completion_args.max_tokens",
                                               condition={"generation": {"max_output_tokens": 30}})),
                         "completion_args.max_tokens = 30")
        legacy = model_setups([dict(condition=dict(reasoning="on", web_search=True))])
        self.assertEqual(list(rejection_rows(legacy)), [("reasoning on + search on", "")])
