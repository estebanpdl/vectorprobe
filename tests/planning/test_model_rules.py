"""Dated advice, per-study overrides and exclusions at the planner boundary."""

import json
from unittest.mock import Mock, patch

from vectorprobe.configuration.schema import StudyError
from vectorprobe.execution.adapter import fake_transport
from vectorprobe.execution.runner import publish, resume
from vectorprobe.model_metadata import rules
from vectorprobe.planning.planner import compile_plan
from tests.support import StudyCase
from tests.support.campaigns import records, silent
from tests.support.reasoning import study_text


class ModelRulesTests(StudyCase):
    def test_every_provider_and_model_entry_has_a_date_and_source(self):
        self.assertEqual(len(rules.catalog()["providers"]), 6)
        for provider in rules.catalog()["providers"].values():
            for entry in [provider, *provider["models"]]:
                self.assertTrue(entry["source"].startswith("https://"))
                self.assertRegex(entry["date"], r"^\d{4}-\d{2}-\d{2}$")

    def test_provider_receipt_stays_in_the_catalog(self):
        data = json.loads(rules.RULE_FILE.read_text("utf-8"))
        provider = data["providers"]["anthropic"]
        provider["receipt"] = "Provider calibration"
        path = self.root / "rules.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        self.enterContext(patch.object(rules, "RULE_FILE", path))
        for cached in (rules.catalog, rules._matches):
            cached.cache_clear()
            self.addCleanup(cached.cache_clear)

        self.assertEqual(rules.catalog()["providers"]["anthropic"]["receipt"], provider["receipt"])
        for model, override, off_search in (
            ("claude-sonnet-5-5", None, "between_tools"),
            ("example-model", None, None),
            ("claude-sonnet-5-5", {"inherit": False}, None),
        ):
            with self.subTest(model=model, override=override):
                resolved = rules.resolve("anthropic", model, override)
                self.assertEqual(resolved["controls"], provider["controls"])
                self.assertEqual(resolved.get("off_search"), off_search)
                self.assertNotIn("receipt", resolved)

    def test_family_expectations_can_be_replaced_for_one_model(self):
        base = study_text("openai", "gpt-4o", [True])
        original, = compile_plan(self.study(base)).cells
        self.assertEqual(original.admission.capability, "unverified")
        self.assertEqual(original.request["wire"]["reasoning"], {"effort": "medium"})
        config = base + """[providers.openai.model_settings."gpt-4o".rules]
inherit = false
default_enabled = true
on = "omit"
off = "none"
date = 2026-01-01
source = "Study specification"
"""
        amended, = compile_plan(self.study(config)).cells
        self.assertEqual(amended.admission.capability, "supported")
        self.assertNotIn("reasoning", amended.request["wire"])
        self.assertEqual(amended.request["reasoning"]["source"], "Study specification")
        self.assertEqual(amended.request["reasoning"]["date"], "2026-01-01")
        self.assertEqual(compile_plan(self.study(base)).cells[0], original)

    def test_search_warning_preserves_a_concrete_off_control_and_its_origin(self):
        config = study_text("anthropic", "example-model", [False], """
web_search = [true]
[defaults.generation]
max_output_tokens = 4096
[providers.anthropic.model_settings."example-model".rules]
off_search = "unsupported"
""")
        for off, control, origin in (("between_tools", "between_tools", "documented assignment"),
                                     ("unsupported", "disabled", "generic provider control"),
                                     ("unverified", "disabled", "generic provider control"),
                                     ("omit", "disabled", "generic provider control")):
            with self.subTest(off=off):
                cell, = compile_plan(self.study(config + f'off = "{off}"')).cells
                self.assertTrue(cell.dispatchable)
                self.assertEqual(cell.admission.capability, "unverified")
                self.assertEqual(cell.request["wire"]["thinking"], {"type": control})
                policy = cell.request["reasoning"]
                self.assertEqual(policy["origins"]["thinking.type"], origin)
                self.assertEqual(policy["eligibility"]["provenance"]["source_kind"], "study TOML")

    def test_search_warning_does_not_replace_the_model_off_source(self):
        config = study_text("anthropic", "claude-sonnet-5-5", [False], """
web_search = [true]
[providers.anthropic.model_settings."claude-sonnet-5-5".rules]
off_search = "unsupported"
source = "Study pilot"
""")
        cell, = compile_plan(self.study(config)).cells
        policy = cell.request["reasoning"]
        self.assertEqual(cell.request["wire"]["thinking"], {"type": "between_tools"})
        self.assertEqual(policy["date"], "2026-12-15")
        self.assertEqual(policy["eligibility"]["provenance"]["source"], "Study pilot")
        self.assertIsNone(policy["eligibility"]["provenance"]["date"])

    def test_a_listed_control_or_effort_is_advisory(self):
        config = study_text("mistral", "mistral-small-2603", [True], """
[providers.mistral.model_settings."mistral-small-2603"]
reasoning_on.reasoning_effort = "low"
""")
        for extra in ("", "rules.controls = []"):
            with self.subTest(extra=extra):
                cell, = compile_plan(self.study(config + extra)).cells
                self.assertEqual(cell.admission.capability, "unverified")
                self.assertEqual(cell.request["wire"]["completion_args"]["reasoning_effort"], "low")
                self.assertTrue(cell.dispatchable)

    def test_unlisted_gateway_model_has_no_invented_pin_or_zdr(self):
        for fallback in [False, True]:
            config = study_text("openrouter", "vendor/new-model", [False, True], f"""
[providers.openrouter.model_settings."vendor/new-model"]
allow_fallbacks = {str(fallback).lower()}
""")
            plan = compile_plan(self.study(config))
            for cell in plan.cells:
                self.assertEqual(cell.admission.capability, "unverified")
                self.assertEqual(cell.request["wire"]["provider"],
                                 {"require_parameters": True, "allow_fallbacks": fallback})
            with self.assertRaises(StudyError):
                compile_plan(self.study(config.replace("[providers.openrouter]", "[providers.openrouter]\nzdr=true")))
        send = Mock(side_effect=fake_transport)
        self.assertEqual(publish(plan, send, silent), {"answered": 2})
        self.assertTrue(all(r["route_evidence"] != "mismatch" for r in records(plan.study.output / plan.run_id)))

    def test_explicit_exclusion_is_never_overridden_by_retry(self):
        config = study_text("openai", "future-model", [False, True], """
web_search = [false, true]
[providers.openai.model_settings."future-model"]
skip = [{reasoning = false, web_search = true}, {reasoning = true}]
""")
        plan = compile_plan(self.study(config))
        send = Mock(side_effect=fake_transport)
        expected = {"answered": 1, "skipped": 3}
        self.assertEqual(publish(plan, send, silent), expected)
        directory = plan.study.output / plan.run_id
        self.assertEqual(resume(directory, send, silent, retry_unsupported=True)[1], expected)
        self.assertEqual(send.call_count, 1)
        self.assertEqual([r["attempt_count"] for r in records(directory) if r["status"] == "skipped"], [0] * 3)
        whole = compile_plan(self.study(config.split("skip =")[0].replace("[run]", '[run]\nkey="all"') + "skip = true"))
        self.assertFalse(any(cell.dispatchable for cell in whole.cells))

    def test_malformed_study_advice_and_skips_fail_validation(self):
        config = study_text("openai", "future-model", [True], '[providers.openai.model_settings."future-model"]\n')
        for invalid in ('rules.on = "none"', 'rules.off = "zero"', 'rules.levels = 1', 'rules.date = "yesterday"',
                        'skip = []', 'skip = [{}]', 'skip = [{web_search = "off"}]', 'skip = [{wrong = true}]'):
            with self.subTest(invalid=invalid), self.assertRaises(StudyError):
                self.study(config + invalid)
