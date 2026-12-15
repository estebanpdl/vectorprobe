"""Only durable evidence about the attempted control and route can hold another cell."""

import json
from unittest.mock import Mock

from vectorprobe.execution.adapter import TransportReceipt, fake_transport
from vectorprobe.execution.campaign import preview
from vectorprobe.execution.journal import connect
from vectorprobe.execution.rejections import RejectedControls
from vectorprobe.execution.runner import publish, resume
from vectorprobe.planning.planner import compile_plan
from vectorprobe.providers.openrouter.catalog import sidecar
from tests.support import StudyCase, forbid_provider_key_reads
from tests.support.campaigns import Interrupted, TestClock, interrupt, records, silent
from tests.support.openrouter import ALTERNATE, ENABLED, MODEL, PREFERRED, endpoint
from tests.support.reasoning import study_text


REJECT = {"code": "unsupported_parameter", "param": "completion_args.reasoning_effort",
          "message": "Unsupported input."}


class RejectionHoldTests(StudyCase):
    def setUp(self):
        super().setUp()
        self.enterContext(forbid_provider_key_reads())

    def paired(self, key, provider="mistral", enabled=False):
        extra = f'key="{key}"\nrepetitions=2\n'
        return compile_plan(self.study(study_text(provider, "future-model", [enabled], extra)))

    def check_receipt(self, plan, receipt, *, hold):
        directory = plan.study.output / plan.run_id
        send = Mock(return_value=receipt)
        expected = {"received_error": 1, "unsupported": 1} if hold else {"received_error": 2}
        self.assertEqual(publish(plan, send, silent, clock=TestClock()), expected)
        self.assertEqual(send.call_count, expected["received_error"])
        first, second = records(directory)
        self.assertEqual(first["raw_response"], receipt.body)
        self.assertEqual(second["attempt_count"], 0 if hold else 1)
        # Reload from the journal, including the transport status and upstream header.
        evidence = preview(plan).rejections
        self.assertEqual(bool(evidence.rejected), hold)
        self.assertEqual(bool(evidence.failed), hold)
        self.assertEqual(resume(directory, send, silent, clock=TestClock())[1], expected)
        self.assertEqual(send.call_count, expected["received_error"])
        return first

    def test_rejected_field_must_be_serialized_or_an_exact_alias(self):
        for i, (error, hold) in enumerate((
            ({"code": "invalid_request_error", "message": "Bad request."}, False),
            (REJECT, True),
            (REJECT | {"param": "reasoning_effort"}, True),
            (REJECT | {"param": "reasoning"}, False),
            (REJECT | {"param": "thinking"}, False),
            (REJECT | {"param": "temperature"}, False),
        )):
            with self.subTest(error=error):
                self.check_receipt(self.paired(f"effort-{i}"), TransportReceipt(error, 400), hold=hold)
        for i, (field, hold) in enumerate((
            ("reasoning_effort", False), ("thinking", False), ("thinking_level", False),
            ("generationConfig.thinkingConfig.thinkingBudget", True), ("thinking_budget", True),
        )):
            with self.subTest(field=field):
                plan = self.paired(f"budget-{i}", "gemini", True)
                wire = plan.cells[0].request["wire"]
                self.assertEqual(wire["generationConfig"]["thinkingConfig"], {"thinkingBudget": -1})
                error = {"status": "unsupported_parameter", "param": field, "message": "Unsupported input."}
                self.check_receipt(plan, TransportReceipt({"error": error}, 400), hold=hold)

    def test_retryable_status_overrides_unsupported_body(self):
        error = REJECT | {"type": "invalid_request_error"}
        for status in (408, 409, 425, 429, 500, 502, 503, 504, 529):
            with self.subTest(status=status):
                plan = self.paired(f"status-{status}")
                row = self.check_receipt(plan, TransportReceipt(error, status), hold=False)
                if status == 503:
                    self.assertEqual(row["error_class"], "transient")

    def test_saved_terminal_class_cannot_override_transport_evidence(self):
        cell = self.paired("previous-classification").cells[0]
        outcome = dict(status="received_error", error_class="terminal", error_code=REJECT["code"])
        for http, grpc in ((503, None), (429, None), (None, "UNAVAILABLE"), (None, "RESOURCE_EXHAUSTED")):
            with self.subTest(http=http, grpc=grpc):
                receipts = RejectedControls()
                receipt = dict(body=REJECT, http_status=http, grpc_status=grpc)
                receipts.record(cell, "previous-attempt", outcome, receipt)
                self.assertFalse(receipts.rejected)
                self.assertFalse(receipts.failed)

    def test_one_upstream_cannot_reject_an_entire_pool(self):
        listing = dict(input=["text"], output=["text"], source="https://example.org/endpoints",
                       endpoints=[endpoint(PREFERRED, "Vendor A"), endpoint(ALTERNATE, "Vendor B")])
        data = dict(format=1, retrieved_at="2026-11-01T00:00:00Z", models={MODEL: listing})
        sidecar(self.path).write_text(json.dumps(data), encoding="utf-8")
        for i, (pooled, tag, header, hold) in enumerate((
            (True, PREFERRED, None, False), (True, None, "Vendor A", False), (True, None, None, True),
            (False, PREFERRED, None, True), (False, ALTERNATE, None, False),
        )):
            with self.subTest(pooled=pooled, tag=tag, header=header):
                config = ENABLED.replace('transport="direct"', f'key="route-{i}"\nrepetitions=2\nreasoning=[false]')
                if not pooled:
                    config = config.replace("allow_fallbacks=true", "allow_fallbacks=false")
                plan = compile_plan(self.study(config))
                only = plan.cells[0].request["wire"]["provider"]["only"]
                self.assertEqual(only, [PREFERRED, ALTERNATE] if pooled else [PREFERRED])
                error = REJECT | {"param": "reasoning_effort"}
                if tag:
                    error["metadata"] = {"endpoint_tag": tag, "provider_name": "Vendor A" if tag == PREFERRED else "Vendor B"}
                receipt = TransportReceipt({"error": error}, 400, sdk_receipt={"returned_upstream": header})
                self.check_receipt(plan, receipt, hold=hold)

    def test_interrupted_forced_retry_reuses_the_prepared_attempt(self):
        plan = self.paired("interruption")
        directory = plan.study.output / plan.run_id
        reject = Mock(return_value=TransportReceipt(REJECT, 400))
        self.assertEqual(publish(plan, reject, silent), {"received_error": 1, "unsupported": 1})
        answer = Mock(side_effect=fake_transport)
        with self.assertRaises(Interrupted):
            resume(directory, answer, silent, retry_unsupported=True, fault=interrupt("after_prepared"))
        answer.assert_not_called()

        def journal():
            with connect(directory, readonly=True) as db:
                return [dict(row) for row in db.execute("""
                    SELECT attempt_id, attempts.job_id, ordinal, reason, attempts.state, resend_of_attempt_id,
                           dispatched_at, exposures.state AS exposure
                    FROM attempts JOIN exposures USING (attempt_id) ORDER BY attempts.rowid""")]

        first, prepared = journal()
        self.assertEqual((prepared["ordinal"], prepared["state"], prepared["dispatched_at"]), (2, "prepared", None))
        self.assertEqual(prepared["resend_of_attempt_id"], first["attempt_id"])
        self.assertEqual(resume(directory, answer, silent, retry_unsupported=True)[1], {"answered": 2})
        self.assertEqual(answer.call_count, 2)
        original, retry, other = journal()
        self.assertEqual(first, original)
        self.assertEqual(retry["attempt_id"], prepared["attempt_id"])
        self.assertEqual((retry["job_id"], retry["ordinal"], retry["reason"]),
                         (first["job_id"], 2, "retry_unsupported"))
        self.assertEqual(retry["resend_of_attempt_id"], first["attempt_id"])
        self.assertEqual((other["ordinal"], other["resend_of_attempt_id"]), (1, None))
        self.assertNotEqual(other["job_id"], first["job_id"])
        for row in (retry, other):
            self.assertEqual(row["state"], "finished")
            self.assertIsNotNone(row["dispatched_at"])
            self.assertEqual(row["exposure"], "uncharged")
        self.assertEqual([r["attempt_id"] for r in records(directory)], [retry["attempt_id"], other["attempt_id"]])
