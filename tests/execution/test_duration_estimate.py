"""Exercise elapsed-time estimates with synthetic histories and a virtual dispatch clock."""

from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from io import StringIO
import json
import os
from unittest.mock import Mock, patch

from tests.cli.test_display_isolation import ETA_STUDY, SERIAL, Terminal
from tests.execution.test_forecast_freeze import read_forecasts
from tests.execution.test_knowledge import DIRECT, answer, reject
from tests.support import PROVIDER_KEY_VARIABLES, StudyCase, forbid_provider_key_reads
from tests.support.blueprint_models import write_draft_prices
from tests.support.campaigns import TestClock
from tests.support.forecast_history import CUTOFF, receipt
from vectorprobe.auth.store import CredentialStore
from vectorprobe.cli import main
from vectorprobe.execution.duration import Prediction, _profile
from vectorprobe.execution.duration_schedule import Call, Schedule, Stage, Traffic
from vectorprobe.execution.remaining import Remaining
from vectorprobe.knowledge import ledger
from vectorprobe.planning.planner import compile_plan


def schedule(clock, *, slots=2, per_provider=2, rpm=60, seconds=4, window=180):
    jobs = [Call(str(i), "openai", "route", "setup", 2) for i in range(2)]
    rules = dict(max_in_flight=per_provider, requests_per_minute=rpm)
    return Schedule(dict(max_in_flight=slots, retry_window_seconds=window),
                    {"openai": rules, "anthropic": rules}, Traffic(), jobs, {"setup": {1: Stage(seconds)}}, clock.now())


class DurationTests(StudyCase):
    def setUp(self):
        super().setUp()
        write_draft_prices(self.root)
        self.clock = TestClock()
        self.clock.t = CUTOFF.timestamp()
        self.enterContext(patch.dict(os.environ, TERM="xterm", COLUMNS="108", TQDM_MININTERVAL="0"))
        # A cold tqdm import iterates the environment to find its own settings.
        for name in ("NO_COLOR", *PROVIDER_KEY_VARIABLES):
            os.environ.pop(name, None)
        self.enterContext(forbid_provider_key_reads())
        self.enterContext(patch.object(CredentialStore, "read", return_value={"openai": "test-only-key"}))
        self.enterContext(patch("vectorprobe.execution.runner.Clock", return_value=self.clock))
        self.enterContext(patch("vectorprobe.preflight.datetime")).now.return_value = CUTOFF
        self.enterContext(patch("vectorprobe.providers.campaign_transport.dispatch_once", side_effect=AssertionError))

    def test_eta_uses_concurrency_rate_limits_and_waits(self):
        self.assertEqual(schedule(self.clock, slots=1).estimate()["seconds"], 8)
        simultaneous = schedule(self.clock).estimate()
        self.assertEqual((simultaneous["seconds"], simultaneous["request_seconds"]), (4, 8))
        plan = schedule(self.clock, per_provider=1)
        self.assertEqual(plan.estimate()["seconds"], 8)
        plan.calls[1] = replace(plan.calls[1], provider="anthropic")
        self.assertEqual(plan.estimate()["seconds"], 4)
        limited = schedule(self.clock, rpm=1, seconds=5).estimate()
        self.assertEqual((limited["seconds"], limited["scheduler_wait_seconds"]), (65, 55))

        plan = schedule(self.clock)
        plan.calls.pop()
        req = compile_plan(self.study(ETA_STUDY)).cells[0].request
        first, second, single = [receipt(req, i) for i in range(3)]
        first.update(outcome="received_error", error=dict(code=429, message=None, type=None))
        first["attempt"].update(outcome="received_error", error_class="transient", latency_seconds=5)
        second["attempt"].update(ordinal=2, reason="retry", job_id=first["attempt"]["job_id"],
                                 previous_attempt_id=first["receipt"], latency_seconds=3, wait_seconds=4)
        single["attempt"]["latency_seconds"] = 5
        plan.profiles["setup"] = _profile([second, first])
        result = plan.estimate()
        self.assertEqual((result["seconds"], result["request_seconds"], result["scheduler_wait_seconds"]), (12, 8, 4))
        plan.profiles["setup"] = _profile([second, first, single])
        mixed = plan.estimate()
        self.assertEqual((mixed["expected_retries"], mixed["seconds"]), (0.5, 8.5))
        self.assertEqual(mixed, plan.estimate())
        plan.calls[0] = replace(plan.calls[0], limit=1)
        self.assertEqual(plan.estimate()["seconds"], 5)

    def test_known_starts_cooldowns_route_waits_and_deferrals(self):
        plan = schedule(self.clock, rpm=1, window=30)
        plan.calls.pop()
        now = self.clock.now()
        plan.traffic.starts = {"openai": [now - 48]}
        plan.traffic.cooldowns["openai"] = now + 14
        plan.traffic.routes["route"] = (now + 16, 0)
        self.assertEqual(plan.estimate()["seconds"], 20)
        plan.traffic.routes.clear()
        self.assertEqual(plan.estimate()["seconds"], 18)
        plan.traffic.cooldowns.clear()
        self.assertEqual(plan.estimate()["seconds"], 16)
        for due, pause, reason in ((0, None, "route_pause"), (0, now + 3, "route_pause"),
                                   (now + 301, 0, "route_wait"), (now + 31, 0, "retry_window")):
            plan.traffic.routes["route"] = (due, pause)
            result = plan.estimate()
            self.assertIsNone(result["seconds"])
            self.assertEqual(result["deferred"], {reason: 1})
        plan.traffic.routes.clear()
        plan.calls[0] = replace(plan.calls[0], reason="retry", ordinal=2, due=now + 31)
        self.assertEqual(plan.estimate()["deferred"], {"retry_window": 1})
        plan.calls[0] = replace(plan.calls[0], blocked=True)
        self.assertEqual(plan.estimate()["deferred"], {"cap": 1})

    def test_partial_duration_only_schedules_measured_work(self):
        plan = schedule(self.clock, slots=1, rpm=1)
        plan.calls[0] = replace(plan.calls[0], setup="unknown")
        result = plan.estimate()
        self.assertEqual((result["status"], result["seconds"]), ("partial", None))
        self.assertEqual((result["scheduled_attempts"], result["missing_timing"]), (1, 1))
        self.assertEqual((result["scheduled_seconds"], result["scheduler_wait_seconds"]), (4, 0))
        plan.calls[0] = replace(plan.calls[0], blocked=True)
        partial = plan.estimate()
        self.assertEqual((partial["scheduled_seconds"], partial["deferred"]), (4, {"cap": 1}))
        self.assertIsNone(partial["seconds"])

    def test_eta_recomputes_after_retry_or_pause(self):
        plan = schedule(self.clock, slots=1, seconds=5)
        plan.calls.pop()
        plan.profiles["setup"][2] = Stage(3)
        eta = Remaining(Prediction(plan.estimate(), plan))
        eta.begin(self.clock.now())
        eta.launched("0", self.clock.now())
        self.clock.sleep(5)
        eta.observed("0", self.clock.now(), 5, self.clock.now() + 4, None, None)
        self.assertEqual(eta.seconds, 7)
        self.clock.sleep(4)
        eta.launched("0", self.clock.now())
        self.clock.sleep(3)
        eta.observed("0", self.clock.now(), 3, None, None, None)
        self.assertEqual(eta.seconds, 0)
        self.assertEqual(plan.estimate()["seconds"], 5)

        plan = schedule(self.clock)
        eta = Remaining(Prediction(plan.estimate(), plan))
        eta.launched("0", self.clock.now())
        self.clock.sleep(4)
        eta.observed("0", self.clock.now(), 4, None, None, (0, self.clock.now() + 300))
        self.assertIsNone(eta.seconds)
        eta.removed("1", True)
        self.assertIsNone(eta.seconds)

    def test_eta_cold_start_and_in_flight_time(self):
        plan = schedule(self.clock)
        plan.profiles.clear()
        result = plan.estimate()
        self.assertEqual((result["seconds"], result["missing_timing"]), (None, 2))
        eta = Remaining(Prediction(result, plan))
        eta.launched("0", self.clock.now())
        self.clock.sleep(2)
        eta.launched("1", self.clock.now())
        self.clock.sleep(2)
        eta.observed("0", self.clock.now(), 4, None, None, None)
        self.assertEqual(eta.seconds, 2)
        eta.removed("1", True)
        self.assertIsNone(eta.seconds)

    def invoke(self, verb, dispatch, code=0):
        with redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
            result = main([verb, str(self.path), "--json"], dispatch=dispatch)
        self.assertEqual(result, code, err.getvalue())
        self.assertEqual(err.getvalue(), "")
        return json.loads(out.getvalue())

    def test_cap_stop_leaves_eta_unset_without_a_dispatch(self):
        self.study(DIRECT.replace("[budget]", '[budget]\nmax_usd="0.0001"'))
        never = Mock(side_effect=AssertionError)
        estimate = self.invoke("estimate", never)["duration_estimate"]
        self.assertIsNone(estimate["seconds"])
        self.assertEqual(estimate["deferred"], {"cap": 1})
        result = self.invoke("run", never, code=1)
        self.assertEqual(result["duration_estimate"], estimate)
        self.assertEqual((result["results"]["calls"], len(result["results"]["stops"])), (0, 1))
        never.assert_not_called()

    def test_resume_uses_saved_due_time_and_remaining_ordinal(self):
        plan = compile_plan(self.study(ETA_STUDY + SERIAL))
        req = plan.cells[0].request
        first, second = [receipt(req, i) for i in range(2)]
        first.update(outcome="received_error", error=dict(code=503, type=None, message=None))
        first["attempt"].update(outcome="received_error", error_class="transient", latency_seconds=5)
        second["attempt"].update(ordinal=2, reason="retry", job_id=first["attempt"]["job_id"],
                                 previous_attempt_id=first["receipt"], latency_seconds=3, wait_seconds=5)
        ledger.append([first, second])
        busy = reject({"code": "server_is_overloaded", "message": "Provider is busy."}, status=503)
        send = Mock(side_effect=[busy | {"retry_after": "5"}, answer(req)])
        initial = self.invoke("run", send, code=1)
        self.assertEqual(initial["duration_estimate"]["deferred"], {"retry_window": 1})
        self.assertEqual(send.call_count, 1)
        self.clock.sleep(4)
        result = self.invoke("resume", send)
        estimate = result["duration_estimate"]
        # TestClock chooses the maximum 0.25 s of first-retry jitter.
        self.assertEqual((estimate["seconds"], estimate["scheduler_wait_seconds"]), (4.25, 1.25))
        self.assertEqual((send.call_count, result["results"]["calls"]), (2, 1))
        self.assertEqual(self.clock.sleeps, [4, 1.25])

    def test_eta_keeps_json_and_dispatch_isolated(self):
        plan = compile_plan(self.study(ETA_STUDY + "repetitions=2\n" + SERIAL))
        sample = receipt(plan.cells[0].request)
        sample["attempt"]["latency_seconds"] = 4
        future = receipt(plan.cells[0].request, 2, age=-1)
        future["attempt"]["latency_seconds"] = 900
        ledger.append([sample, future])
        send = Mock(side_effect=lambda req, *_args, **_kwargs: answer(req))
        with patch("vectorprobe.terminal_display.ProgressSession.begin", side_effect=AssertionError) as bar:
            for verb in ("validate", "estimate", "run"):
                data = self.invoke(verb, send)
                self.assertEqual(data["duration_estimate"]["seconds"], 8)
                self.assertEqual(send.call_count, 2 if verb == "run" else 0)
            bar.assert_not_called()
        frozen, = read_forecasts(plan.study.output / plan.run_id).values()
        self.assertEqual(json.loads(frozen)["duration_estimate"], data["duration_estimate"])

    def test_duration_failure_still_freezes_cost_and_dispatches(self):
        plan = compile_plan(self.study(ETA_STUDY + SERIAL))
        send = Mock(side_effect=lambda req, *_args, **_kwargs: answer(req))
        with patch.object(Schedule, "estimate", side_effect=RuntimeError("timing unavailable")):
            data = self.invoke("run", send)
        self.assertEqual(send.call_count, 1)
        self.assertIsNone(data["duration_estimate"]["seconds"])
        frozen, = read_forecasts(plan.study.output / plan.run_id).values()
        self.assertEqual(json.loads(frozen)["selected"], data["pricing"]["selected"])
        self.assertEqual(data["results"]["counts"], {"answered": 1})

    def test_preflight_and_interactive_bar_share_the_frozen_eta(self):
        plan = compile_plan(self.study(ETA_STUDY + SERIAL))
        sample = receipt(plan.cells[0].request)
        sample["attempt"]["latency_seconds"] = 5
        ledger.append([sample])
        with redirect_stdout(Terminal()) as out, redirect_stderr(Terminal()) as err:
            dispatch = Mock(side_effect=lambda req, *_args, **_kwargs: answer(req))
            self.assertEqual(main(["run", str(self.path)], dispatch=dispatch), 0)
        self.assertIn("Expected duration  5s", out.getvalue())
        self.assertIn("ETA 5s", err.getvalue())
        self.assertIn("ETA 0s", err.getvalue())
        self.assertEqual(dispatch.call_count, 1)
