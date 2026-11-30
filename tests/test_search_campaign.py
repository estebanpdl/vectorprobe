from dataclasses import replace
import json
from unittest.mock import Mock, patch

from vectorprobe import planner
from vectorprobe.adapter import TransportReceipt, fake_transport
from vectorprobe.campaign import preview
from vectorprobe.journal import connect
from vectorprobe.planner import compile_plan
from vectorprobe.providers.capabilities import ANTHROPIC_SEARCH, LEGACY_OPENAI, MATRIX_VERSION
from vectorprobe.runner import publish, resume
from vectorprobe.schema import StudyError
from .support import BASE, ROW, StudyCase
from .test_campaign import Interrupted, image, interrupt, records, silent
from .test_search_evidence import anthropic_response, gemini_response, openai_response


PAIRED = BASE + ROW + """
[run]
web_search=[false,true]
[defaults.generation]
max_output_tokens=128
[providers.anthropic]
models=["claude-haiku-4-5-20251001"]
[providers.anthropic.search]
max_uses=3
[providers.anthropic.model_settings.claude-haiku-4-5-20251001.search]
max_uses=1
[providers.gemini]
models=["gemini-3.5-flash-lite"]
"""


def previous_mapping(request):
    if request["provider"] == "openai":
        return {"adapter": LEGACY_OPENAI, "operation": "responses.create",
                "wire": {"model": request["model"], "input": request["prompt"]}}
    return {"adapter": "unimplemented/1", "operation": None, "wire": None}


class SearchCampaignTests(StudyCase):
    def test_paired_receipts_rebuild_provider_evidence_from_journal(self):
        plan = compile_plan(self.study(PAIRED))
        directory = plan.study.output / plan.run_id
        def receipt(wire):
            if "contents" in wire:
                return gemini_response()
            return anthropic_response() if "messages" in wire else openai_response()
        transport = Mock(side_effect=receipt)
        self.assertEqual(publish(plan, transport, silent), {"answered": 6})
        before = records(directory)
        self.assertEqual(transport.call_count, 6)
        self.assertEqual([r["capability_matrix"] for r in before], [MATRIX_VERSION] * 6)
        for row, attempt in zip(before, records(directory, "attempts.jsonl"), strict=True):
            provider, requested, search = row["provider"], row["search_requested"], row["search"]
            self.assertEqual(search, attempt["search"])
            self.assertEqual(row["raw_request"], row["effective_request"]["wire"])
            self.assertEqual(search["requested"], requested)
            self.assertEqual(search["off_condition_evidence"], not requested)
            self.assertEqual(search["sent"], requested)
            self.assertEqual(search["scope"], "offline")
            self.assertEqual(search["observed"], "failed" if provider == "anthropic" else "used")
            self.assertTrue(search["signals"])
            self.assertTrue(search["occurrences"])
            self.assertEqual(row["transport_mode"], "fake")
            self.assertEqual(row["raw_format"], "fixture_json")
            if provider == "gemini":
                self.assertEqual((row["returned_model_version"], row["response_id"], row["usage"]["totalTokenCount"]),
                                 ("fixture-revision", "fixture-answer", 21))
            if requested:
                mechanism, version = {"openai": ("web_search", "web_search"), "anthropic": ("web_search", ANTHROPIC_SEARCH),
                                      "gemini": ("google_search", "v1beta")}[provider]
                self.assertEqual((search["mechanism"], search["version"]), (mechanism, version))
                if provider == "anthropic":
                    self.assertEqual(row["raw_request"]["tools"][0]["max_uses"], 1)
        (directory / "results.jsonl").unlink()
        resume(directory, Mock(side_effect=AssertionError), silent)
        self.assertEqual(records(directory), before)

    def test_resume_saved_responses_uses_the_saved_provider_without_redispatch(self):
        for provider, body in (("anthropic", anthropic_response()), ("gemini", gemini_response())):
            with self.subTest(provider=provider):
                study = self.study(PAIRED)
                target = next(t for t in study.targets if t.provider == provider)
                plan = compile_plan(replace(study, key=provider, targets=(target,), search=(True,)))
                directory = study.output / plan.run_id
                transport = Mock(return_value=body)
                with self.assertRaises(Interrupted):
                    publish(plan, transport, silent, fault=interrupt("after_receipt"))
                self.assertEqual(resume(directory, Mock(side_effect=AssertionError), silent)[1], {"answered": 1})
                transport.assert_called_once()
                row, = records(directory)
                self.assertEqual(row["search"]["observed"], "failed" if provider == "anthropic" else "used")
                self.assertIsNotNone(row["answer"])
                self.assertEqual(row["raw_response"], body)
                self.assertEqual(row["request_digest"], plan.cells[0].admission.request_digest)

    def test_legacy_prepared_search_off_resumes_after_paired_growth(self):
        study = self.study()
        with patch.object(planner, "offline_mapping", side_effect=previous_mapping):
            old = compile_plan(study)
            with self.assertRaises(Interrupted):
                publish(old, Mock(side_effect=AssertionError), silent, fault=interrupt("after_prepared"))
        directory = study.output / old.run_id
        with connect(directory, readonly=True) as db:
            original_attempt = db.execute("SELECT attempt_id FROM attempts").fetchone()[0]
            first_revision = db.execute("SELECT manifest FROM revisions").fetchone()[0]
        pair = compile_plan(replace(study, search=(False, True)))
        view = preview(pair)
        self.assertEqual((view.comparison.matched, len(view.additions), len(view.upgrades)), (1, 1, 0))
        calls = Mock(side_effect=fake_transport)
        self.assertEqual(publish(pair, calls, silent), {"prepared": 1, "answered": 1})
        on_wire = calls.call_args.args[0]
        self.assertEqual(on_wire, pair.cells[1].request["wire"])
        self.assertEqual(on_wire["reasoning"], {"summary": "auto"})
        self.assertEqual(resume(directory, calls, silent)[1], {"answered": 2})
        off, on = records(directory)
        self.assertEqual(calls.call_count, 2)
        self.assertEqual(calls.call_args.args[0], old.cells[0].request["wire"])
        self.assertEqual(off["effective_request"], old.cells[0].request)
        self.assertEqual((off["job_id"], off["request_digest"], off["active_request_digest"]),
                         (old.cells[0].admission.job_id, old.cells[0].admission.request_digest, old.cells[0].admission.request_digest))
        self.assertEqual((off["plan_revision"], off["active_revision"], off["attempt_id"], off["search_requested"]),
                         (1, 1, original_attempt, False))
        self.assertEqual((on["plan_revision"], on["active_revision"], on["search_requested"]), (2, 2, True))
        self.assertEqual(preview(pair).comparison.matched, 2)
        resume(self.path, Mock(side_effect=AssertionError), silent)
        with connect(directory, readonly=True) as db:
            self.assertEqual(db.execute("SELECT manifest FROM revisions WHERE revision=1").fetchone()[0], first_revision)
        snapshot = image(directory)
        changed = compile_plan(self.study(BASE + ROW + "[defaults.generation]\nmax_output_tokens=10\n"))
        with self.assertRaisesRegex(StudyError, "new run.key"):
            publish(changed, Mock(side_effect=AssertionError), silent)
        self.assertEqual(image(directory), snapshot)

    def test_legacy_model_outside_matrix_and_historical_finished_search_evidence(self):
        study = self.study(BASE.replace("gpt-6-luna", "archived-fixture-model") + ROW)
        with patch.object(planner, "offline_mapping", side_effect=previous_mapping):
            old = compile_plan(study)
            publish(old, Mock(return_value=openai_response()), silent)
        directory = study.output / old.run_id
        # A journal written before normalized evidence contains only the original outcome and receipt.
        with connect(directory) as db, db:
            outcome = json.loads(db.execute("SELECT outcome FROM attempts").fetchone()[0])
            outcome.pop("search_evidence")
            db.execute("UPDATE attempts SET outcome=?", (json.dumps(outcome),))
        proposal = compile_plan(replace(study, search=(False, True)))
        send = Mock(return_value=openai_response())
        self.assertEqual(publish(proposal, send, silent), {"answered": 2})
        send.assert_called_once()
        off, on = records(directory)
        self.assertEqual((off["job_id"], off["active_revision"], off["search"]["off_condition_evidence"]),
                         (old.cells[0].admission.job_id, 1, True))
        self.assertEqual(len(off["search"]["occurrences"]), 8)
        self.assertIsNotNone(on["attempt_id"])
        self.assertEqual(on["raw_request"]["tools"][0]["user_location"], {"type": "approximate"})
        self.assertTrue(on["search_requested"])

    def test_saved_anthropic_and_gemini_placeholders_activate_only_on_resume(self):
        study = self.study(PAIRED)
        study = replace(study, targets=study.targets[1:])
        with patch.object(planner, "offline_mapping", side_effect=previous_mapping):
            old = compile_plan(replace(study, search=(False,)))
            self.assertEqual(publish(old, Mock(side_effect=AssertionError), silent), {"unverified": 2})
        proposal = compile_plan(study)
        view = preview(proposal)
        self.assertEqual((len(view.upgrades), len(view.additions)), (2, 2))
        calls = Mock(side_effect=fake_transport)
        self.assertEqual(publish(proposal, calls, silent), {"pending": 2, "answered": 2})
        self.assertEqual(calls.call_count, 2)
        directory = study.output / old.run_id
        self.assertEqual(resume(directory, calls, silent)[1], {"answered": 4})
        rows = records(directory)
        for cell, row in zip(old.cells, rows[:2], strict=True):
            self.assertEqual((row["job_id"], row["request_digest"], row["admission_capability"]),
                             (cell.admission.job_id, cell.admission.request_digest, "unverified"))
            self.assertEqual((row["plan_revision"], row["active_revision"], row["capability"], row["search_requested"]),
                             (1, 2, "supported", False))
            self.assertNotEqual(row["request_digest"], row["active_request_digest"])
        self.assertTrue(all(row["search_requested"] and row["plan_revision"] == 2 for row in rows[2:]))
        resume(self.path, Mock(side_effect=AssertionError), silent)

    def test_new_model_runs_while_unsupported_tool_and_endpoint_stay_undispatched(self):
        study = self.study(PAIRED)
        gemini = replace(study.targets[2], model="unlisted-model")
        wrong_endpoint = replace(study.targets[0], endpoint="https://api.openai.com/v1/other")
        wrong_tool = replace(study.targets[1], search={"tool_version": "unmapped-tool"})
        plan = compile_plan(replace(study, targets=(gemini, wrong_endpoint, wrong_tool)))
        calls = Mock(side_effect=fake_transport)
        self.assertEqual(publish(plan, calls, silent), {"unsupported": 3, "answered": 3})
        self.assertEqual(calls.call_count, 3)
        for row in records(study.output / plan.run_id):
            if row["status"] == "answered":
                self.assertTrue(row["provider"] == "gemini" or not row["search_requested"])
                continue
            self.assertEqual(row["admission_capability"], row["status"])
            self.assertTrue(row["capability_reason"])
            self.assertEqual(row["capability_matrix"], MATRIX_VERSION)
            self.assertIsNone(row["attempt_id"])
            self.assertIsNone(row["raw_request"])
            self.assertIsNone(row["search"]["occurrences"])
            self.assertEqual(row["search"]["observed"], "not_applicable")

    def test_provider_rejects_search_or_returns_only_in_band_error(self):
        study = self.study(PAIRED)
        target = study.targets[1]
        for key, body, code, status in (
            ("unsupported", {"type": "error", "error": {"type": "invalid_request_error",
             "message": "Web search is not supported for this model"}}, 400, "received_error"),
            ("failed", anthropic_response() | {"content": [anthropic_response()["content"][-1]]}, 200, "tool_error"),
        ):
            with self.subTest(key=key):
                plan = compile_plan(replace(study, key=key, targets=(target,), search=(True,)))
                directory = study.output / plan.run_id
                publish(plan, Mock(return_value=TransportReceipt(body, code)), silent)
                resume(directory, Mock(side_effect=AssertionError), silent, resend=True)
                row, = records(directory)
                self.assertEqual((row["status"], row["attempt_count"], row["raw_response"]), (status, 1, body))
                self.assertTrue(row["search_requested"])
                if code == 400:
                    self.assertEqual(row["error_code"], "invalid_request_error")
                    self.assertEqual(row["error_class"], "terminal")
                else:
                    self.assertEqual(row["search"]["observed"], "failed")
