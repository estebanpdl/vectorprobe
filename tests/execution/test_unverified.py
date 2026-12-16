"""Coverage, durable attempts, and campaign-specific parameter rejections."""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from unittest.mock import Mock, patch

from vectorprobe.cli import main
from vectorprobe.execution.adapter import TransportReceipt, fake_transport
from vectorprobe.execution.campaign import preview
from vectorprobe.execution.runner import publish, resume
from vectorprobe.planning.planner import compile_plan
from vectorprobe.providers.openrouter import catalog
from vectorprobe.configuration.schema import StudyError
from tests.support import StudyCase, forbid_provider_key_reads
from tests.support.campaigns import Interrupted, interrupt, records, silent
from tests.support.openrouter import ENABLED, MODEL, PREFERRED, endpoint
from tests.support.reasoning import study_text


MODEL_ID = "example-unknown-reasoner"
STUDY = study_text("mistral", MODEL_ID, [False, True])


class UnverifiedTests(StudyCase):
    def cli(self, verb, *, send=fake_transport, code=0):
        with redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err, forbid_provider_key_reads():
            actual = main([verb, str(self.path)], transport=send)
        self.assertEqual(actual, code, err.getvalue())
        return out.getvalue()

    def test_unconfirmed_controls_are_priced_sent_and_reported_verbatim(self):
        plan = compile_plan(self.study(STUDY))
        directory = plan.study.output / plan.run_id
        for verb in ("validate", "estimate"):
            text = self.cli(verb)
            self.assertIn("Not tested", text)
            self.assertIn(MODEL_ID, text)
            self.assertNotIn("Skipped", text)
            path = plan.study.output / f"{plan.run_id[:16]}.{verb}.summary.json"
            report = json.loads(path.read_bytes())
            self.assertEqual(report["capabilities"], dict(supported=0, unsupported=0, unverified=2))
            self.assertEqual(report["eligible_calls"], 2)
            self.assertEqual(report["unverified_calls"], 2)
            self.assertEqual(report["unavailable"], [])
            self.assertEqual(report["groups_by_cause"], [])
            self.assertEqual({g["condition"]["reasoning"] for g in report["unconfirmed"]}, {"on", "off"})
            self.assertTrue(all(g["source"].startswith("https://") and g["date"] for g in report["unconfirmed"]))
            if verb == "estimate":
                self.assertEqual(report["pricing"]["selected"]["calls"], 2)
        message = '  Unsupported reasoning_effort  "none"\nDétail\u00a0— 試験  '
        error = {"message": message, "code": 4001, "type": "invalid_request_error"}

        def reply(wire):
            if wire["completion_args"]["reasoning_effort"] == "none":
                return TransportReceipt(error, 400)
            return fake_transport(wire)

        send = Mock(side_effect=reply)
        for verb in ("run", "resume"):
            text = self.cli(verb, send=send, code=1)
            self.assertNotIn("Skipped", text)
            self.assertRegex(text, r"total +2 +1 +0 +1 +0 +0\.00")
            self.assertNotIn("Rejected settings", text)
            self.assertIn(json.dumps(message, ensure_ascii=False).replace("\u00a0", r"\u00a0"), text)
            report = json.loads((directory / f"{verb}.summary.json").read_bytes())
            self.assertEqual(report["results"]["counts"], {"received_error": 1, "answered": 1})
            self.assertEqual(report["results"]["unverified_attempted"], 2)
            self.assertEqual(report["results"]["calls"], 2 if verb == "run" else 0)
            off, on = records(directory)
            self.assertEqual([r["attempt_count"] for r in (off, on)], [1, 1])
            self.assertEqual(off["capability"], "unverified")
            self.assertIsNone(off["rejected_control"])
            self.assertEqual(off["provider_error_message"], message)
            self.assertEqual(off["provider_error_code"], 4001)
            self.assertEqual(off["provider_error_type"], error["type"])
            self.assertEqual(off["raw_response"], error)
            self.assertEqual(on["answer"], "Offline fixture response.")
            self.assertEqual(records(directory, "attempts.jsonl")[0]["provider_error_message"], message)
        self.assertEqual([call.args[0]["completion_args"] for call in send.call_args_list],
                         [{"reasoning_effort": "none"}, {"reasoning_effort": "high"}])
        self.assertNotIn("will be attempted", self.cli("validate"))

    def test_only_an_explicit_rejection_holds_back_the_same_arm_in_this_campaign(self):
        plan = compile_plan(self.study(STUDY + "repetitions=2"))
        directory = plan.study.output / plan.run_id

        def respond(wire):
            off = wire["completion_args"]["reasoning_effort"] == "none"
            error = {"code": "unsupported_parameter" if off else "invalid_request_error",
                     "param": "completion_args.reasoning_effort", "message": "Original  provider wording."}
            return TransportReceipt(error, 400)

        send = Mock(side_effect=respond)
        self.assertEqual(publish(plan, send, silent), {"received_error": 3, "unsupported": 1})
        summary_text = self.cli("resume", send=send, code=1)
        self.assertIn("Rejected settings", summary_text)
        self.assertIn('reasoning off   1   "Original  provider wording."', summary_text)
        self.assertRegex(summary_text, r"total +3 +0 +1 +2 +0 +0\.00")
        self.assertIn("--retry-unsupported", summary_text)
        rows = records(directory)
        first, skipped = [row for row in rows if not row["reasoning_requested"]]
        self.assertEqual(first["status"], "received_error")
        self.assertEqual(skipped["status"], "unsupported")
        self.assertIn(first["attempt_id"], skipped["capability_reason"])
        self.assertEqual(skipped["attempt_count"], 0)
        self.assertIsNone(skipped["provider_error_message"])
        self.assertEqual(records(directory), rows)
        self.assertEqual(send.call_count, 3)
        grown = compile_plan(self.study(STUDY + "repetitions=3"))
        text = self.cli("estimate")
        self.assertIn("1 call · offline fixture", text)
        view = preview(grown)
        self.assertEqual(sum(view.dispatchable(c) for c in view.additions), 1)
        with redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()), forbid_provider_key_reads():
            exit_code = main(["resume", str(directory), "--retry-unsupported"], transport=fake_transport)
        self.assertEqual(exit_code, 1)
        self.assertIn("after earlier capability rejections", out.getvalue())
        summary = json.loads((directory / "resume.summary.json").read_bytes())
        self.assertEqual(summary["results"]["counts"], {"received_error": 2, "answered": 2})
        retried = records(directory, "attempts.jsonl")
        self.assertEqual(len(retried), 5)
        linked = [r for r in retried if r["resend_of_attempt_id"]]
        self.assertEqual([r["resend_of_attempt_id"] for r in linked], [first["attempt_id"]])
        self.assertEqual(len(preview(grown).rejections.rejected), 0)
        fresh = compile_plan(self.study(STUDY + 'key="fresh"'))
        self.assertEqual(publish(fresh, fake_transport, silent), {"answered": 2})

    def test_interrupted_and_legacy_unverified_jobs_resume_with_a_wire_only(self):
        placeholder = dict(adapter="unimplemented/1", operation=None, wire=None)
        with patch("vectorprobe.planning.planner.offline_mapping", return_value=placeholder):
            prior = compile_plan(self.study(STUDY))
            self.assertEqual(publish(prior, Mock(side_effect=AssertionError), silent), {"unverified": 2})
        send = Mock(side_effect=fake_transport)
        self.assertEqual(resume(self.path, send, silent)[1], {"unverified": 2})
        current = compile_plan(self.study(STUDY))
        self.assertEqual(len(preview(current).upgrades), 2)
        self.assertEqual(publish(current, send, silent), {"pending": 2})
        with self.assertRaises(Interrupted):
            resume(self.path, send, silent, fault=interrupt("after_prepared"))
        send.assert_not_called()
        self.assertEqual(resume(self.path, send, silent)[1], {"answered": 2})
        self.assertEqual(send.call_count, 2)
        self.assertEqual([r["job_id"] for r in records(current.study.output / current.run_id)],
                         [c.admission.job_id for c in prior.cells])

    def test_unknown_gateway_switch_and_mandatory_reasoning_in_a_fallback_pool(self):
        for meta, expected in (({}, {"answered": 2}), ({"mandatory": True}, {"answered": 2})):
            with self.subTest(metadata=meta):
                tag = endpoint(PREFERRED, "Vendor A", reasoning=meta)
                entry = dict(input=["text"], output=["text"], source="https://example.org", endpoints=[tag])
                data = dict(format=1, retrieved_at="2026-11-01T00:00:00Z", models={MODEL: entry})
                catalog.sidecar(self.path).write_text(json.dumps(data), "utf-8")
                config = ENABLED.replace('transport="direct"', f'key="test-{len(meta)}"\nreasoning=[false,true]')
                plan = compile_plan(self.study(config))
                text = self.cli("validate")
                self.assertNotIn("(OpenRouter snapshot 2026-11-01)", text)
                self.assertNotIn(entry["source"], text)
                self.assertNotIn("provider said:", text)
                path = plan.study.output / f"{plan.run_id[:16]}.validate.summary.json"
                entries = json.loads(path.read_bytes())["unconfirmed"]
                self.assertTrue(entries)
                self.assertTrue(all(e["source"] == entry["source"] and e["date"] == "2026-11-01" for e in entries))
                send = Mock(side_effect=fake_transport)
                self.assertEqual(publish(plan, send, silent), expected)
                self.assertEqual(send.call_count, expected["answered"])
                if not meta:
                    self.assertEqual([c.args[0]["reasoning"] for c in send.call_args_list],
                                     [{"enabled": False}, {"enabled": True}])
                else:
                    self.assertEqual(plan.cells[0].admission.capability, "unverified")
                    self.assertEqual(plan.cells[0].request["wire"]["reasoning"], {"enabled": False})

    def check_warning(self, config, kind, source, date, message):
        plan = compile_plan(self.study(config))
        text = self.cli("validate")
        self.assertNotIn(message, text)
        self.assertNotIn(f"({kind} {date})", text)
        self.assertNotIn(source, text)
        self.assertNotIn("provider said:", text)
        path = plan.study.output / f"{plan.run_id[:16]}.validate.summary.json"
        warning, = json.loads(path.read_bytes())["unconfirmed"]
        self.assertIn(message, warning["reason"])
        self.assertEqual((warning["source_kind"], warning["source"], warning["date"]), (kind, source, date))

    def test_unrelated_study_rule_does_not_relabel_a_snapshot_warning(self):
        tag = endpoint(PREFERRED, "Vendor A", reasoning={"mandatory": True})
        entry = dict(input=["text"], output=["text"], source="https://example.org/endpoints", endpoints=[tag])
        data = dict(format=1, retrieved_at="2026-11-01T00:00:00Z", models={MODEL: entry})
        catalog.sidecar(self.path).write_text(json.dumps(data), "utf-8")
        config = ENABLED.replace('transport="direct"', "reasoning=[false]")
        override = '\nrules.temperature_max=1\nrules.date=2026-11-04\nrules.source="https://example.org/limits"\n'
        self.check_warning(config + override, "OpenRouter snapshot", entry["source"], "2026-11-01",
                           "reasoning off may be rejected")

    def test_native_search_rejection_cites_the_listing_or_the_rule_that_filled_its_gap(self):
        tag = endpoint(PREFERRED, "Vendor A", native_web_search=False)
        entry = dict(input=["text"], output=["text"], source="https://example.org/endpoints", endpoints=[tag])
        data = dict(format=1, retrieved_at="2026-11-01T00:00:00Z", models={MODEL: entry})
        config = ENABLED.replace("web_search=[false]", "web_search=[true]").replace('transport="direct"', "")
        config += '\nrules.native_search=false\nrules.date=2026-11-04\nrules.source="https://example.org/native"\n'
        config += '[providers.openrouter.search]\nengine="native"\n'
        message = "does not support native web search"
        catalog.sidecar(self.path).write_text(json.dumps(data), "utf-8")
        self.check_warning(config, "OpenRouter snapshot", entry["source"], "2026-11-01", message)
        del tag["native_web_search"]
        catalog.sidecar(self.path).write_text(json.dumps(data), "utf-8")
        self.check_warning(config, "study TOML", "https://example.org/native", "2026-11-04", message)

    def test_unlisted_model_cites_the_searched_snapshot(self):
        config = study_text("openrouter", "example/absent-model", None, "web_search=[false]\n")
        bundled = catalog.read_snapshot(catalog.BUNDLED)
        self.check_warning(config, "OpenRouter snapshot", bundled["sources"][0], bundled["retrieved_at"][:10],
                           "Model absent from snapshot")
        data = dict(format=1, retrieved_at="2026-10-31T00:00:00Z", sources=["https://example.org/models"], models={})
        catalog.sidecar(self.path).write_text(json.dumps(data), "utf-8")
        self.check_warning(config, "OpenRouter snapshot", data["sources"][0], "2026-10-31",
                           "Model absent from snapshot")

    def test_generation_warning_cites_the_rule_that_supplied_the_limit(self):
        config = study_text("openai", "example-model", None, """
[providers.openai.model_settings."example-model"]
generation.temperature=1.5
rules.temperature_max=1
rules.date=2026-11-04
rules.source="https://example.org/limits"
""")
        self.check_warning(config, "study TOML", "https://example.org/limits", "2026-11-04",
                           "temperature exceeds the listed maximum")

    def test_study_rule_warning_uses_only_the_supplied_date(self):
        base = STUDY + f'[providers.mistral.model_settings."{MODEL_ID}".rules]\non="unsupported"\n'
        for setting, expected in (("", "(study TOML)"), ("date=2026-11-04", "(study TOML 2026-11-04)")):
            with self.subTest(date=setting):
                self.study(base + setting)
                text = self.cli("validate")
                self.assertNotIn(expected, text)
                path, = self.root.rglob("*.validate.summary.json")
                predictions = json.loads(path.read_bytes())["predictions"]
                by_mode = {p["condition"]["reasoning"]: p for p in predictions}
                self.assertEqual(by_mode["on"]["source_kind"], "study TOML")
                self.assertEqual(by_mode["on"]["date"], "2026-11-04" if setting else None)
                self.assertEqual(by_mode["off"]["source_kind"], "rules")

    def test_unknown_model_still_needs_required_fields_and_respects_a_scoped_control(self):
        with self.assertRaisesRegex(StudyError, "max_output_tokens"):
            compile_plan(self.study(study_text("anthropic", "future-model", [True])))
        config = study_text("openai", "future-model", [True],
                            '[providers.openai.model_settings."future-model".reasoning_on]\nreasoning_effort="low"')
        req = compile_plan(self.study(config)).cells[0].request
        self.assertEqual(req["wire"]["reasoning"], {"effort": "low"})
        self.assertEqual(req["reasoning"]["origins"]["reasoning.effort"], "explicit TOML")
