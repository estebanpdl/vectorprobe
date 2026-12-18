"""Offline command parity, pricing independence and disclosure of preview limitations."""

from contextlib import redirect_stderr, redirect_stdout
from decimal import Decimal
from io import StringIO
import json
from unittest.mock import Mock, patch

from rich.console import Console

from tests.execution.test_forecast_freeze import read_forecasts
from tests.support import ROW, STUDY_HEADER, StudyCase, forbid_provider_key_reads
from tests.support.blueprint_models import DRAFT_STUDY, MODELS, write_draft_prices
from tests.support.campaigns import Interrupted, TestClock, interrupt, silent
from tests.support.forecast_history import CUTOFF, forecast_catalog, make_request, population, receipt
from vectorprobe.accounting.history_forecast import ForecastCell, forecast
from vectorprobe.accounting.history_pools import HistoryPools
from vectorprobe.accounting.history_preview import history_preview
from vectorprobe.accounting.pricing import quote, snapshot
from vectorprobe.auth.store import CredentialStore
from vectorprobe.cli import main
from vectorprobe.execution.adapter import fake_transport
from vectorprobe.execution.journal import connect
from vectorprobe.execution.runner import publish
from vectorprobe.knowledge import ledger
from vectorprobe.knowledge.observations import received_view
from vectorprobe.planning.planner import compile_plan
from vectorprobe.terminal_costs import show_history_preview


BUDGET = '\n[budget]\nprice_catalog="prices.json"\n'
STUDY = DRAFT_STUDY + ROW + BUDGET


class HistoryPreviewTests(StudyCase):
    def setUp(self):
        super().setUp()
        write_draft_prices(self.root)
        path = self.root / "prices.json"
        catalog = json.loads(path.read_bytes())
        for entry in catalog["entries"]:
            entry["usd_per_search"] = "0.01"
        catalog["search_estimate"] = forecast_catalog()["search_estimate"]
        path.write_text(json.dumps(catalog), encoding="utf-8")
        self.enterContext(forbid_provider_key_reads())
        self.clock = TestClock()
        self.clock.t = CUTOFF.timestamp()
        self.enterContext(patch("vectorprobe.execution.runner.Clock", return_value=self.clock))
        self.enterContext(patch("vectorprobe.preflight.datetime")).now.return_value = CUTOFF
        self.enterContext(patch("vectorprobe.providers.campaign_transport.dispatch_once", side_effect=AssertionError))

    def invoke(self, command, *extra, machine=True, code=0, dispatch=None):
        with redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
            rc = main([command, str(self.path), *extra] + (["--json"] if machine else []), dispatch=dispatch)
        self.assertEqual((rc, err.getvalue()), (code, ""))
        self.assertNotIn("Where do leaves", out.getvalue())
        self.assertNotIn("\x1b", out.getvalue())
        return json.loads(out.getvalue()) if machine else out.getvalue()

    def plan(self, text=STUDY):
        plan = compile_plan(self.study(text))
        self.directory = plan.study.output / plan.run_id
        return plan

    def test_forecast_preview_validate_estimate_and_run_parity(self):
        plan = self.plan(STUDY + "[run]\nrepetitions=2\n")
        req = plan.cells[0].request
        rows = [receipt(req, i, campaign=i // 2, prompt=f"Tree {i}?", output=12 + i * i) for i in range(4)]
        ledger.append(rows + [receipt(req, 99, age=-1, output=600)])
        validate = self.invoke("validate")
        estimate = self.invoke("estimate")
        self.assertFalse(self.directory.exists())
        with patch("vectorprobe.accounting.history_preview.forecast", wraps=forecast) as calculate:
            report = self.invoke("run")
        calculate.assert_called_once()
        preview = report["history_preview"]
        self.assertEqual(preview, estimate["history_preview"])
        self.assertEqual(preview, validate["history_preview"])
        self.assertEqual(report["pricing"]["selected"], estimate["pricing"]["selected"])
        self.assertEqual(estimate["pricing"]["selected"], validate["pricing"]["selected"])
        headline = report["pricing"]["selected"]
        self.assertEqual(headline["groups"][0]["expected_output"], 30)
        self.assertEqual(report["forecast"]["estimated_usd"], headline["estimated_usd"])
        self.assertNotEqual(preview["estimated_usd"], headline["estimated_usd"])
        self.assertEqual((preview["status"], preview["range_status"]), ("uncalibrated", "empirical"))
        self.assertEqual((preview["history_count"], preview["draws"]), (4, 1000))
        self.assertEqual(preview["coverage"]["history_pct"], 100)
        self.assertEqual(preview["coverage"]["exact_setup_pct"], 100)
        self.assertEqual([v["effective"] for v in preview["thresholds"].values()], [4, 10, 25, 50])
        self.assertLess(Decimal(preview["range_usd"]["p10"]), Decimal(preview["range_usd"]["p90"]))
        group, = preview["groups"]
        self.assertEqual((group["calls"], group["basis"]), (2, "setup"))
        self.assertEqual(group["calibration"]["coverage"]["basis"], "setup")
        self.assertEqual(group["metrics"]["bundle"]["campaign_count"], 2)
        self.assertEqual(group["metrics"]["output"]["raw_count"], 4)
        self.assertTrue(all(target["range_usd"] for target in preview["targets"]))
        saved = json.loads(read_forecasts(self.directory)[report["forecast"]["forecast_id"]])
        self.assertEqual(saved["history_preview"], preview)
        self.assertEqual(saved["seed"], preview["seed"])
        self.assertEqual(saved["history_cutoff"], preview["history_cutoff"])
        self.assertEqual(estimate["version"], 1)
        out = StringIO()
        show_history_preview(Console(file=out, width=80, force_terminal=True, color_system=None), report)
        text, = out.getvalue().splitlines()
        self.assertIn("Preview (uncalibrated)", text)
        self.assertIn("100% from history", text)
        self.assertIn("–", text)
        self.assertEqual([v["job_id"] for v in preview["targets"]], [v["job_id"] for v in saved["targets"]])
        idle = self.invoke("resume")["history_preview"]
        self.assertEqual((idle["calls"], idle["range_status"], idle["coverage"]["history_pct"]), (0, "empty", None))

    def test_resume_uses_the_same_selected_work_and_prepared_tariff(self):
        plan = self.plan()
        ledger.append(population(plan.cells[0].request, 6))
        expected = self.invoke("estimate")["history_preview"]
        with self.assertRaises(Interrupted):
            publish(plan, fake_transport, silent, clock=self.clock, fault=interrupt("after_prepared"))
        report = self.invoke("resume")
        self.assertEqual(report["forecast"]["prepared_calls"], 1)
        self.assertEqual(report["history_preview"], expected)
        saved = json.loads(read_forecasts(self.directory)[report["forecast"]["forecast_id"]])
        self.assertTrue(saved["targets"][0]["prepared_attempt_id"])
        self.assertEqual(saved["history_preview"], expected)

    def test_forecast_terse_partial_and_pipe_output(self):
        self.plan(STUDY_HEADER + '[providers.openai]\nmodels=["orchard-unlisted"]\n' + ROW + BUDGET)
        for verb in ("validate", "estimate"):
            report = self.invoke(verb)
            preview = report["history_preview"]
            self.assertEqual(preview["range_status"], "partial")
            self.assertEqual(preview["coverage"]["history_pct"], 0)
            self.assertIsNone(preview["estimated_usd"])
            self.assertIsNone(preview["range_usd"])
            self.assertIn("missing catalog entry", preview["missing"])
            text = self.invoke(verb, machine=False)
            summary, = [s.strip() for s in text.splitlines() if "Preview" in s]
            self.assertEqual(summary, "Preview  not enough history yet")
            self.assertNotIn("uncalibrated", text)
            self.assertIsNotNone(preview["known_subtotal_usd"])
            self.assertNotIn("estimated_usd", text)
            self.assertFalse(self.directory.exists())
        narrow = StringIO()
        show_history_preview(Console(width=60, file=narrow, force_terminal=True, color_system=None), report)
        self.assertEqual(len(narrow.getvalue().splitlines()), 1)
        self.assertEqual(narrow.getvalue().strip(), "Preview  not enough history yet")

    def test_forecast_atomic_with_unbounded_reservation(self):
        self.enterContext(patch.object(CredentialStore, "read", return_value={"openai": "test-only-key"}))
        send = Mock(side_effect=AssertionError)
        cfg = (STUDY + 'max_usd="10"\n[defaults.generation]\nmax_output_tokens=128\n'
               '[run]\ntransport="direct"\nweb_search=[true]\nkey="{}"\n')
        req = self.plan(cfg.format("empty")).cells[0].request
        initial = self.invoke("run", code=1, dispatch=send)
        ledger.append(population(req, 6, searches=1, output=27))
        self.plan(cfg.format("learned"))
        altered = self.invoke("run", code=1, dispatch=send)
        self.assertEqual(initial["history_preview"]["coverage"]["history_calls"], 0)
        self.assertEqual(altered["history_preview"]["coverage"]["history_calls"], 1)
        for report in initial, altered:
            costs = report["pricing"]["selected"]
            self.assertIsNone(costs["upper_usd"])
            self.assertEqual((costs["individually_blocked"], costs["unbounded_calls"]), (1, 1))
            self.assertEqual(report["results"]["calls"], 0)
            self.assertEqual(report["results"]["counts"], {"pending": 1})
            self.assertTrue(report["history_preview"]["groups"][0]["limits"])
        with connect(self.directory, readonly=True) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM attempts").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM forecasts").fetchone()[0], 1)
        send.assert_not_called()

    def test_preview_counts_complete_pooled_cells_and_keeps_partial_history_out(self):
        catalog = forecast_catalog()
        req = make_request("openai", MODELS["openai"])
        donor = req | {"generation": req["generation"] | {"temperature": 0.45}}
        rows = population(donor, 10)
        search = req | {"web_search": True}
        prices = snapshot(catalog, req)
        cells = [ForecastCell("pooled", req, "en", prices),
                 ForecastCell("partial", req, "en", prices | {"entry": None}),
                 ForecastCell("point", search, "en", snapshot(catalog, search))]
        result = history_preview(cells, rows, catalog, CUTOFF, True)
        coverage = result["coverage"]
        self.assertEqual(coverage["basis_counts"], {"model": 2, "november_sample": 1})
        self.assertEqual(coverage["complete_history_by_basis"], {"model": 1})
        self.assertEqual((coverage["eligible_calls"], coverage["history_calls"]), (3, 1))
        self.assertEqual((coverage["exact_setup_pct"], coverage["history_pct"]), (0, 33.3333))
        out = StringIO()
        show_history_preview(Console(file=out, width=120), dict(command="estimate", history_preview=result))
        self.assertIn("subtotal (partial) · 33% from history · Nov 2026 sample ×1", out.getvalue())
        self.assertIsNone(result["range_usd"])
        self.assertIsNotNone(result["targets"][0]["range_usd"])
        self.assertIsNone(result["targets"][1]["range_usd"])
        self.assertIsNone(result["targets"][2]["range_usd"])
        full = history_preview(cells[::2], rows, catalog, CUTOFF, True)
        self.assertEqual(full["range_status"], "conditional_on_points")
        self.assertEqual(full["coverage"]["history_pct"], 50)
        self.assertIsNotNone(full["range_usd"])
        self.assertEqual(full["provider_ranges_usd"]["openai"], full["range_usd"])
        other = make_request("gemini", MODELS["gemini"])
        two = history_preview([*cells[::2], ForecastCell("other", other, "en", {"entry": None})],
                              rows, catalog, CUTOFF, True)
        self.assertIsNone(two["range_usd"])
        self.assertEqual(two["provider_ranges_usd"], {"openai": full["range_usd"], "gemini": None})

    def test_exact_median_survives_both_fallbacks_and_legacy_evidence(self):
        plan = self.plan(STUDY + "[run]\nweb_search=[false,true]\n")
        ledger.append([received_view(receipt(cell.request, i, output=25)) for i, cell in enumerate(plan.cells)])
        report = self.invoke("estimate")
        preview = report["history_preview"]
        self.assertEqual(preview["range_status"], "point_only")
        self.assertEqual(preview["coverage"]["basis_counts"], {"heuristic": 1, "november_sample": 1})
        self.assertEqual(preview["coverage"]["history_pct"], 0)
        self.assertEqual(Decimal(preview["estimated_usd"]), Decimal(report["pricing"]["selected"]["estimated_usd"]))
        self.assertTrue(all(g["output_basis"] == "learned_median" for g in preview["groups"]))
        sample, = [g["sample"] for g in preview["groups"] if g["sample"]]
        self.assertEqual(sample["date"], "2026-11-30")
        self.assertEqual(sample["source"], "Synthetic searches")
        text = self.invoke("estimate", machine=False)
        self.assertIn("Preview  not enough history yet", text)
        self.assertNotIn("Nov 2026", text)

    def test_learned_gemini_output_preserves_observed_thoughts_at_zero_budget(self):
        req = make_request("gemini", MODELS["gemini"],
                           generation={"max_output_tokens": 128, "thinking_budget": 0})
        catalog = forecast_catalog()
        prices = snapshot(catalog, req)
        tokens = dict(output=dict(median=624, count=1), reasoning=dict(median=560, count=1),
                      observed_at=CUTOFF.isoformat())
        planning = quote(req, prices, learned_tokens=tokens)
        cell = ForecastCell("q", req, "en", prices, planning)
        result, = forecast([cell], HistoryPools([], CUTOFF, catalog)).cells
        self.assertEqual((result.draws[0].usage.output, result.draws[0].usage.reasoning), (624, 560))
        self.assertEqual(result.estimated_usd, planning.subtotal)

    def test_validate_does_not_depend_on_an_optional_price_calculation(self):
        self.plan()
        with patch("vectorprobe.preflight.snapshot", side_effect=ValueError("private")):
            report = self.invoke("validate")
        self.assertEqual(report["eligible_calls"], 1)
        self.assertNotIn("pricing", report)
        self.assertNotIn("history_preview", report)
        self.assertNotIn("private", json.dumps(report))
        self.assertIn("Offline pricing unavailable", report["warnings"][-1])
        self.assertFalse(self.directory.exists())

    def test_unreadable_store_and_calculation_failure_keep_the_headline(self):
        self.plan()
        expected = self.invoke("estimate")["pricing"]["selected"]
        with patch.object(ledger, "read_local", side_effect=OSError("private")):
            for command in "validate", "estimate":
                report = self.invoke(command)
                preview = report["history_preview"]
                self.assertFalse(preview["history_available"])
                self.assertEqual(preview["coverage"]["basis_counts"], {"heuristic": 1})
                self.assertEqual(report["pricing"]["selected"], expected)
                self.assertTrue(report["warnings"])
        with patch("vectorprobe.accounting.history_preview.forecast", side_effect=RuntimeError("private")):
            for command in "validate", "estimate", "run":
                report = self.invoke(command)
                preview = report["history_preview"]
                self.assertEqual(preview["status"], "unavailable")
                self.assertIsNone(preview["range_usd"])
                self.assertNotIn("private", json.dumps(preview))
                self.assertEqual(report["pricing"]["selected"], expected)
        self.assertEqual(report["results"]["calls"], 1)
        self.assertEqual(json.loads(read_forecasts(self.directory)[1])["history_preview"], preview)
