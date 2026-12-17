"""Study and campaign terminal summaries, report files and JSON contracts."""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import sys
from threading import Event
from unittest.mock import Mock, patch

from tests.support import BASE, ROW, SECOND, STUDY_HEADER, StudyCase, forbid_provider_key_reads
from tests.support.campaigns import TestClock, image
from tests.support.openrouter import MODEL, public_listing
from vectorprobe.auth import protection
from vectorprobe.cli import main
from vectorprobe.cli_output import json_text
from vectorprobe.execution.adapter import fake_transport
from vectorprobe.planning.planner import compile_plan
from vectorprobe.providers.openrouter import catalog
from vectorprobe.terminal_display import DispatchProgress


class StudyOutputTests(StudyCase):
    def setUp(self):
        super().setUp()
        plan = compile_plan(self.study())
        self.run_id = plan.run_id
        self.model = plan.cells[0].request["model"]
        self.output = plan.study.output
        self.directory = self.output / self.run_id
        self.enterContext(forbid_provider_key_reads())
        self.enterContext(patch("vectorprobe.execution.runner.Clock", return_value=TestClock()))

    def cli(self, verb, *args, transport=fake_transport, code=0):
        with redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
            actual = main([verb, str(self.path), *args], transport=transport)
        self.assertEqual(actual, code, err.getvalue())
        return out.getvalue(), err.getvalue()

    def report(self, verb):
        if verb in ("validate", "estimate"):
            return self.output / f"{self.run_id[:16]}.{verb}.summary.json"
        return self.directory / f"{verb}.summary.json"

    def check_json(self, verb):
        path = self.report(verb)
        protection.check_private(path)
        saved = path.read_bytes()
        out, err = self.cli(verb, "--json")
        self.assertEqual(err, "")
        if verb == "resume":
            # An identical idle resume still has its own journal record.
            expected = json.loads(saved)
            expected["forecast"]["forecast_id"] += 1
            self.assertEqual(out, json_text(expected) + "\n")
        else:
            self.assertEqual(out.encode(), saved)
        self.assertEqual(path.read_bytes(), saved)
        data = json.loads(out)
        self.assertEqual((data["version"], data["command"], data["run_id"]), (1, verb, self.run_id))
        self.assertNotIn("Where do leaves", out)
        self.assertNotIn("Offline fixture response", out)
        return data

    def test_validate(self):
        text, err = self.cli("validate")
        self.assertEqual(err, "")
        self.assertIn("Validate · canopy", text)
        self.assertIn("1 cell = 1 query × 1 model × 1 condition × 1 repetition", text)
        self.assertIn("All new · offline fixture", text)
        self.assertRegex(text, rf"· Not tested +1 model +{self.model}")
        self.assertNotIn("Basis", text)
        self.assertIn(f"Details  {self.report('validate')}", text)
        data = self.check_json("validate")
        self.assertEqual(data["matrix"], dict(cells=1, queries=1, models=1, search_conditions=1,
                                              repetitions=1, reasoning_conditions=1))
        self.assertEqual(data["comparison"], dict(matched=0, kept=0, new=1, upgrades=0,
                                                  existing_search_off=0, existing_search_on=0))
        self.assertFalse(self.directory.exists())

    def test_estimate(self):
        text, err = self.cli("estimate")
        self.assertEqual(err, "")
        self.assertIn("Estimate · canopy", text)
        self.assertIn("1 call · offline fixture", text)
        self.assertRegex(text, r"total +1 +1 +0\.00 +0 of 1 +0")
        self.assertIn("Rule of thumb", text)
        self.assertIn("Upper bound     USD 0.62", text)
        self.assertNotIn("aggregate output heuristic", text)
        self.assertIn(f"Details  {self.report('estimate')}", text)
        selected = self.check_json("estimate")["pricing"]["selected"]
        self.assertEqual(selected["calls"], 1)
        self.assertEqual(selected["estimated_usd"], "0.00003310")
        self.assertEqual(selected["upper_usd"], "0.621000000")
        self.assertEqual(selected["prepared_calls"], 0)
        group, = selected["groups"]
        self.assertEqual(group["model"], "gpt-6-luna")
        self.assertEqual(group["known_subtotal_usd"], selected["estimated_usd"])
        self.assertEqual(group["upper_usd"], selected["upper_usd"])
        self.assertTrue(group["output_assumptions"])
        self.assertFalse(self.directory.exists())

    def test_run_and_idle_resume(self):
        run, progress = self.cli("run")
        self.assertEqual(progress, "")
        self.assertIn("Calls 1/1 (100%)  ✓ 1  ✗ 0  ⚠ 0  USD 0.00", run)
        self.assertIn("Run preflight · canopy", run)
        self.assertIn("Run · canopy · finished in", run)
        self.assertRegex(run, r"total +1 +1 +0 +0 +0 +0\.00")
        self.assertIn(f"Files  {self.directory}", run)
        self.assertIn("run.summary.json", run)
        data = json.loads(self.report("run").read_bytes())
        self.assertEqual(data["results"]["calls"], 1)
        self.assertEqual(data["results"]["counts"], {"answered": 1})
        for path in data["results"]["files"].values():
            self.assertTrue(Path(path).is_file())
        resume, err = self.cli("resume", transport=Mock(side_effect=AssertionError))
        self.assertEqual(err, "")
        self.assertIn("Resume · canopy · finished in", resume)
        self.assertRegex(resume, r"total +1 +1 +0 +0 +0 +0\.00")
        self.assertRegex(resume, r"This command +0 calls")
        self.assertNotIn("Calls ", resume)
        self.assertIn("resume.summary.json", resume)
        idle = self.check_json("resume")
        self.assertEqual(idle["results"]["calls"], 0)
        self.assertEqual(idle["results"]["counts"], {"answered": 1})
        self.assertEqual(idle["replacements"]["selected"], 0)

    def test_reasoning_skip_in_every_command_and_campaign_report(self):
        self.write(STUDY_HEADER + ROW + """
[run]
web_search = [true, false]
reasoning = [false]
repetitions = 20
[providers.openai]
models = ["gpt-6.2-sol"]
[providers.openai.model_settings."gpt-6.2-sol"]
skip = [{reasoning = false}]
""")
        reason = "Skipped by study TOML"
        target = dict(provider="openai", model="gpt-6.2-sol", status="skipped")
        expected = [dict(**target, count=20, location=location, cause_axis=["reasoning"], reason=reason,
                         condition=dict(reasoning="off", search=search, location=location, language="en"))
                    for search, location in (("on", "none"), ("off", None))]
        merged = dict(**target, count=40, cause={"reasoning": "off"}, reasons=[reason])
        lines = ["40 skipped cells in 1 group (all shown)",
                 "40 cells   openai/gpt-6.2-sol   reasoning off   skipped by study TOML"]
        never = Mock(side_effect=AssertionError("unexpected dispatch"))
        for verb in ("validate", "estimate", "run", "resume"):
            with self.subTest(verb=verb):
                text, err = self.cli(verb, transport=never)
                self.assertEqual(err, "")
                self.assertEqual([row.split(maxsplit=1)[1] for row in text.splitlines()
                                  if row.strip().startswith("Skipped")], lines)
                self.assertIn(self.report(verb).name, text)
                self.assertNotIn("provider said:", text)
                self.assertNotIn("disabled mode", text)
                report = json.loads(self.report(verb).read_bytes())
                self.assertCountEqual(report["unavailable"], expected)
                self.assertEqual(report["groups_by_cause"], [merged])
                if verb == "run":
                    # The second run matches the first admission instead of adding new jobs.
                    raw, err = self.cli("run", "--json", transport=never)
                    self.assertEqual(err, "")
                    data = json.loads(raw)
                else:
                    data = self.check_json(verb)
                self.assertCountEqual(data["unavailable"], expected)
                self.assertEqual(data["groups_by_cause"], [merged])
                if verb in ("run", "resume"):
                    self.assertCountEqual(data["results"]["issues"], expected)
                    self.assertEqual(data["results"]["calls"], 0)
        never.assert_not_called()
        for row in (self.directory / "results.jsonl").read_text("utf-8").splitlines():
            self.assertTrue({"condition", "cause_axis"}.isdisjoint(json.loads(row)))

    def test_model_warnings_are_local_and_do_not_skip_or_quote_the_provider(self):
        self.write(STUDY_HEADER + ROW + """
[run]
reasoning = [false]
[providers.openai]
models = ["gpt-6.2-sol"]
""")
        for verb in ("validate", "estimate", "run"):
            text, _ = self.cli(verb)
            self.assertNotIn("Vectorprobe expects:", text)
            self.assertNotIn("Unsupported", text)
            self.assertIn("Not tested", text)
            self.assertNotIn("Skipped", text)
            self.assertNotIn("provider said:", text)
            data = json.loads(self.report(verb).read_bytes())
            self.assertEqual(data["eligible_calls"], 1)
            self.assertEqual(data["unavailable"], [])
            self.assertEqual(data["unconfirmed"][0]["cause_axis"], ["reasoning"])
        self.assertEqual(data["results"]["counts"], {"answered": 1})

    def test_grouping_ignores_language_and_location_unless_they_are_causes(self):
        self.write(STUDY_HEADER + ROW + SECOND + """
[run]
reasoning = [false]
web_search = [true, false]
search_location = ["none", "co"]
repetitions = 2
[search_locations.co]
country = "CO"
[providers.anthropic]
models = ["claude-opus-5-5", "claude-sonnet-5-5"]
[providers.anthropic.model_settings."claude-opus-5-5"]
skip = [{reasoning = false}]
[providers.anthropic.model_settings."claude-sonnet-5-5"]
skip = [{reasoning = false, web_search = true}]
""")
        for verb in ("estimate", "run", "resume"):
            with self.subTest(verb=verb):
                text, _ = self.cli(verb)
                self.assertIn("20 skipped cells in 2 groups (all shown)", text)
                self.assertIn("12 cells   anthropic/claude-opus-5-5   reasoning off   skipped by study TOML", text)
                self.assertIn("8 cells   anthropic/claude-sonnet-5-5   reasoning off and web search on   skipped by study TOML", text)
                self.assertNotIn("[", text)
                report = json.loads(self.report(verb).read_bytes())
                self.assertEqual([g["count"] for g in report["groups_by_cause"]], [12, 8])
                groups = report["unavailable"]
                self.assertEqual(len(groups), 10)
                for item in groups:
                    self.assertEqual(item["count"], 2)
                    expected = ["reasoning", "search"] if "sonnet" in item["model"] else ["reasoning"]
                    self.assertEqual(item["cause_axis"], expected)
                self.assertEqual({item["condition"]["language"] for item in groups}, {"en", "es"})
                self.assertEqual({item["condition"]["location"] for item in groups}, {None, "none", "co"})

    def test_largest_skips_and_full_report_for_each_command(self):
        self.write(STUDY_HEADER + ROW + """
[run]
reasoning = [false]
web_search = [true, false]
[providers.anthropic]
models = ["claude-sonnet-5-5", "claude-opus-5-5"]
[providers.openai]
models = ["gpt-6.2-sol"]
[providers.gemini]
models = ["gemini-4-neon", "gemini-4-argon", "gemini-4-hydrogen"]
[providers.mistral]
models = ["test-a", "test-b", "test-c", "test-d", "test-e", "test-f"]
[providers.anthropic.model_settings."claude-sonnet-5-5"]
skip = [{web_search = true}]
[providers.anthropic.model_settings."claude-opus-5-5"]
skip = true
[providers.openai.model_settings."gpt-6.2-sol"]
skip = true
[providers.gemini.model_settings."gemini-4-neon"]
skip = true
[providers.gemini.model_settings."gemini-4-argon"]
skip = true
[providers.gemini.model_settings."gemini-4-hydrogen"]
skip = true
""")
        for verb in ("validate", "estimate", "run", "resume"):
            with self.subTest(verb=verb):
                text, _ = self.cli(verb)
                self.assertIn("11 skipped cells in 6 groups (largest 5 shown)", text)
                self.assertNotIn("1 cell   anthropic/claude-sonnet-5-5", text)
                self.assertIn("1 skipped cell in 1 more group", text)
                self.assertNotIn("not yet verified", text)
                if verb != "resume":
                    self.assertIn("Not tested", text)
                if verb in ("run", "resume"):
                    self.assertRegex(text, r"total +13 +13 +0 +0 +0 +0\.00")
                self.assertNotIn("provider said:", text)
                self.assertEqual(text.count(self.report(verb).name), 1)
                data = json.loads(self.report(verb).read_bytes())
                self.assertEqual(len(data["unavailable"]), 11)
                self.assertEqual([g["count"] for g in data["groups_by_cause"]], [2] * 5 + [1])
                if verb != "resume":
                    self.assertEqual(len(data["unconfirmed"]), 12)
                    self.assertEqual(data["capabilities"], dict(supported=1, unsupported=0, unverified=12, skipped=11))
                    self.assertEqual(data["eligible_calls"], 13)

    def test_distinct_restrictions_and_generation_controls(self):
        cases = [
            ('[providers.gemini]\nmodels=["gemini-3.5-flash-lite"]\n[run]\nreasoning=[false]\n'
             'web_search=[true]\nsearch_location=["co"]\n[search_locations.co]\ncountry="CO"',
             {"location": "co", "reasoning": "off"}),
            ('[providers.openai]\nmodels=["gpt-5"]\ngeneration.reasoning_effort="minimal"\n'
             '[run]\nweb_search=[true]', {"search": "on", "reasoning_effort": "minimal"}),
            ('[providers.openai]\nmodels=["gpt-6-luna"]\nregion="other"', {"region": "other"}),
            ('[providers.openai]\nmodels=["gpt-6-luna"]\ngeneration.temperature=0.4\n'
             '[run]\nreasoning=[true]', {"reasoning": "on", "temperature": 0.4}),
        ]
        for settings, causes in cases:
            with self.subTest(causes=causes):
                self.write(STUDY_HEADER + ROW + settings)
                if "region" in causes or "location" in causes:
                    _, err = self.cli("validate", code=2)
                    for key, value in causes.items():
                        self.assertIn(f"{key} = {value}", err)
                    continue
                text, _ = self.cli("validate")
                self.assertNotIn("Vectorprobe expects:", text)
                item, = self.check_json("validate")["unconfirmed"]
                self.assertEqual(item["cause_axis"], list(causes))
                for key, value in causes.items():
                    self.assertEqual(item["condition"][key], value)

    def test_mapping_failure_keeps_independent_location_causes(self):
        study = STUDY_HEADER + ROW + """
[run]
transport = "fake"
web_search = [true]
search_location = ["co"]
[search_locations.co]
country = "CO"
"""
        gemini = '[providers.gemini]\nmodels=["gemini-2.5-flash-lite"]\n'
        gateway = f'[providers.openrouter]\nmodels=["{MODEL}"]\nsearch.engine="exa"\n'
        endpoint = "https://generativelanguage.googleapis.com/other"
        catalog.refresh(self.path, [MODEL], fetch=public_listing().__getitem__)
        cases = [
            (gemini + 'region="other"', {"region": "other", "location": "co"}),
            (gemini + f'endpoint="{endpoint}"', {"endpoint": endpoint, "location": "co"}),
            (gateway + 'region="other"', {"region": "other", "location": "co", "search": "on", "engine": "exa"}),
        ]
        for settings, causes in cases:
            with self.subTest(settings=settings):
                self.write(study + settings)
                _, err = self.cli("validate", code=2)
                self.assertIn("The direct mapping requires its default endpoint, API version and route", err)
                for key, value in causes.items():
                    self.assertIn(f"{key} = {value}", err)

    def test_unidentified_skip_and_refusal_are_not_attributed_to_search(self):
        self.write(BASE + ROW + "[run]\nweb_search=[true]\n")
        placeholder = dict(adapter="unimplemented/1", operation=None, wire=None, capability_reason="No offline mapping")
        with patch("vectorprobe.planning.planner.offline_mapping", return_value=placeholder):
            text, _ = self.cli("validate")
            item, = self.check_json("validate")["unavailable"]
        self.assertIn("1 cell   openai/gpt-6-luna   not yet verified: No offline mapping\n", text)
        self.assertNotIn("web search", text)
        self.assertEqual(item["cause_axis"], [])
        msg = {"type": "message", "content": [{"type": "refusal", "refusal": "Unable to answer"}]}
        transport = Mock(return_value={"status": "completed", "output": [msg]})
        text, progress = self.cli("run", transport=transport)
        self.assertEqual(progress, "")
        self.assertIn("✓ 0  ✗ 0  ⚠ 1", text)
        for output in (text, self.cli("resume")[0]):
            self.assertRegex(output, r"total +1 +0 +0 +0 +1 +0\.00")
            self.assertNotIn("Rejected settings", output)
            self.assertNotIn("Skipped", output)
        data = self.check_json("resume")
        self.assertEqual(data["unavailable"], [])
        issue, = data["results"]["issues"]
        self.assertEqual(issue["cause_axis"], [])
        self.assertEqual(issue["condition"]["search"], "on")
        transport.assert_called_once()

    def test_explicit_language_rejection_is_grouped_by_requested_language(self):
        self.write(BASE + ROW + SECOND)
        message = 'Unsupported  language "es"\n' + "Long message. " * 8
        failure = {"error": {"param": "language", "message": message}}
        text, _ = self.cli("run", transport=Mock(return_value=failure), code=1)
        for output in (text, self.cli("resume", code=1)[0]):
            for language in ("en", "es"):
                self.assertIn(f"language = {language} (provider said: {json.dumps(message)})", output)
        raw, _ = self.cli("resume", "--json", code=1)
        issues = json.loads(raw)["results"]["issues"]
        self.assertEqual([item["condition"]["language"] for item in issues], ["en", "es"])
        self.assertTrue(all(item["cause_axis"] == ["language"] for item in issues))

    def test_strict_preflight_refusals_name_the_setting_before_admission(self):
        direct = STUDY_HEADER + ROW + """
[run]
transport = "direct"
web_search = [true]
[providers.mistral]
models = ["mistral-small-2603"]
search.tool_version = "alternate"
"""
        self.write(direct)
        for verb in ("validate", "estimate", "run"):
            with self.subTest(verb=verb):
                text, err = self.cli(verb, code=2)
                self.assertEqual(text, "")
                self.assertIn("search = on", err)
                self.assertIn("tool_version = alternate", err)
                self.assertFalse(self.output.exists())

    def test_gateway_explicit_skips_and_retained_cells_on_a_later_run(self):
        spec = STUDY_HEADER + ROW + f"""
[run]
reasoning = [true]
web_search = [true]
[providers.openrouter]
models = ["{MODEL}"]
search.engine = "native"
[providers.openrouter.model_settings."{MODEL}"]
skip = [{{web_search = true}}]
"""
        catalog.refresh(self.write(spec), [MODEL], fetch=public_listing().__getitem__)
        never = Mock(side_effect=AssertionError("unexpected dispatch"))
        self.cli("run", transport=never)
        self.write(spec.replace(ROW, SECOND))
        text, _ = self.cli("run", transport=never)
        self.assertEqual(text.count("web search on   skipped by study TOML"), 2)
        self.assertIn("Retained", text)
        self.assertNotIn("[language", text)
        data = json.loads(self.report("run").read_bytes())
        self.assertEqual(len(data["unavailable"]), 1)
        issues = data["results"]["issues"]
        self.assertEqual([item["condition"]["language"] for item in issues], ["en", "es"])
        self.assertTrue(all(item["cause_axis"] == ["search"] for item in issues))
        never.assert_not_called()

    def test_json_is_one_document_and_has_no_terminal_or_report_side_effects(self):
        for verb in ("validate", "estimate", "run", "resume"):
            with self.subTest(verb=verb):
                out, err = self.cli(verb, "--json")
                data = json.loads(out)
                self.assertEqual(data["command"], verb)
                self.assertEqual(err, "")
                self.assertFalse(self.report(verb).exists())
                if verb in ("validate", "estimate"):
                    self.assertFalse(self.output.exists())
                else:
                    self.assertEqual(data["results"]["counts"], {"answered": 1})
                    self.assertEqual(data["results"]["calls"], int(verb == "run"))
                    self.assertNotIn("Where do leaves", out)

    def test_progress_during_dispatch_and_grouped_failures(self):
        self.write(BASE + ROW + SECOND + "[operations]\nmax_in_flight=1\n")
        seen, rendered = [], Event()
        checkpoint = DispatchProgress._checkpoint

        def signal(progress):
            checkpoint(progress)
            rendered.set()

        def error(wire):
            if seen:
                rendered.wait(5)
            seen.append(sys.stdout.getvalue())
            return {"status": "failed", "error": {"code": "bad", "message": "invalid\ninput\x1b[0m"}}

        with patch.object(DispatchProgress, "_checkpoint", signal):
            out, err = self.cli("run", transport=error, code=1)
        self.assertNotIn("Calls ", seen[0])
        self.assertIn("Calls 1/2 (50%)  ✓ 0  ✗ 1", seen[1])
        self.assertEqual(err, "")
        self.assertIn("2 openai provider error", out)
        self.assertEqual(out.count(r"invalid\ninput\u001b[0m"), 1)
        self.assertNotIn("\x1b", out)
        report = json.loads(self.report("run").read_bytes())
        self.assertEqual(report["results"]["issues"][0]["count"], 2)
        self.assertEqual(report["results"]["issues"][0]["reason"], "Provider returned an error")
        self.assertNotIn(r"invalid\ninput", json.dumps(report))

    def test_growth_and_read_only_json_preview_preserve_the_campaign(self):
        self.cli("run")
        saved = image(self.directory)
        self.write(BASE + ROW + SECOND)
        out, _ = self.cli("estimate", "--json")
        data = json.loads(out)
        self.assertEqual(data["comparison"]["matched"], 1)
        self.assertEqual(data["pricing"]["selected"]["calls"], 1)
        self.assertEqual(image(self.directory), saved)

    def test_damaged_summary_and_hard_links_are_never_overwritten(self):
        self.cli("estimate")
        path = self.report("estimate")
        content = path.read_bytes()
        other = self.root / "copy.json"
        os.link(path, other)
        self.cli("estimate", "--runs", "3", code=2)
        self.assertEqual(other.read_bytes(), content)
        other.unlink()
        path.write_bytes(b"unrelated file")
        self.cli("estimate", code=2)
        self.assertEqual(path.read_bytes(), b"unrelated file")

    def test_closed_progress_stream_does_not_interrupt_dispatch(self):
        self.write(BASE + ROW + SECOND + "[operations]\nmax_in_flight=1\n")
        closed = StringIO()
        closed.close()
        with redirect_stderr(closed), redirect_stdout(StringIO()) as out:
            code = main(["run", str(self.path)], transport=fake_transport)
        self.assertEqual(code, 0)
        self.assertRegex(out.getvalue(), r"total +2 +2 +0 +0 +0 +0\.00")
        report = json.loads(self.report("run").read_bytes())
        self.assertEqual(report["results"]["calls"], 2)

    def test_post_dispatch_report_failure_preserves_results_and_exit_status(self):
        send = Mock(side_effect=fake_transport)
        with patch("vectorprobe.study_commands.save_summary", side_effect=OSError("write failed")):
            out, _ = self.cli("run", transport=send)
        self.assertIn("Results saved", out)
        self.assertIn("write failed", out)
        self.assertFalse(self.report("run").exists())
        self.assertTrue((self.directory / "results.jsonl").exists())
        self.cli("resume", transport=send)
        send.assert_called_once()
