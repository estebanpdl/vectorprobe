import contextlib
import io
import json
import os
import shutil
import socket
import subprocess
import sys
from importlib.metadata import distribution
from pathlib import Path
from unittest.mock import Mock, patch

from tests.network_guard import sitecustomize  # Activate the same guard in-process.
from vectorprobe.execution.adapter import fake_transport
from tests.support import BASE, EXAMPLE, PROVIDER_KEY_VARIABLES, ROW, SECOND, StudyCase


class CliTests(StudyCase):
    def setUp(self):
        super().setUp()
        scripts = distribution("vectorprobe").entry_points.select(group="console_scripts", name="vectorprobe")
        self.entry = next(iter(scripts)).load()
        self.write()

    def cli(self, *argv, transport=fake_transport):
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = self.entry([argv[0], str(self.path), *argv[1:]], transport=transport)
        return code, out.getvalue(), err.getvalue()

    def rows(self):
        result, = self.root.rglob("results.jsonl")
        return [json.loads(line) for line in result.read_text("utf-8").splitlines()]

    def child(self, command, startup=None):
        startup = str(startup or Path(sitecustomize.__file__).parent)
        paths = os.pathsep.join(filter(None, [startup, os.getenv("PYTHONPATH")]))
        env = dict(os.environ, PYTHONPATH=paths)
        return subprocess.run(command, cwd=self.root, env=env, capture_output=True, encoding="utf-8", check=False)

    def test_guard_is_active_in_parent_and_child(self):
        with self.assertRaisesRegex(AssertionError, "network disabled"):
            socket.getaddrinfo("localhost", 80)
        result = self.child([sys.executable, "-c", "import socket; socket.socket()"])
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("network disabled", result.stderr)

    def test_native_console_and_published_example(self):
        self.write(EXAMPLE.read_text("utf-8"))
        console = shutil.which("vectorprobe")
        self.assertIsNotNone(console, "install the project and place its console script on PATH")
        for extra, cells in (([], 16), (["--runs", "3"], 24)):
            result = self.child([console, "validate", str(self.path), *extra])
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn(f"{cells} cells", result.stdout)
        report, = (self.root / "results").glob("*.validate.summary.json")
        self.assertEqual(json.loads(report.read_bytes())["matrix"]["cells"], 24)
        self.assertEqual(list(report.parent.iterdir()), [report])
        result = self.child([console, "run", str(self.path)])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertRegex(result.stdout, r"total +16 +16 +0 +0 +0 +0\.00")
        rows = self.rows()
        self.assertEqual(len({r["job_id"] for r in rows}), 16)
        self.assertTrue(all(r["transport_mode"] == "fake" and r["schema_version"] == 1 for r in rows))
        for row in rows:
            if row["provider"] == "gemini":
                self.assertIn("contents", row["raw_request"])
                self.assertIsNotNone(row["attempt_id"])
                self.assertEqual(row["search"]["observed"], "unknown")

    def test_console_with_keys_still_uses_only_the_offline_transport(self):
        self.write(EXAMPLE.read_text("utf-8") + '\n[providers.anthropic]\nmodels=["claude-haiku-4-5"]\n')
        # A real adapter worker would start another Python process even while its
        # own network was denied. Fail on the process boundary as well.
        startup = self.root / "isolated-startup"
        startup.mkdir()
        (startup / "sitecustomize.py").write_text(
            f"import runpy, sys\nrunpy.run_path({sitecustomize.__file__!r})\n"
            "def deny(event, args):\n"
            "    if event == 'subprocess.Popen' or (event == 'import' and args[0].startswith("
            "('openai', 'anthropic', 'google.genai', 'vectorprobe.providers.direct', "
            "'vectorprobe.providers.worker', 'vectorprobe.providers.sdk', 'vectorprobe.providers.transport'))):\n"
            "        raise AssertionError('unexpected provider dispatch')\n"
            "sys.addaudithook(deny)\n", encoding="utf-8")
        env = dict.fromkeys(PROVIDER_KEY_VARIABLES, "never-in-results")
        with patch.dict(os.environ, env | {"VECTORPROBE_HOME": "invalid-relative-home"}):
            result = self.child([shutil.which("vectorprobe"), "run", str(self.path)], startup=startup)
            from vectorprobe.planning.planner import compile_plan
            from vectorprobe.execution.runner import publish
            from vectorprobe.configuration.study import load_study
            pending = compile_plan(load_study(self.path, runs=3))
            def interrupt(point):
                if point == "after_admission":
                    raise RuntimeError("interrupted")
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                publish(pending, Mock(side_effect=AssertionError), lambda *_: None, fault=interrupt)
            recovered = self.child([shutil.which("vectorprobe"), "resume", str(self.path)], startup=startup)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertRegex(result.stdout, r"total +24 +24 +0 +0 +0 +0\.00")
        self.assertEqual(recovered.returncode, 0, recovered.stderr)
        self.assertRegex(recovered.stdout, r"total +36 +36 +0 +0 +0 +0\.00")
        rows = self.rows()
        self.assertTrue(all(r["transport_mode"] == "fake" for r in rows))
        self.assertNotIn("never-in-results", json.dumps(rows) + result.stdout + result.stderr)

    def test_wire_exactness_and_search_evidence(self):
        self.write(BASE.replace("languages =", 'system_prompt="  guide  "\nlanguages =') + ROW
                   + "[run]\nweb_search=[false,true]\n[providers.openai.generation]\nreasoning_effort='low'")
        received = []

        def transport(wire):
            received.append(wire)
            body = fake_transport(wire)
            body["id"] = "fixture-id"
            body["extra"] = {"preserved": [1, None]}
            body["usage"] = {"input_tokens": 10, "extra_tokens": 4}
            body["output"][0]["content"].append({"type": "output_text", "text": " More."})
            if "tools" in wire:
                body["output"].append({"type": "web_search_call", "status": "completed",
                                       "action": {"sources": [{"url": "https://example.org/x"}]}})
            return body

        prompt = "  árbol\n🌳  "
        code, _, err = self.cli("run", "--query", prompt, "--language", "es", transport=transport)
        self.assertEqual(code, 0, err)
        off, on = self.rows()
        common = {"model": "gpt-6-luna", "input": prompt, "instructions": "  guide  ",
                  "reasoning": {"effort": "low", "summary": "auto"}, "service_tier": "default",
                  "include": ["reasoning.encrypted_content"]}
        self.assertEqual(received[0], common)
        self.assertEqual(received[1], common | {"tools": [{"type": "web_search", "user_location": {"type": "approximate"}}], "tool_choice": "auto",
                                                "include": ["web_search_call.action.sources", "reasoning.encrypted_content"]})
        self.assertEqual([off["raw_request"], on["raw_request"]], received)
        self.assertEqual((off["search"]["observed"], on["search"]["observed"]), ("not_used", "used"))
        self.assertEqual(on["answer"], "Offline fixture response. More.")
        self.assertEqual(on["raw_response"]["extra"], {"preserved": [1, None]})
        self.assertEqual(on["usage"], {"input_tokens": 10, "extra_tokens": 4})
        self.assertEqual(on["response_id"], "fixture-id")
        self.assertIsNone(on["returned_model_version"])

    def test_complete_message_only_response_confirms_automatic_search_was_unused(self):
        self.write(BASE + ROW + "[run]\nweb_search=[true]")
        code, _, err = self.cli("run")
        self.assertEqual(code, 0, err)
        row, = self.rows()
        self.assertNotIn("instructions", row["raw_request"])
        self.assertEqual((row["search"]["sent"], row["search"]["observed"]), (True, "not_used"))
        self.assertIsNone(row["usage"])
        self.assertEqual((row["cost_usd"], row["cost_kind"]), ("0", "fixture"))

    def test_received_error_through_entry_point(self):
        body = {"status": "failed", "error": {"code": "invalid_request", "message": "fixture failure"}, "extra": 17}
        transport = Mock(return_value=body)
        code, out, _ = self.cli("run", transport=transport)
        self.assertEqual(code, 1)
        self.assertIn("1 openai provider error", out)
        self.assertIn("fixture failure", out)
        row, = self.rows()
        self.assertEqual(row["raw_response"], body)
        self.assertEqual((row["error_code"], row["error_message"]), ("invalid_request", "fixture failure"))
        self.assertIsNotNone(row["attempt_id"])
        self.assertIsNone(row["answer"])
        transport.assert_called_once()

    def test_run_and_resume_provider_quotes_decode_to_the_saved_message(self):
        message = 'Unsupported language "en".\nRéessayez\u00a0à 東京.\x1b[31m'
        transport = Mock(return_value={"error": {"param": "language", "message": message}})
        for command in ("run", "resume"):
            with self.subTest(command=command):
                code, out, err = self.cli(command, transport=transport)
                self.assertEqual(code, 1, err)
                row, = self.rows()
                self.assertEqual(row["provider_error_message"], message)
                line, = [line for line in out.splitlines() if "(provider said: " in line]
                quote = line.split("(provider said: ", 1)[1].removesuffix(")")
                self.assertEqual(json.loads(quote), row["provider_error_message"])
                self.assertIn(r"Réessayez\u00a0à 東京", quote)
        transport.assert_called_once()

    def test_native_console_retains_error_receipt(self):
        startup = self.root / "fixture"
        startup.mkdir()
        (startup / "sitecustomize.py").write_text(
            f"import runpy\nrunpy.run_path({sitecustomize.__file__!r})\n"
            "from vectorprobe.execution import adapter\n"
            "adapter.fake_transport = lambda request: "
            "{'error': {'code': 'fixture_error', 'message': 'synthetic'}, 'extra': [17]}\n",
            encoding="utf-8",
        )
        result = self.child([shutil.which("vectorprobe"), "run", str(self.path)], startup=startup)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("1 openai provider error", result.stdout)
        row, = self.rows()
        self.assertEqual(row["error_code"], "fixture_error")
        self.assertEqual(row["raw_response"]["extra"], [17])

    def test_transport_without_receipt(self):
        transport = Mock(side_effect=TimeoutError("fixture timeout"))
        self.assertEqual(self.cli("run", transport=transport)[0], 1)
        row, = self.rows()
        self.assertEqual(row["status"], "outcome_unknown")
        self.assertIsNone(row["raw_response"])
        self.assertIsNotNone(row["raw_request"])
        transport.assert_called_once()

    def test_resend_flag_reports_both_classes_before_handoff(self):
        from vectorprobe.execution.adapter import TransportReceipt
        from tests.support.campaigns import TestClock
        self.write(BASE + ROW + SECOND + "[operations]\nmax_attempts=1\n")
        responses = [TimeoutError("lost"), TransportReceipt({"error": {"code": "slow_down"}}, 429)]
        with patch("vectorprobe.execution.runner.Clock", return_value=TestClock()):
            self.assertEqual(self.cli("run", transport=Mock(side_effect=responses))[0], 1)
            idle = Mock(side_effect=AssertionError)
            code, out, _ = self.cli("resume", transport=idle)
            self.assertEqual(code, 1)
            self.assertIn("0 selected, 1 unknown, 1 transient", out)
            idle.assert_not_called()
            result, = self.root.rglob("results.jsonl")
            out = io.StringIO()
            def answer(wire):
                self.assertIn("2 selected, 1 unknown, 1 transient", out.getvalue())
                self.assertIn("duplicate an earlier dispatch", out.getvalue())
                return fake_transport(wire)
            with contextlib.redirect_stdout(out):
                self.assertEqual(self.entry(["resume", str(result.parent), "--resend-unknown"], transport=answer), 0)
            self.assertTrue(all(row["status"] == "answered" and row["attempt_count"] == 2 for row in self.rows()))

    def test_interrupt_reports_how_to_recover_without_replaying(self):
        code, _, message = self.cli("run", transport=Mock(side_effect=KeyboardInterrupt))
        self.assertEqual(code, 130)
        self.assertIn("Use resume", message)
        transport = Mock(side_effect=AssertionError)
        self.assertEqual(self.cli("resume", transport=transport)[0], 1)
        transport.assert_not_called()
        self.assertEqual(self.rows()[0]["status"], "outcome_unknown")

    def test_refusal_filter_truncation_and_malformed_receipts(self):
        msg = {"type": "message", "content": [{"type": "refusal", "refusal": "fixture refusal"}]}
        cases = [
            ({"status": "completed", "output": [msg]}, "refused", 0),
            ({"status": "incomplete", "output": [], "incomplete_details": {"reason": "max_output_tokens"}},
             "truncated", 1),
            ({"status": "incomplete", "output": [], "incomplete_details": {"reason": "content_filter"}},
             "filtered", 0),
            ({"status": "incomplete", "output": [], "incomplete_details": {"reason": {}}}, "incomplete", 1),
            ({"status": "completed", "output": [{"type": "message", "content": "bad"}]}, "parse_error", 1),
        ]
        for body, status, expected_code in cases:
            with self.subTest(status=status):
                self.write(BASE + ROW + f'[run]\nkey="{status}"')
                code, output, err = self.cli("run", "--json", transport=Mock(return_value=body))
                self.assertEqual(code, expected_code, err)
                path = json.loads(output)["results"]["files"]["results.jsonl"]
                row = json.loads(Path(path).read_text("utf-8"))
                self.assertEqual(row["status"], status)
                self.assertEqual(row["raw_response"], body)

    def test_compatible_growth_keeps_original_records(self):
        transport = Mock(side_effect=fake_transport)
        self.assertEqual(self.cli("run", "--runs", "2", transport=transport)[0], 0)
        first = self.rows()
        self.assertEqual(transport.call_count, 2)
        self.assertEqual(self.cli("run", "--runs", "3", transport=transport)[0], 0)
        three = self.rows()
        self.assertEqual(len(three), 3)
        self.assertEqual(three[:2], first)
        self.write(BASE + ROW + SECOND)
        self.assertIn("2 matched, 1 kept, 2 new", self.cli("validate", "--runs", "2")[1])
        self.assertEqual(self.cli("run", "--runs", "2", transport=transport)[0], 0)
        five = self.rows()
        self.assertEqual(five[:3], three)
        self.assertEqual([r["plan_revision"] for r in five], [1, 1, 2, 3, 3])
        self.assertEqual(transport.call_count, 5)
        self.assertEqual(self.cli("run", "--runs", "2", transport=transport)[0], 0)
        self.assertEqual(transport.call_count, 5)
        self.write(BASE + ROW.replace("leaves", "buds") + SECOND)
        self.assertEqual(self.cli("run", transport=transport)[0], 2)
        self.assertEqual(transport.call_count, 5)
        self.assertEqual(self.rows(), five)

    def test_interrupted_dispatch_preserves_published_file_and_reconciles_from_journal(self):
        self.assertEqual(self.cli("run")[0], 0)
        result, = self.root.rglob("results.jsonl")
        saved = result.read_bytes()
        self.write(BASE + ROW + SECOND)
        with self.assertRaisesRegex(RuntimeError, "interrupted"):
            self.cli("run", transport=Mock(side_effect=RuntimeError("interrupted")))
        self.assertEqual(result.read_bytes(), saved)
        stage = result.with_suffix(".jsonl.tmp")
        self.assertFalse(stage.exists())
        stage.write_text("in progress", "utf-8")
        transport = Mock(side_effect=AssertionError("unexpected replay"))
        code, out, _ = self.cli("resume", transport=transport)
        self.assertEqual(code, 1)
        self.assertIn("1 unknown outcome", out)
        self.assertFalse(stage.exists())
        self.assertEqual(self.rows()[0], json.loads(saved))
        transport.assert_not_called()

    def test_damaged_projection_is_rebuilt_without_transport(self):
        self.assertEqual(self.cli("run")[0], 0)
        row, = self.rows()
        result, = self.root.rglob("results.jsonl")
        original = result.read_bytes()
        row["effective_request"]["prompt"] = "altered"
        for corrupt in (json.dumps(row), json.dumps(row | {"effective_request": []}), "", "{"):
            with self.subTest(corrupt=corrupt):
                result.write_text(corrupt, "utf-8")
                transport = Mock(side_effect=AssertionError("unexpected dispatch"))
                self.assertEqual(self.cli("resume", transport=transport)[0], 0)
                self.assertEqual(result.read_bytes(), original)
                transport.assert_not_called()

    def test_older_fixture_digest_requires_a_new_output_location_or_key(self):
        from vectorprobe.planning.planner import Coordinate, digest, job_identity
        run_id = digest("run", {"study_id": "canopy", "key": "default"})
        coord = Coordinate("q1", "openai", "model-a", False, 1)
        row = {"request_digest": digest("request", {"adapter": "old"})}
        row["job_id"] = job_identity(run_id, coord, row["request_digest"])
        result = self.root / "observations" / run_id / "results.jsonl"
        result.parent.mkdir(parents=True)
        original = json.dumps(row).encode("utf-8")
        result.write_bytes(original)
        for argv in (("validate",), ("run", "--runs", "2"), ("resume",), ("resume", "--resend-unknown")):
            code, _, err = self.cli(*argv, transport=Mock(side_effect=AssertionError))
            self.assertEqual(code, 2)
            self.assertIn("new output directory or run key", err)
            self.assertEqual(result.read_bytes(), original)
            self.assertEqual(list(result.parent.iterdir()), [result])

    def test_positional_file_and_only_documented_flags(self):
        for args in (["--study", str(self.path)], [str(self.path), "--fake"],
                     [str(self.path), "--run", "3"], [str(self.path), "--resend-unknown"]):
            with self.subTest(args=args), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as caught:
                self.entry(["validate", *args])
            self.assertEqual(caught.exception.code, 2)
        self.assertEqual(self.cli("estimate")[0], 0)
        for cmd in ("export", "auth"):
            with self.subTest(cmd=cmd), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                self.entry([cmd, str(self.path)])
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            self.entry(["resume", str(self.path), "--runs", "2"])
