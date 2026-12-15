from copy import deepcopy
from dataclasses import asdict, replace
from decimal import Decimal
import json
from unittest.mock import Mock, patch

import pyarrow.parquet as pq

from vectorprobe.execution.adapter import fake_transport
from vectorprobe.execution.campaign import admit, compare, preview, read_campaign
from vectorprobe.reporting.exports import export_campaign
from vectorprobe.providers.openrouter.catalog import BUNDLED, read_snapshot, sidecar
from vectorprobe.execution.journal import connect, writer_lock
from vectorprobe.planning.planner import Plan, compile_plan, job_identity, research_digest
from vectorprobe.accounting.pricing import load_catalog, quote, snapshot
from vectorprobe.evidence.reasoning_evidence import reasoning_record
from vectorprobe.execution.runner import publish, resume
from vectorprobe.configuration.schema import StudyError
from vectorprobe.accounting.usage import account
from tests.support import BASE, ROW, StudyCase
from tests.support.campaigns import Interrupted, image, interrupt, records, silent
from tests.support.exports import csv_rows, xlsx_rows
from tests.support.reasoning import TRACE, body_for, study_text


LEGACY_IDS = {
    "xai": "e3eb96c3c3da47b0b787be3d4fd51a2c3d6de472fcb1f52ee25f4987ad7a0df7",
    "openai": "9bce0d578b1111d3219d72aa0b8b845f915302a31c9bf82188b26c9121a299b3",
}


class ReasoningCampaignTests(StudyCase):
    def test_scoped_settings_replay_unchanged_and_refuse_a_changed_admitted_wire(self):
        cfg = study_text("mistral", "mistral-small-2603", [False, True])
        override = '[providers.mistral.model_settings."mistral-small-2603".reasoning_on]\nreasoning_effort="high"\n'
        plan = compile_plan(self.study(cfg))
        publish(plan, fake_transport, silent)
        directory = plan.study.output / plan.run_id
        before = image(directory)
        again = compile_plan(self.study(cfg))
        self.assertEqual(again.cells, plan.cells)
        self.assertEqual(preview(again).comparison.matched, 2)
        changed = compile_plan(self.study(cfg + override))
        with self.assertRaisesRegex(StudyError, "changed overlapping cell"):
            preview(changed)
        self.assertEqual(before, image(directory))
        fresh = compile_plan(self.study(cfg.replace("[run]", '[run]\nkey="explicit-high"') + override))
        self.assertEqual(len(preview(fresh).additions), 2)
        publish(fresh, fake_transport, silent)
        self.assertEqual(compile_plan(fresh.study).cells, fresh.cells)

    def test_eligible_cells_and_search_reasoning_cross_product(self):
        for bad in ("[]", "[true,true]", "[0,1]", "true"):
            with self.assertRaisesRegex(StudyError, "distinct booleans"):
                self.study(BASE + ROW + "\n[run]\nreasoning=" + bad)
        cases = [
            ("openai", "gpt-4.1", {False: "supported", True: "unsupported"}),
            ("openai", "gpt-6.2-astra", {True: "supported", False: "unsupported"}),
            ("gemini", "gemini-3.5-flash-lite", {True: "supported", False: "unsupported"}),
            ("mistral", "mistral-small-2603", {True: "unsupported", False: "supported"}),
            ("xai", "grok-4.7", {True: "supported", False: "unsupported"}),
            ("xai", "future-model", {True: "unverified", False: "unverified"}),
            ("anthropic", "future-model", {True: "unverified", False: "unverified"}),
        ]
        for provider, model, expected in cases:
            with self.subTest(model=model):
                cfg = study_text(provider, model, [False, True], f'key="{provider}-{model}"\nweb_search=[false,true]')
                if provider == "anthropic":
                    cfg += "\n[defaults.generation]\nmax_output_tokens=4096"
                plan = compile_plan(self.study(cfg))
                sends = Mock(side_effect=fake_transport)
                publish(plan, sends, silent)
                rows = records(plan.study.output / plan.run_id)
                self.assertEqual(len(rows), 4)
                for row in rows:
                    mode = row["reasoning_requested"]
                    self.assertEqual(row["capability"], expected[mode])
                    self.assertEqual(row["attempt_count"], int(expected[mode] != "unsupported"))
                    self.assertEqual(row["reasoning"]["requested"], "on" if mode else "off")
                    if not row["attempt_count"]:
                        self.assertEqual(row["reasoning"]["observed"], "not_applicable")
                        self.assertTrue(row["capability_reason"])
                self.assertEqual(sends.call_count, sum(r["attempt_count"] for r in rows))
        cfg = study_text("openai", "gpt-6-luna", [False, True], 'transport="direct"\n[defaults.generation]\ntemperature=0.4')
        plan = compile_plan(self.study(cfg))
        self.assertEqual([c.admission.capability for c in plan.cells], ["supported", "unsupported"])
        cfg = study_text("openai", "gpt-5", None,
                         'transport="direct"\nweb_search=[false,true]\n[defaults.generation]\nreasoning_effort="minimal"')
        plan = compile_plan(self.study(cfg))
        self.assertEqual([c.admission.capability for c in plan.cells], ["supported", "unsupported"])
        self.assertIsNone(plan.cells[1].request["wire"])
        cfg = study_text("anthropic", "claude-3-7-sonnet", [True], "[defaults.generation]\nmax_output_tokens=7000")
        with self.assertRaisesRegex(StudyError, "thinking_budget"):
            compile_plan(self.study(cfg))
        req = compile_plan(self.study(cfg + "\nthinking_budget=2400")).cells[0].request
        self.assertEqual(req["wire"]["thinking"]["budget_tokens"], 2400)

    def test_paired_route_selected_once_and_unmatched_search_cells_retained(self):
        model = "qwen/qwen3.8-27b"
        db = read_snapshot(BUNDLED)
        listing = db["models"][model]
        shared = next(row for row in listing["endpoints"] if row["tag"] == "near-ai/fp8")
        cheap = deepcopy(shared)
        cheap.update(tag="cheap/only", reasoning={"mandatory": True})
        cheap["prices"]["prompt"] = "0"
        listing["endpoints"] = [cheap, shared]
        sidecar(self.path).write_text(json.dumps(db), encoding="utf-8")
        case = study_text("openrouter", model, [False, True], "web_search=[false,true]")
        plan = compile_plan(self.study(case))
        self.assertEqual({c.request["route"] for c in plan.cells}, {"near-ai/fp8"})
        self.assertTrue(all(c.admission.capability == "supported" for c in plan.cells))
        shared["auto_tools"] = False
        listing["endpoints"] = [shared]
        sidecar(self.path).write_text(json.dumps(db), encoding="utf-8")
        plan = compile_plan(self.study(case))
        self.assertEqual([c.admission.capability for c in plan.cells if c.request["web_search"]], ["unsupported"] * 2)
        send = Mock(side_effect=fake_transport)
        publish(plan, send, silent)
        self.assertEqual(send.call_count, 2)
        self.assertEqual(len(records(plan.study.output / plan.run_id)), 4)

    def seed_legacy(self, provider, model):
        template = compile_plan(self.study(study_text(provider, model))).cells[0]
        req = {k: v for k, v in template.request.items() if k not in ("generation_policy", "reasoning", "request_timeout")}
        req["capability_matrix"] = "2026-11-26.4"
        prompt = req["prompt"]
        if provider == "xai":
            req["wire"] = {"n": 1, "model": model, "service_tier": "SERVICE_TIER_DEFAULT", "reasoning_effort": "EFFORT_NONE",
                           "messages": [{"role": "ROLE_USER", "content": [{"text": prompt}]}]}
        else:
            req["wire"] = {"input": prompt, "model": model, "service_tier": "default"}
        fingerprint = research_digest(req)
        a = template.admission
        identity = job_identity(a.run_id, a.coordinate, fingerprint)
        self.assertEqual(identity, LEGACY_IDS[provider])
        cell = replace(template, request=req, admission=replace(a, job_id=identity, request_digest=fingerprint))
        study = self.study(study_text(provider, model))
        plan = Plan(replace(study, operations=replace(study.operations, request_timeout_seconds=120)), a.run_id, (cell,))
        directory = study.output / a.run_id
        with writer_lock(directory), connect(directory, create=True) as db:
            old = read_campaign(db)
            view = compare(plan, old, db) if provider == "openai" else None
            if view is None:
                with patch("vectorprobe.execution.campaign.verify_cell"):
                    view = compare(plan, old, db)
            admit(db, plan, old, view, 10, silent)
        return directory, cell

    def test_legacy_grok_ids_pending_refusal_and_growth_rule(self):
        directory, cell = self.seed_legacy("xai", "grok-4.3")
        cfg = study_text("xai", "grok-4.3")
        same = compile_plan(self.study(cfg))
        self.assertEqual(same.cells[0], cell)
        self.assertNotIn("reasoning_requested", asdict(cell.admission.coordinate))
        before = image(directory)
        self.assertEqual(preview(same).comparison.matched, 1)
        for extra in ("reasoning=[true]", "repetitions=2"):
            plan = compile_plan(self.study(cfg + extra))
            with self.assertRaisesRegex(StudyError, "new run key"):
                publish(plan, Mock(side_effect=AssertionError), silent)
            self.assertEqual(image(directory), before)
        for locator in (self.path, directory):
            with self.assertRaisesRegex(StudyError, "Saved wire serialization changed.*new run key"):
                resume(locator, Mock(side_effect=AssertionError), silent)
        fresh = compile_plan(self.study(cfg + 'key="fresh"'))
        self.assertNotIn("reasoning_effort", fresh.cells[0].request["wire"])

    def test_legacy_default_cell_growth_and_idempotent_recovery(self):
        directory, cell = self.seed_legacy("openai", "gpt-6-luna")
        self.assertEqual(compile_plan(self.study(study_text("openai", "gpt-6-luna"))).cells[0], cell)
        def old_wire_response(wire):
            body = fake_transport(wire)
            body["output"].insert(0, body_for("openai", wire["model"])["output"][0])
            return body
        send = Mock(side_effect=old_wire_response)
        resume(directory, send, silent)
        first, = records(directory)
        self.assertEqual(first["reasoning"]["requested"], "provider_default")
        self.assertEqual(first["reasoning"]["capture_sent"], {})
        self.assertIsNone(first["reasoning"]["provider_default"])
        self.assertEqual(first["reasoning"]["text"], TRACE)
        with connect(directory, readonly=True) as db:
            original = tuple(db.execute("SELECT * FROM attempts").fetchone())
            manifest = db.execute("SELECT manifest FROM revisions WHERE revision=1").fetchone()[0]
        cfg = study_text("openai", "gpt-6-luna", [False, True])
        plan = compile_plan(self.study(cfg))
        with self.assertRaises(Interrupted):
            publish(plan, send, silent, fault=interrupt("after_prepared"))
        with connect(directory, readonly=True) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM attempts").fetchone()[0], 2)
        send.side_effect = lambda wire: body_for("openai", wire["model"])
        self.assertEqual(resume(self.path, send, silent)[1], {"answered": 1, "truncated": 2})
        self.assertEqual(publish(compile_plan(self.study(cfg)), send, silent), {"answered": 1, "truncated": 2})
        resume(directory, send, silent)
        self.assertEqual(send.call_count, 3)
        rows = records(directory)
        attempts = records(directory, "attempts.jsonl")
        self.assertEqual(rows[0], first)
        self.assertEqual({r["job_id"] for r in rows}, {cell.admission.job_id, *(c.admission.job_id for c in plan.cells)})
        for suffix, read in (("csv", csv_rows), ("xlsx", xlsx_rows), ("parquet", lambda p: pq.read_table(p).to_pylist())):
            output = self.root / ("mixed." + suffix)
            self.assertEqual(export_campaign(directory, output), 3)
            for summary, raw in zip(read(output), rows):
                self.assertEqual((summary["job_id"], summary["attempt_id"], int(summary["plan_revision"])),
                                 (raw["job_id"], raw["attempt_id"], raw["plan_revision"]))
                self.assertEqual(summary["reasoning_condition"], raw["reasoning"]["requested"])
                self.assertEqual(summary["reasoning_text"], raw["reasoning"]["text"])
        for row, attempt in zip(rows[1:], attempts[1:]):
            self.assertEqual(row["attempt_id"], attempt["attempt_id"])
            self.assertEqual(row["reasoning"], attempt["reasoning"])
            self.assertIn(TRACE, row["reasoning"]["text"])
            self.assertEqual(row["status"], "truncated")
            self.assertIsNone(row["answer"])
            self.assertTrue(attempt["request_timeout"]["basis"])
        with connect(directory, readonly=True) as db:
            self.assertEqual(tuple(db.execute("SELECT * FROM attempts WHERE attempt_id=?", (first["attempt_id"],)).fetchone()), original)
            self.assertEqual(db.execute("SELECT manifest FROM revisions WHERE revision=1").fetchone()[0], manifest)

    def test_quotes_and_reported_cost_splits_preserve_wire_and_totals(self):
        catalog = load_catalog()
        for provider, model, quantum in [("openai", "gpt-6-luna", "0.50"), ("anthropic", "claude-sonnet-4-6", "15"),
                                         ("gemini", "gemini-2.5-flash-lite", "0.40")]:
            for mode in (True, False):
                req = compile_plan(self.study(study_text(provider, model, [mode]))).cells[0].request
                frozen = deepcopy(req)
                prices = snapshot(catalog, req)
                forecast = quote(req, prices)
                self.assertEqual((forecast.expected_input, forecast.expected_non_reasoning, forecast.expected_reasoning),
                                 (512, 256, 2048 if mode else 0))
                self.assertEqual(forecast.bound is None, mode and provider == "gemini")
                self.assertEqual(req, frozen)
            body = body_for(provider, model)
            if provider == "gemini":
                body["usageMetadata"].update(promptTokenCount=10, candidatesTokenCount=3, totalTokenCount=20)
            else:
                body["usage"].update(input_tokens=10, output_tokens=10)
            _, cost, detail = account(req, prices, {"body": body}, {"status": "truncated"})
            self.assertEqual(detail["token_counts"]["output"], 10)
            self.assertEqual(detail["token_counts"]["non_reasoning_output"], 3)
            self.assertEqual(Decimal(detail["output_breakdown_usd"]["reasoning"]), 7 * Decimal(quantum) / 1000000)
            self.assertEqual(Decimal(detail["components_usd"]["output"]), 10 * Decimal(quantum) / 1000000)
            self.assertEqual(Decimal(cost), sum(map(Decimal, detail["components_usd"].values())))
        raw = {"candidates": [], "usageMetadata": {"candidatesTokenCount": 2, "promptTokenCount": 1}}
        self.assertIsNone(reasoning_record(req, "received", raw)["reported_tokens"])
        self.assertIsNone(account(req, prices, {"body": raw}, {"status": "answered"})[2]["token_counts"]["reasoning"])
