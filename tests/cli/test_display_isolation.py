"""Compare simulated direct campaigns with working and faulty terminal output."""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
from threading import Event
from unittest.mock import Mock, patch

from tests.execution.test_knowledge import DIRECT, answer, reject
from tests.support import PROVIDER_KEY_VARIABLES, StudyCase
from tests.support.blueprint_models import write_draft_prices
from tests.support.campaigns import TestClock
from tests.support.reasoning import study_text
from tests.support.studies import CONFIG
from vectorprobe.auth.store import CredentialStore
from vectorprobe.cli import main
from vectorprobe.cli_output import save_summary
from vectorprobe.execution.campaign import locate
from vectorprobe.execution.remaining import Remaining
from vectorprobe.study_commands import CampaignReport
from vectorprobe.terminal_display import DispatchProgress
from vectorprobe.terminal_results import CampaignResults


SERIAL = "\n[operations]\nmax_in_flight=1\nmax_attempts=2\nretry_window_seconds=3\n"
PAIR = CONFIG + "repetitions=2\n" + SERIAL
ETA_STUDY = DIRECT.replace("[run]", "[defaults.generation]\nmax_output_tokens=128\n[run]")
HELD = study_text("openai", "future-model", [False], 'transport="direct"\nrepetitions=2\n') + SERIAL
OUTPUTS = ("results.jsonl", "attempts.jsonl", "run.summary.json", "study.snapshot.json")


class Terminal(StringIO):
    def isatty(self):
        return True


def run_case(root, config=PAIR, *, stream=None, busy=False, retry_after=None, clock=None, verb="run"):
    root.mkdir(exist_ok=True)
    study = root / "study.toml"
    study.write_text(config, encoding="utf-8")
    out = stream if stream is not None else StringIO()
    err = Terminal() if out.isatty() else StringIO()

    def send(request, *_args, **_kwargs):
        if config == HELD:
            return reject()
        if busy and dispatch.call_count == 1:
            error = reject({"code": "server_is_overloaded", "message": "Provider is busy."}, status=503)
            return error | {"retry_after": retry_after}
        return answer(request) | {"reported_charge": {"currency": "USD", "amount": "0.125", "source": "fixture"}}

    dispatch = Mock(side_effect=send)
    with patch.dict(os.environ, VECTORPROBE_HOME=str(root / "private")), \
            patch.object(CredentialStore, "read", return_value={"openai": "test-only-key"}), \
            patch("vectorprobe.providers.campaign_transport.dispatch_once", side_effect=AssertionError), \
            patch("vectorprobe.execution.runner.Clock", return_value=clock or TestClock()), \
            redirect_stdout(out), redirect_stderr(err):
        rc = main([verb, str(study)], dispatch=dispatch)
    return rc, dispatch.call_count, out.getvalue(), err.getvalue()


def snapshot(root, verb="run"):
    directory, _ = locate(root / "study.toml")
    # Both runs use the same simulated clock. Only the disposable directory differs.
    prefix = json.dumps(str(root), ensure_ascii=False)[1:-1].encode()
    return {name: (directory / name.replace("run.summary", verb + ".summary")).read_bytes().replace(prefix, b"<root>")
            for name in OUTPUTS}


def cold_terminal(root):
    assert "tqdm" not in sys.modules
    for name in ("NO_COLOR", *PROVIDER_KEY_VARIABLES):
        os.environ.pop(name, None)
    os.environ.update(TQDM_MININTERVAL="invalid-number", TERM="xterm-256color")
    print(json.dumps(run_case(Path(root), stream=Terminal())))


class DisplayIsolationTests(StudyCase):
    def setUp(self):
        super().setUp()
        self.control = self.root / "control"
        self.fault = self.root / "fault"

    def compare(self, normal, impaired, *, calls=2, code=0, counts=None, warning="Progress display disabled",
                verb="run"):
        self.assertEqual(normal[:2], (code, calls), normal[3])
        self.assertEqual(normal[3], "")
        self.assertEqual(impaired[:2], normal[:2], impaired[3])
        self.assertEqual(impaired[3].count("Warning:"), int(bool(warning)), impaired[3])
        self.assertIn(warning, impaired[3])
        self.assertNotIn("injected", impaired[3])
        expected, actual = snapshot(self.control, verb), snapshot(self.fault, verb)
        for name in OUTPUTS:
            self.assertEqual(expected[name], actual[name], name)
        results = json.loads(actual["run.summary.json"])["results"]
        self.assertEqual(results["counts"], counts or {"answered": calls})
        self.assertEqual(results["calls"], calls)
        return results

    def test_update_failure_at_first_checkpoint_disables_further_writes(self):
        class BrokenPipe(StringIO):
            writes = 0

            def write(self, data):
                if data.startswith("Calls "):
                    self.writes += 1
                    raise RuntimeError("injected progress failure")
                return super().write(data)

        pipe = BrokenPipe()
        results = self.compare(run_case(self.control), run_case(self.fault, stream=pipe))
        self.assertEqual(pipe.writes, 1)
        self.assertEqual(results["balance"]["settled_usd"], "0.250")

    def test_held_failure_keeps_the_rejection_and_the_hold(self):
        control = run_case(self.control, HELD)
        with patch.object(DispatchProgress, "held", side_effect=RuntimeError("injected hold")) as held:
            result = run_case(self.fault, HELD)
        held.assert_called_once()
        self.compare(control, result, calls=1, code=1, counts={"received_error": 1, "unsupported": 1})

    def test_close_failure_is_reported_once_after_dispatch(self):
        control = run_case(self.control)
        with patch.object(DispatchProgress, "close", side_effect=RuntimeError("injected close")) as close:
            result = run_case(self.fault)
        close.assert_called_once()
        self.compare(control, result)

    def test_start_and_setup_failures_do_not_stop_the_campaign(self):
        control = run_case(self.control)
        for hook in ("setup", "start"):
            with self.subTest(hook=hook), patch.object(DispatchProgress, hook, side_effect=ValueError) as fail, \
                    patch.object(DispatchProgress, "update") as update:
                self.fault = self.root / hook
                self.compare(control, run_case(self.fault))
                fail.assert_called_once()
                update.assert_not_called()

    def test_bad_tqdm_setting_on_cold_import_runs_without_a_bar(self):
        # The dependency reads its overrides once at import, so use a fresh guarded interpreter.
        code = "import sys; from tests.cli.test_display_isolation import cold_terminal; cold_terminal(sys.argv[1])"
        child = subprocess.run([sys.executable, "-c", code, str(self.fault)], cwd=self.root,
                               capture_output=True, encoding="utf-8", timeout=45)
        self.assertEqual(child.returncode, 0, child.stderr)
        result = tuple(json.loads(child.stdout))
        self.compare(run_case(self.control), result)
        self.assertNotIn("Calls ", result[3])
        self.assertNotIn("Traceback", child.stderr)

    def test_slow_checkpoint_cannot_delay_retry_or_publication(self):
        control = run_case(self.control, CONFIG + SERIAL, busy=True)
        started, published = Event(), Event()
        clock = TestClock()
        checkpoint = DispatchProgress._checkpoint
        delays = []

        def slow(progress):
            if progress.done == 1:
                start = clock.monotonic()
                started.set()
                # Keep the renderer stalled through the retry and publication. Both must
                # finish before the four seconds expire on the shared virtual clock.
                if published.wait(5):
                    clock.sleep(start + 4 - clock.monotonic())
                    delays.append(clock.monotonic() - start)
            checkpoint(progress)

        def publish(path, data):
            self.assertTrue(started.wait(5))
            save_summary(path, data)
            published.set()

        with patch.object(DispatchProgress, "_checkpoint", slow), \
                patch("vectorprobe.study_commands.save_summary", publish):
            result = run_case(self.fault, CONFIG + SERIAL, busy=True, clock=clock)
        self.assertEqual(delays, [4])
        self.compare(control, result, counts={"answered": 1}, warning="")
        self.assertIn("Calls 2/2 (100%)", result[2])

    def eta_study(self, repetitions=1):
        for root in (self.control, self.fault):
            root.mkdir()
            write_draft_prices(root)
        return ETA_STUDY + f"repetitions={repetitions}\n" + SERIAL

    def test_stalled_eta_cannot_delay_dispatch_or_publication(self):
        config = self.eta_study()
        control = run_case(self.control, config, busy=True)
        entered, published = Event(), Event()
        waits = []
        observed = Remaining.observed

        def stalled(eta, *args):
            if not entered.is_set():
                entered.set()
                waits.append(published.wait(5))
            observed(eta, *args)

        def publish(path, data):
            self.assertTrue(entered.wait(5))
            save_summary(path, data)
            published.set()

        with patch.dict(os.environ, TERM="xterm", COLUMNS="108"), \
                patch.object(Remaining, "observed", stalled), patch("vectorprobe.study_commands.save_summary", publish):
            os.environ.pop("NO_COLOR", None)
            impaired = run_case(self.fault, config, busy=True, stream=Terminal())
        self.assertEqual(waits, [True])
        self.compare(control, impaired, counts={"answered": 1}, warning="")

    def test_eta_failure_only_disables_the_bar(self):
        config = self.eta_study(repetitions=2)
        normal = run_case(self.control, config)
        with patch.dict(os.environ, TERM="xterm", COLUMNS="108"), \
                patch.object(Remaining, "observed", side_effect=RuntimeError("injected ETA failure")) as broken:
            os.environ.pop("NO_COLOR", None)
            impaired = run_case(self.fault, config, stream=Terminal())
        broken.assert_called_once()
        self.compare(normal, impaired)

    def test_resume_preview_time_does_not_consume_the_retry_window(self):
        config = CONFIG + SERIAL
        for root in (self.control, self.fault):
            self.assertEqual(run_case(root, config, busy=True, retry_after="5")[:2], (1, 1))

        # Start the two dispatch loops at the same virtual time, after the saved retry is due.
        normal, slow = TestClock(), TestClock()
        normal.sleep(8)
        slow.sleep(4)
        control = run_case(self.control, config, clock=normal, verb="resume")
        preview = CampaignReport._preview

        def delayed(*args):
            slow.sleep(4)
            preview(*args)

        with patch.object(CampaignReport, "_preview", side_effect=delayed):
            result = run_case(self.fault, config, clock=slow, verb="resume")
        self.compare(control, result, calls=1, warning="", verb="resume")

    def check_accumulator(self, name):
        control = run_case(self.control)
        published = []

        def fail(*args):
            published.append(snapshot(self.fault))
            raise RuntimeError("injected accumulation failure")

        with patch.object(CampaignResults, name, side_effect=fail):
            result = run_case(self.fault)
        self.compare(control, result, warning="cost summary unavailable")
        self.assertEqual(published, [snapshot(self.control)])
        self.assertNotIn("Results by provider", result[2])

    def test_charge_failure_occurs_only_after_all_outputs_are_published(self):
        self.check_accumulator("charge")

    def test_result_failure_occurs_only_after_all_outputs_are_published(self):
        self.check_accumulator("record")
