from collections import Counter
from email.utils import formatdate
from threading import Event, Lock
from unittest.mock import Mock, patch

from vectorprobe import planner
from vectorprobe.adapter import TransportReceipt, fake_transport
from vectorprobe.attempts import retry_hint
from vectorprobe.planner import compile_plan
from vectorprobe.runner import publish, resume
from .support import BASE, ROW, SECOND, StudyCase
from .test_campaign import Interrupted, interrupt, records, silent


class TestClock:
    def __init__(self):
        self.t = 1000.0
        self.sleeps = []

    def now(self):
        return self.t

    monotonic = now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.t += seconds

    def jitter(self, low, high):
        return high


class RecoveryPolicyTests(StudyCase):
    def setUp(self):
        super().setUp()
        self.clock = TestClock()

    def test_normal_allowance_and_cooldown_survive_resumes_and_policy_revisions(self):
        cfg = BASE + ROW + "[operations]\nmax_attempts=2\nretry_window_seconds=2\n"
        plan = compile_plan(self.study(cfg))
        directory = plan.study.output / plan.run_id
        transport = Mock(return_value=TransportReceipt(http_status=None, delivery="unsent", retry_after="10", error_class="transient"))
        self.assertEqual(publish(plan, transport, silent, clock=self.clock), {"unsent": 1})
        self.assertEqual(resume(self.path, transport, silent, clock=self.clock)[1], {"unsent": 1})
        transport.assert_called_once()
        row, = records(directory)
        self.assertEqual((row["normal_attempts_remaining"], row["cost_usd"], row["outstanding_exposure"]), (1, "0", []))
        self.assertTrue(row["retry_at"])
        revised = compile_plan(self.study(cfg.replace("max_attempts=2", "max_attempts=3")))
        publish(revised, transport, silent, clock=self.clock)
        self.clock.t += 11
        resume(directory, transport, silent, clock=self.clock)
        self.clock.t += 120
        resume(self.path, transport, silent, resend=True, clock=self.clock)
        self.assertEqual(transport.call_count, 2)
        self.assertEqual(records(directory)[0]["normal_attempts_remaining"], 0)
        ledger = records(directory, "attempts.jsonl")
        self.assertEqual([a["admission_reason"] for a in ledger], ["initial", "retry"])
        self.assertTrue(all(a["billing_evidence"]["kind"] == "proven_unsent" for a in ledger))

    def test_durable_uncharged_error_retries_locally_with_server_delay_and_jitter(self):
        plan = compile_plan(self.study())
        directory = plan.study.output / plan.run_id
        observed = TransportReceipt({"error": {"code": "slow_down"}}, 429, retry_after="4",
                                    billing_evidence={"kind": "measured_unbilled", "source": "fixture meter"})
        with self.assertRaises(Interrupted):
            publish(plan, Mock(return_value=observed), silent, clock=self.clock, fault=interrupt("after_receipt"))
        transport = Mock(side_effect=fake_transport)
        self.assertEqual(resume(directory, transport, silent, clock=self.clock)[1], {"answered": 1})
        transport.assert_called_once()
        self.assertEqual(self.clock.sleeps, [4.25])
        first, second = records(directory, "attempts.jsonl")
        self.assertEqual((first["raw_response"], first["status"], first["cost_usd"], first["exposure"]),
                         (observed.body, "received_error", "0", "uncharged"))
        self.assertEqual((second["ordinal"], second["resend_of_attempt_id"], second["wait_seconds"]), (2, None, 4.25))

    def test_proven_unsent_local_failure_stays_uncharged_and_ineligible(self):
        plan = compile_plan(self.study())
        transport = Mock(return_value=TransportReceipt(http_status=None, delivery="unsent", error_class="local"))
        publish(plan, transport, silent, clock=self.clock)
        resume(self.path, transport, silent, resend=True, clock=self.clock)
        transport.assert_called_once()
        row, = records(plan.study.output / plan.run_id)
        self.assertEqual((row["cost_usd"], row["error_class"], row["status"]), ("0", "local", "unsent"))

    def test_retry_hints_and_shared_provider_pacing(self):
        date = formatdate(self.clock.now() + 8, usegmt=True)
        self.assertEqual(retry_hint({"retry_after": date}, self.clock.now()), 8)
        grpc = {"error": {"details": [{"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "12.5s"}]}}
        self.assertEqual(retry_hint({"retry_after": "7", "body": grpc}, self.clock.now()), 12.5)
        cfg = BASE + ROW + "[providers.openai.limits]\nrequests_per_minute=2\nmax_in_flight=1\n"
        plan = compile_plan(self.study(cfg, runs=3))
        times = []
        def call(wire):
            times.append(self.clock.now())
            return fake_transport(wire)
        publish(plan, call, silent, clock=self.clock)
        self.assertEqual(times, [1000, 1000, 1060])
        extended = compile_plan(self.study(cfg, runs=5))
        with self.assertRaises(Interrupted):
            publish(extended, call, silent, clock=self.clock, fault=interrupt("after_admission"))
        resume(self.path, call, silent, clock=self.clock)
        self.assertEqual(times, [1000, 1000, 1060, 1060, 1120])
        ledger = records(plan.study.output / plan.run_id, "attempts.jsonl")
        self.assertEqual([a["wait_seconds"] for a in ledger], [0, 0, 60, 0, 60])

    def test_global_and_provider_inflight_limits_allow_independent_work(self):
        cfg = BASE + ROW + SECOND + """
[run]
repetitions=2
[operations]
max_in_flight=2
[providers.openai.limits]
max_in_flight=1
[providers.gemini]
models=["model-b"]
[providers.gemini.limits]
max_in_flight=1
"""
        mapping = planner.offline_mapping
        def qualified(request):
            return mapping(request | {"provider": "openai"})
        together, lock = Event(), Lock()
        counts, peaks = Counter(), Counter()
        observed = []
        def call(wire):
            model = wire["model"]
            with lock:
                counts[model] += 1
                peaks[model] = max(peaks[model], counts[model])
                observed.append(counts.total())
                if len([v for v in counts.values() if v]) == 2:
                    together.set()
            if not together.wait(3):
                raise AssertionError("independent providers did not overlap")
            with lock:
                counts[model] -= 1
            return fake_transport(wire)
        with patch.object(planner, "offline_mapping", side_effect=qualified):
            plan = compile_plan(self.study(cfg))
            self.assertEqual(publish(plan, call, silent, clock=self.clock), {"answered": 8})
        self.assertEqual((max(observed), dict(peaks)), (2, {"model-a": 1, "model-b": 1}))

    def test_two_resend_classes_link_once_per_invocation_and_retain_every_exposure(self):
        extra = ROW.replace("q1", "q3").replace("Where do leaves emerge?", "Authentication?")
        plan = compile_plan(self.study(BASE + ROW + SECOND + extra + "[operations]\nmax_attempts=1\n"))
        directory = plan.study.output / plan.run_id
        def uncertain(wire):
            prompt = wire["input"]
            if prompt.startswith("Where"):
                raise TimeoutError("lost")
            if prompt.startswith("¿"):
                return TransportReceipt({"error": {"code": "rate_limit_exceeded"}}, 429)
            return TransportReceipt({"error": {"code": "invalid_api_key"}}, 401)
        transport = Mock(side_effect=uncertain)
        publish(plan, transport, silent, clock=self.clock)
        summaries = []
        def preflight(_campaign, counts, resend, outstanding):
            summaries.append((dict(counts), resend, len(outstanding)))
        expected = {"resend_outcome_unknown": 1, "resend_received_error": 1}
        resume(self.path, transport, preflight, clock=self.clock)
        self.assertEqual(transport.call_count, 3)
        self.assertEqual(summaries[-1], (expected, False, 3))
        resume(directory, transport, preflight, resend=True, clock=self.clock)
        self.assertEqual(transport.call_count, 5)
        self.assertEqual(summaries[-1], (expected, True, 3))
        resume(directory, transport, preflight, clock=self.clock)
        self.assertEqual(transport.call_count, 5)
        answers = Mock(side_effect=fake_transport)
        counts = resume(self.path, answers, preflight, resend=True, clock=self.clock)[1]
        self.assertEqual((counts, answers.call_count), ({"answered": 2, "received_error": 1}, 2))
        resume(directory, answers, preflight, resend=True, clock=self.clock)
        self.assertEqual(answers.call_count, 2)
        rows, history = records(directory), records(directory, "attempts.jsonl")
        self.assertEqual(len(history), 7)
        for row in rows[:2]:
            prior, second, final = [a for a in history if a["job_id"] == row["job_id"]]
            self.assertEqual((second["resend_of_attempt_id"], final["resend_of_attempt_id"]),
                             (prior["attempt_id"], second["attempt_id"]))
            self.assertEqual([a["ordinal"] for a in (prior, second, final)], [1, 2, 3])
            self.assertEqual(prior["raw_request"], final["raw_request"])
            self.assertEqual(row["attempt_id"], final["attempt_id"])
            self.assertEqual([e["attempt_id"] for e in row["outstanding_exposure"]], [prior["attempt_id"], second["attempt_id"]])
            self.assertEqual([a["exposure"] for a in (prior, second)], ["unresolved"] * 2)
            self.assertEqual(row["normal_attempts_remaining"], 0)
        self.assertEqual((rows[2]["attempt_count"], rows[2]["error_class"]), (1, "terminal"))

    def test_prepared_replacement_needs_opt_in_and_reuses_its_ordinal(self):
        plan = compile_plan(self.study())
        directory = plan.study.output / plan.run_id
        lost = Mock(side_effect=TimeoutError("lost"))
        publish(plan, lost, silent, clock=self.clock)
        replacement = Mock(side_effect=fake_transport)
        with self.assertRaises(Interrupted):
            resume(self.path, replacement, silent, resend=True, clock=self.clock, fault=interrupt("after_prepared"))
        resume(self.path, replacement, silent, clock=self.clock)
        replacement.assert_not_called()
        resume(self.path, replacement, silent, resend=True, clock=self.clock)
        replacement.assert_called_once()
        first, second = records(directory, "attempts.jsonl")
        self.assertEqual((second["ordinal"], second["resend_of_attempt_id"]), (2, first["attempt_id"]))
