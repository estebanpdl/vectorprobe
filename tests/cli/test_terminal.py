"""Check human-facing totals, terminal streams, and grouped campaign results."""

from contextlib import redirect_stderr, redirect_stdout
from decimal import Decimal
from io import StringIO
import json
import os
from pathlib import Path
from unittest.mock import Mock, patch

from tests.support import BASE, ROW, SECOND, STUDY_HEADER, StudyCase, forbid_provider_key_reads
from tests.support.blueprint_models import DRAFT_MODEL, MODELS, write_draft_prices
from tests.support.campaigns import TestClock
from vectorprobe.cli import main
from vectorprobe.execution.adapter import TransportReceipt, fake_transport
from vectorprobe.terminal_display import DispatchProgress, ProgressSession
from vectorprobe.terminal_results import CampaignResults, _resume_command


class Terminal(StringIO):
    def isatty(self):
        return True


class TerminalTests(StudyCase):
    def setUp(self):
        super().setUp()
        self.enterContext(patch("vectorprobe.execution.runner.Clock", return_value=TestClock()))

    def invoke(self, *args, transport=fake_transport, code=0):
        with redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err, forbid_provider_key_reads():
            rc = main([args[0], str(self.path), *args[1:]], transport=transport)
        self.assertEqual(rc, code, err.getvalue())
        self.assertEqual(err.getvalue(), "")
        self.assertNotIn("\x1b", out.getvalue())
        self.assertNotIn("\r", out.getvalue())
        return out.getvalue()

    def test_total_uses_unrounded_json_and_models_are_sorted_within_provider(self):
        write_draft_prices(self.root)
        prices = self.root / "prices.json"
        catalog = json.loads(prices.read_bytes())
        first = catalog["entries"][0]
        first["usd_per_million"]["output"] = "50"
        catalog["entries"].append(first | dict(models=["forest"], usd_per_million=first["usd_per_million"] | {"output": "65"}))
        prices.write_text(json.dumps(catalog), "utf-8")
        self.write(STUDY_HEADER + ROW + f"""
[budget]
price_catalog = "prices.json"
[providers.openai]
models = ["{DRAFT_MODEL}", "forest"]
[providers.gemini]
models = ["{MODELS['gemini']}"]
""")
        text = self.invoke("estimate")
        path, = self.root.rglob("*.estimate.summary.json")
        saved = path.read_bytes()
        costs = json.loads(saved)["pricing"]["selected"]
        subtotal = Decimal(costs["known_subtotal_usd"])
        self.assertNotEqual(subtotal, subtotal.quantize(Decimal("0.01")))
        self.assertEqual(costs["calls"], 3)
        self.assertIn("Cost by provider", text)
        final, = [row for row in text.splitlines() if row.startswith("total")]
        self.assertEqual(final.split(), ["total", "3", "3", f"{subtotal:.2f}", "0", "of", "3", "0"])
        self.assertNotIn("forest", text.split("Capabilities")[0])
        by_model = self.invoke("estimate", "--by-model").split("Capabilities")[0]
        self.assertLess(by_model.index("openai"), by_model.index("forest"))
        self.assertLess(by_model.index("forest"), by_model.index(DRAFT_MODEL))
        self.assertLess(by_model.index(DRAFT_MODEL), by_model.index("gemini"))
        self.assertIn("Cost by model", by_model)
        self.assertEqual(path.read_bytes(), saved)
        self.assertEqual(self.invoke("estimate", "--by-model", "--json").encode(), saved)

    def test_redirected_progress_reports_each_decile_and_final_categories(self):
        self.write(BASE + ROW + "\n[run]\nrepetitions=20\n[operations]\nmax_in_flight=1\nmax_attempts=1\n")
        def transport(wire):
            match send.call_count:
                case 1:
                    return TransportReceipt({"error": {"message": "Too many requests"}}, 429)
                case 2:
                    return {"status": "incomplete", "incomplete_details": {"reason": "content_filter"}, "output": []}
                case _:
                    return fake_transport(wire)
        send = Mock(side_effect=transport)
        with patch.dict(os.environ, FORCE_COLOR="1"):
            text = self.invoke("run", transport=send, code=1)
        lines = [line for line in text.splitlines() if line.startswith("Calls ")]
        self.assertEqual(len(lines), 10)
        for i, line in enumerate(lines, 1):
            self.assertTrue(line.startswith(f"Calls {i*2}/20 ({i*10}%)"), line)
        self.assertIn("✓ 18  ✗ 1  ⚠ 1  USD 0.00", lines[-1])
        path, = self.root.rglob("run.summary.json")
        results = json.loads(path.read_bytes())["results"]
        counts = results["counts"]
        total = next(line for line in text.splitlines() if line.startswith("total") and " of " not in line)
        self.assertEqual(total.split(), ["total", str(results["calls"]), str(counts["answered"]), "0",
                                         str(counts["received_error"]), str(counts["filtered"]), "0.00"])
        self.assertIn("429 (rate limit)", text)
        self.assertIn(_resume_command(path.parent), text)
        self.assertNotIn("Rejected settings", text)
        self.assertNotIn("q1 #", text)

    def test_rejections_combine_replies_across_languages_but_preserve_distinct_messages(self):
        self.write(BASE + ROW + SECOND + "\n[run]\nreasoning=[false]\nweb_search=[false,true]\n"
                   "[operations]\nmax_in_flight=1\n")
        messages = ['Unavailable [red] "none".\nTry again.', "Other\x1b[31mresponse"]
        def reject(wire):
            message = messages[int("tools" in wire)]
            return TransportReceipt({"error": dict(param="reasoning.effort", code="unsupported_parameter",
                                                   message=message)}, 400)
        run = self.invoke("run", transport=reject, code=1)
        resume = self.invoke("resume", transport=Mock(side_effect=AssertionError), code=1)
        for output in (run, resume):
            block = output.split("Rejected settings\n")[1].split("\n\n")[0].splitlines()
            self.assertEqual(len(block), 2)
            self.assertCountEqual([json.loads(row.split("   2   ")[1]) for row in block], messages)
            self.assertRegex(output, r"total +4 +0 +4 +0 +0 +0\.00")
            self.assertNotIn("Errors ", output)
        raw = self.invoke("resume", "--json", code=1)
        self.assertNotIn("Unavailable [red]", raw)
        self.assertEqual(json.loads(raw)["results"]["rejected_controls"], 4)

    def test_no_color_and_closed_pipes(self):
        with patch.dict(os.environ, NO_COLOR="1", TERM="xterm", FORCE_COLOR="1"), \
                redirect_stdout(Terminal()) as out, redirect_stderr(Terminal()) as err:
            progress = DispatchProgress()
            progress.setup("Checking…")
            progress.start(2, "1.25")
            progress.update("received_error", None, True)
            progress.held()
            progress.update("answered", "0.018", False)
            progress.close()
            self.assertEqual(err.getvalue(), "")
            self.assertIn("Calls 2/2 (100%)  ✓ 1  ✗ 1  ⚠ 0  USD 1.27", out.getvalue())
            self.assertNotIn("\x1b", out.getvalue())
            out.close()
            session = ProgressSession()
            session.setup("Checking…")
            events = session.begin()
            events.put_nowait(("start", 1, "0"))
            events.put_nowait(("update", "answered", None, False))
            session.finish()
            self.assertEqual(err.getvalue().count("Progress display disabled"), 1)

    def test_renderer_interrupt_reaches_the_caller(self):
        with redirect_stdout(StringIO()), redirect_stderr(StringIO()) as err, \
                patch.object(DispatchProgress, "start", side_effect=KeyboardInterrupt):
            session = ProgressSession()
            session.setup("Checking…")
            session.begin().put_nowait(("start", 1, "0"))
            with self.assertRaises(KeyboardInterrupt):
                session.finish()
            self.assertEqual(err.getvalue(), "")

    def test_invalid_interval_after_tqdm_import_still_disables_progress(self):
        with patch("tqdm.tqdm") as bar, patch.dict(os.environ, TERM="xterm", TQDM_MININTERVAL="invalid"), \
                patch("vectorprobe.terminal_display.interactive", return_value=True), redirect_stderr(Terminal()) as err:
            session = ProgressSession()
            session.setup("Checking…")
            session.begin().put_nowait(("start", 1, "0"))
            session.finish()
            bar.assert_not_called()
            self.assertEqual(err.getvalue().count("Progress display disabled"), 1)

    def test_tty_stops_spinner_before_single_bar_and_closes_on_exit(self):
        env = {"TERM": "xterm-256color", "COLUMNS": "78"}
        with patch.dict(os.environ, env), redirect_stdout(Terminal()) as out, redirect_stderr(Terminal()) as err:
            os.environ.pop("NO_COLOR", None)
            progress = DispatchProgress()
            progress.setup("Resolving routes…")
            progress.start(2, "0.00")
            self.assertIsNone(progress.spinner)
            bar = progress.bar
            self.assertIsNotNone(bar)
            progress.update("answered", "1.20", False)
            progress.update("refused", None, False)
            self.assertIs(progress.bar, bar)
            progress.close()
            self.assertTrue(bar.disable)
            self.assertEqual(out.getvalue(), "")
            frames = err.getvalue()
            self.assertIn("Calls", frames)
            self.assertIn("✓ 1  ✗ 0  ⚠ 1  USD 1.20", frames)
            self.assertNotIn("Resolving", frames.split("Calls", 1)[1])

    def test_narrow_terminal_keeps_model_names_and_no_color_disables_styling(self):
        model = self.study().targets[0].model
        for plain in (False, True):
            with self.subTest(plain=plain), patch.dict(os.environ, TERM="xterm", COLUMNS="54"), \
                    redirect_stdout(Terminal()) as out, forbid_provider_key_reads():
                if plain:
                    os.environ["NO_COLOR"] = "1"
                else:
                    os.environ.pop("NO_COLOR", None)
                self.assertEqual(main(["estimate", str(self.path)]), 0)
                self.assertIn("Not tested", out.getvalue())
                self.assertIn(model, out.getvalue())
                self.assertEqual("\x1b" in out.getvalue(), not plain)

    def test_all_attempt_charges_survive_final_cell_selection(self):
        results = CampaignResults()
        for state, cost in [("settled", "0.40"), ("unpriced", None), ("settled", "0.60")]:
            results.charge("sample", {"exposure": state, "cost_usd": cost})
        self.assertEqual(results.charges["sample"], Decimal("1.00"))
        self.assertIn("'two words'", _resume_command(Path("two words")))
