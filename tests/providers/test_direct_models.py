from contextlib import redirect_stderr, redirect_stdout
from decimal import Decimal
import io
import json
from unittest.mock import Mock, patch

import httpx2

from vectorprobe.auth.store import CredentialStore
from vectorprobe.cli import main
from vectorprobe.execution.journal import connect
from vectorprobe.planning.planner import compile_plan
from vectorprobe.accounting.pricing import load_catalog, snapshot, token_rate
from vectorprobe.providers.requests import fixture_wire, prepare
from vectorprobe.accounting.reconcile import _supplement
from vectorprobe.configuration.schema import StudyError
from tests.support import BASE, ROW, StudyCase
from tests.support.billing import paired_receipt
from tests.support.campaigns import original_records, records
from tests.support.providers import BODIES, exchange, request


MODEL = "ft:sample:unpublished"
DIRECT = BASE.replace("gpt-6-luna", MODEL) + ROW + '\n[run]\ntransport="direct"\n'
PRICE = f'''
[providers.openai.model_settings."{MODEL}".price]
date = 2026-11-26
source = "November provider agreement, section 3"
input_per_million = "2"
output_per_million = "4"
search_per_unit = "0.01"
'''


class DirectModelTests(StudyCase):
    def test_literal_models_and_family_controls_reach_the_sdk(self):
        tests = [
            ("openai", "gpt-6.2-sol", {"reasoning_effort": "max"}, {"max_output_tokens": 43, "reasoning": {"effort": "max"}}),
            ("anthropic", "claude-sonnet-5-5", {"top_p": 0.99}, {"max_tokens": 43, "top_p": 0.99}),
            ("gemini", "gemini-3.1-pro-preview", {"thinking_level": "high"},
             {"generationConfig": {"maxOutputTokens": 43, "thinkingConfig": {"thinkingLevel": "HIGH"}}}),
            ("gemini", "gemini-2.5-pro", {"thinking_budget": 256},
             {"generationConfig": {"maxOutputTokens": 43, "thinkingConfig": {"thinkingBudget": 256}}}),
        ]
        for provider, model, extra, expected in tests:
            with self.subTest(model=model):
                gen = {"max_output_tokens": 43, **extra}
                receipt, calls = exchange(provider, lambda _: httpx2.Response(200, json=BODIES[provider]),
                                          model=model, generation=gen)
                self.assertEqual((len(calls), receipt["status"]), (1, "answered"))
                wire = json.loads(calls[0].content)
                self.assertEqual(wire, fixture_wire(request(provider, model=model, generation=gen)))
                self.assertEqual({k: wire[k] for k in expected}, expected)
                self.assertTrue(model in str(calls[0].url) if provider == "gemini" else wire["model"] == model)
        for provider in ("xai", "mistral"):
            req = request(provider, model="some-future-id", generation={"max_output_tokens": 43, "top_p": 0.5})
            wire = fixture_wire(req)
            settings = wire if provider == "xai" else wire["completion_args"]
            self.assertEqual((wire["model"], settings["max_tokens"], settings["top_p"]), ("some-future-id", 43, 0.5))
            self.assertNotIn("reasoning_effort", wire)

    def test_model_restrictions_are_advisory_but_malformed_controls_still_fail(self):
        cases = [("openai", "gpt-6.2-sol", {"temperature": 0}),
                 ("openai", "gpt-4o-mini", {"reasoning_effort": "high"}),
                 ("openai", "gpt-6.2-astra", {"reasoning_effort": "none"}),
                 ("openai", "gpt-6-luna", {"reasoning_effort": "high", "top_p": 0.8}),
                 ("anthropic", "claude-sonnet-5-5", {"top_p": 1}),
                 ("anthropic", "claude-haiku-4-5", {"temperature": 0.5, "top_p": 0.8}),
                 ("gemini", "gemini-3.1-pro-preview", {"thinking_level": "minimal"}),
                 ("gemini", "gemini-2.5-pro", {"thinking_budget": 0}),
                 ("gemini", "gemini-2.5-flash-lite", {"thinking_budget": 128}),
                 ("xai", "grok-4.7", {"reasoning_effort": "none"}),
                 ("xai", "grok-4.5", {"reasoning_effort": "xhigh"}),
                 ("mistral", "mistral-future", {"reasoning_effort": "high"})]
        for p, m, extra in cases:
            with self.subTest(model=m, extra=extra):
                req = request(p, model=m, generation={"max_output_tokens": 43, **extra})
                self.assertTrue(prepare(req)[1])
                self.assertTrue(fixture_wire(req))
        with self.assertRaisesRegex(StudyError, "Select one"):
            prepare(request("gemini", model="gemini-4-carbon", generation={"thinking_level": "high", "thinking_budget": 800}))
        self.assertEqual(fixture_wire(request("openai", model="gpt-6-luna", generation={"temperature": 0.5, "reasoning_effort": "none"}))["temperature"], 0.5)
        self.assertEqual(fixture_wire(request("xai", model="grok-4.7", generation={"reasoning_effort": "xhigh"}))["reasoning_effort"], "EFFORT_XHIGH")

    def cli(self, verb, send, code=0, *, locator=None):
        output, error = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(error):
            self.assertEqual(main([verb, str(locator or self.path)], dispatch=send), code, error.getvalue())
        return output.getvalue()

    def test_invalid_direct_sibling_and_undated_rates_stop_before_any_send(self):
        never = Mock(side_effect=AssertionError)
        configs = (DIRECT + '\n[providers.mistral]\nmodels=["some-id"]\nregion="other"\n',
                   DIRECT + PRICE.replace("date = 2026-11-26\n", ""),
                   DIRECT + PRICE.replace('input_per_million = "2"', 'input_per_million = "-1"'))
        for config in configs:
            self.write(config)
            with patch.object(CredentialStore, "read", side_effect=AssertionError):
                self.cli("run", never, 2)
            self.assertFalse((self.root / "observations").exists())
        never.assert_not_called()

    def test_unpriced_receipt_settles_from_a_later_study_price_without_dispatch(self):
        capped = DIRECT + '\n[budget]\nmax_usd="2"\n'
        self.write(capped)
        never = Mock(side_effect=AssertionError)
        estimate = self.cli("estimate", never)
        self.assertIn("Unpriced", estimate)
        self.assertIn(f"{MODEL} input price (1 call)", estimate)
        self.assertIn(f"{MODEL} output price (1 call)", estimate)
        with patch.object(CredentialStore, "read", return_value={"openai": "fixture-key"}):
            self.assertIn("Cap stop", self.cli("run", never, 1))
            self.write(capped.replace('max_usd="2"', 'max_usd="unlimited"'))
            self.cli("run", never, 1)
            send = Mock(side_effect=paired_receipt)
            self.cli("resume", send)
            send.assert_called_once()
        plan = compile_plan(self.study(DIRECT))
        folder = plan.study.output / plan.run_id
        before, = records(folder)
        self.assertIsNone(before["cost_usd"])
        self.assertEqual(before["accounting"]["token_counts"]["input"], 19)
        with connect(folder, readonly=True) as db:
            saved = original_records(db)
            self.assertIsNone(json.loads(db.execute("SELECT price_snapshot FROM exposures").fetchone()[0])["entry"])
        self.write(DIRECT + PRICE)
        with patch.object(CredentialStore, "read", side_effect=AssertionError):
            self.assertRegex(self.cli("reconcile", never), r"(?m)^  Changed attempts +1$")
            row, = records(folder)
            self.assertEqual(Decimal(row["cost_usd"]), Decimal("0.000114"))
            applied = row["accounting"]["applied_price_snapshot"]["entry"]["operator_supplied"]
            self.assertEqual((applied["date"], applied["source"]), ("2026-11-26", "November provider agreement, section 3"))
            self.assertEqual(row["accounting"]["reconciliation_history"][0]["previous"]["exposure_state"], "unpriced")
            self.write(DIRECT + PRICE.replace('input_per_million = "2"', 'input_per_million = "80"'))
            self.assertRegex(self.cli("reconcile", never), r"(?m)^  Changed attempts +0$")
            self.assertRegex(self.cli("reconcile", never, locator=folder), r"(?m)^  Changed attempts +0$")
            self.assertEqual(records(folder)[0], row)
        with connect(folder, readonly=True) as db:
            self.assertEqual(original_records(db), saved)
        never.assert_not_called()

    def test_terra_cache_rates_settle_an_older_receipt_once(self):
        model = "gpt-6.1-terra"
        catalog = load_catalog()
        entry = snapshot(catalog, request("openai", model=model))["entry"]
        self.assertEqual(entry["retrieved"], "2026-11-27")
        for component, normal, long in (("cached", "0.05", "0.10"), ("write_short", "1.25", "2.50"),
                                        ("write_long", "2.50", "5.00")):
            self.assertEqual(token_rate(entry, component, 272000), Decimal(normal))
            self.assertEqual(token_rate(entry, component, 272001), Decimal(long))
        older = catalog | {"version": "earlier", "entries": [e for e in catalog["entries"] if model not in e["models"]]}
        (self.root / "prior.json").write_text(json.dumps(older), encoding="utf-8")
        config = (DIRECT + PRICE).replace(MODEL, model) + '\n[budget]\nprice_catalog="prior.json"\n'
        self.write(config)
        usage = {"input_tokens": 5000, "output_tokens": 100, "input_tokens_details": {
            "cached_tokens": 2000, "cache_write_tokens": 1000,
            "cache_write_tokens_details": {"ttl_30m_tokens": 600, "ttl_12h_tokens": 400}}}
        def send(req, credential, *, timeout):
            return {"receipt": "received", "http_status": 200, "raw_response": BODIES["openai"] | {"usage": usage},
                    "raw_request": req["wire"], "transport_mode": "direct"}
        with patch.object(CredentialStore, "read", return_value={"openai": "fixture-key"}):
            self.cli("run", send)
        folder = next(self.root.rglob("results.jsonl")).parent
        self.assertIsNone(records(folder)[0]["cost_usd"])
        with connect(folder, readonly=True) as db:
            before = original_records(db)
        never = Mock(side_effect=AssertionError("unexpected dispatch"))
        with patch.object(CredentialStore, "read", side_effect=AssertionError("unexpected credential lookup")):
            self.assertRegex(self.cli("reconcile", never, locator=folder), r"(?m)^  Changed attempts +1$")
            self.assertRegex(self.cli("reconcile", never, locator=folder), r"(?m)^  Changed attempts +0$")
        # Pinned operator rates for ordinary input and output are 2 and 4 USD per million.
        row, = records(folder)
        self.assertEqual(Decimal(row["cost_usd"]), Decimal("0.00625"))
        self.assertEqual(row["accounting"]["reconciliation_history"][0]["rule_version"], "supplemental-prices/1")
        with connect(folder, readonly=True) as db:
            self.assertEqual(original_records(db), before)
        never.assert_not_called()

    def test_model_price_provenance_in_campaign_and_terminal_model_error(self):
        self.write(DIRECT + PRICE)
        def rejection(req, credential, *, timeout):
            return {"receipt": "received", "http_status": 404, "raw_response": {"error": {"code": "model_not_found", "message": "Unknown model"}},
                    "raw_request": req["wire"], "transport_mode": "direct", "raw_format": "http_json"}
        send = Mock(side_effect=rejection)
        with patch.object(CredentialStore, "read", return_value={"openai": "fixture-key"}):
            self.cli("run", send, 1)
            self.cli("resume", send, 1)
            with redirect_stdout(io.StringIO()):
                self.assertEqual(main(["resume", str(self.path), "--resend-unknown"], dispatch=send), 1)
        send.assert_called_once()
        plan = compile_plan(self.study(DIRECT + PRICE))
        folder = plan.study.output / plan.run_id
        raw = json.loads((folder / "study.snapshot.json").read_text("utf-8"))
        entry = snapshot(raw["policy"]["budget"]["catalog"], plan.cells[0].request)["entry"]
        self.assertEqual(entry["operator_supplied"]["input_per_million"], "2")
        self.assertEqual(entry["usd_per_search"], "0.01")
        row, = records(folder)
        self.assertEqual((row["status"], row["error_class"]), ("received_error", "terminal"))

    def test_dated_catalog_tiers_and_scheduled_price_change(self):
        cats = load_catalog()
        for p, m in (("openai", "gpt-6.2-sol"), ("anthropic", "claude-sonnet-5-5"), ("gemini", "gemini-3.1-pro-preview"),
                     ("anthropic", "claude-fable-5-2"), ("xai", "grok-4.7"), ("mistral", "mistral-large-4-0")):
            entry = snapshot(cats, request(p, model=m))["entry"]
            self.assertEqual(entry["retrieved"], "2026-11-26")
            self.assertTrue(entry["sources"])
        for p, m, threshold, low, high in (("gemini", "gemini-3.1-pro-preview", 200001, "2", "4"),
                                           ("anthropic", "claude-haiku-5-5", 100001, "0.10", "0.50"),
                                           ("xai", "grok-4.7", 200000, "2", "4")):
            entry = snapshot(cats, request(p, model=m))["entry"]
            self.assertEqual([token_rate(entry, "input", n) for n in (threshold-1, threshold)], [Decimal(low), Decimal(high)])
        req = request("gemini", model="gemini-4-carbon")
        for day, expected in (("2026-11-30", "2"), ("2026-12-01", "4")):
            self.assertEqual(snapshot(cats, req, as_of=day)["entry"]["usd_per_million"]["input"], expected)

    def test_partial_historical_price_keeps_known_rates_and_new_long_context_terms(self):
        pro = snapshot(load_catalog(), request("gemini", model="gemini-3.1-pro-preview"))
        first = {"version": "contract", "entry": {"usd_per_million": {"output": "9"}, "usd_per_search": "0.02"}}
        merged = _supplement(first, pro)
        entry = merged["entry"]
        self.assertEqual(token_rate(entry, "input", 200000), Decimal("2"))
        self.assertEqual(token_rate(entry, "input", 200001), Decimal("4"))
        self.assertEqual(token_rate(entry, "output", 200001), Decimal("9"))
        self.assertEqual(entry["usd_per_search"], "0.02")
        self.assertEqual(_supplement(merged, pro), merged)
