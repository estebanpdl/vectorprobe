"""Study and campaign terminal summaries, report files and JSON contracts."""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import sys
from unittest.mock import Mock, patch

from tests.support import BASE, ROW, SECOND, StudyCase, forbid_provider_key_reads
from tests.support.campaigns import TestClock, image
from vectorprobe.auth import protection
from vectorprobe.cli import main
from vectorprobe.execution.adapter import fake_transport
from vectorprobe.planning.planner import compile_plan


class StudyOutputTests(StudyCase):
    def setUp(self):
        super().setUp()
        plan = compile_plan(self.study())
        self.run_id = plan.run_id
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
        self.assertEqual(text, f"""Validation | canopy

  Plan       1 cell, 1 query, 1 model
  New work   1 call
  Transport  offline fixture

  Details    {self.report("validate")}
""")
        data = self.check_json("validate")
        self.assertEqual(data["matrix"], dict(cells=1, queries=1, models=1, search_conditions=1,
                                              repetitions=1, reasoning_conditions=1))
        self.assertEqual(data["comparison"], dict(matched=0, kept=0, new=1, upgrades=0,
                                                  existing_search_off=0, existing_search_on=0))
        self.assertFalse(self.directory.exists())

    def test_estimate(self):
        text, err = self.cli("estimate")
        self.assertEqual(err, "")
        self.assertEqual(text, f"""Estimate | canopy

  New work       1 call
  Transport      offline fixture
  List estimate  USD 0.00003310
  Upper bound    USD 0.621000000
  Fixture spend  USD 0

  Details        {self.report("estimate")}
""")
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
        self.assertEqual(progress, "  Call   1  answered      openai/gpt-6-luna  q1 #1  search off\n")
        self.assertEqual(run, f"""Run preflight | canopy

  New work       1 call
  Transport      offline fixture
  Fixture spend  USD 0


Run | canopy

  Cells          1 answered
  This command   1 call
  Fixture spend  USD 0

  Directory      {self.directory}
  Records        results.jsonl, attempts.jsonl, journal.sqlite
  Details        run.summary.json
""")
        data = json.loads(self.report("run").read_bytes())
        self.assertEqual(data["results"]["calls"], 1)
        self.assertEqual(data["results"]["counts"], {"answered": 1})
        for path in data["results"]["files"].values():
            self.assertTrue(Path(path).is_file())
        resume, err = self.cli("resume", transport=Mock(side_effect=AssertionError))
        self.assertEqual(err, "")
        self.assertEqual(resume, f"""Resume | canopy

  Cells          1 answered
  This command   0 calls
  Fixture spend  USD 0

  Directory      {self.directory}
  Records        results.jsonl, attempts.jsonl, journal.sqlite
  Details        resume.summary.json
""")
        idle = self.check_json("resume")
        self.assertEqual(idle["results"]["calls"], 0)
        self.assertEqual(idle["results"]["counts"], {"answered": 1})
        self.assertEqual(idle["replacements"]["selected"], 0)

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

    def test_progress_precedes_next_call_and_groups_distinct_failures(self):
        self.write(BASE + ROW + SECOND + "[operations]\nmax_in_flight=1\n")
        seen = []

        def error(wire):
            seen.append(sys.stderr.getvalue())
            return {"status": "failed", "error": {"code": "bad", "message": "invalid\ninput\x1b[0m"}}

        out, err = self.cli("run", transport=error, code=1)
        self.assertEqual(seen[0], "")
        self.assertIn("Call   1  provider error", seen[1])
        self.assertEqual(len(err.strip().splitlines()), 2)
        self.assertIn("2 provider errors", out)
        self.assertEqual(out.count(r"invalid\ninput\x1b[0m"), 1)
        self.assertNotIn("\x1b", out)
        report = json.loads(self.report("run").read_bytes())
        self.assertEqual(report["results"]["issues"][0]["count"], 2)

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
        self.assertIn("2 answered", out.getvalue())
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
