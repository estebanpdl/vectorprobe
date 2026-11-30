from decimal import Decimal
from unittest import TestCase

from vectorprobe.accounting.pricing import BUILTIN, load_catalog, quote, snapshot
from vectorprobe.providers.search_evidence import search_evidence
from vectorprobe.accounting.usage import account
from tests.support.providers import BODIES, request


MODELS = {"openai": "gpt-6-luna", "anthropic": "claude-haiku-4-5-20251001", "gemini": "gemini-3.5-flash-lite"}


def priced(provider, search=False, *, catalog=None, **patch):
    req = request(provider, model=MODELS[provider], web_search=search, **patch)
    return req, snapshot(load_catalog(catalog), req)


def observed(provider, body, *, search=False, charge=None):
    req, prices = priced(provider, search)
    outcome = {"status": "answered", "search_evidence": search_evidence(provider, body, search)}
    return account(req, prices, {"body": body, "reported_charge": charge}, outcome)


class PricingTests(TestCase):
    def test_model_route_and_decimal_zero_or_missing_rate(self):
        req, prices = priced("openai")
        self.assertEqual(prices["entry"]["retrieved"], "2026-11-25")
        self.assertIsNone(snapshot(load_catalog(), req | {"region": "custom"})["entry"])
        entry = prices["entry"]
        entry["usd_per_million"] = dict.fromkeys(entry["usd_per_million"], "0")
        self.assertEqual(quote(req, prices).bound, Decimal(0))
        del entry["usd_per_million"]["output"]
        estimate = quote(req, prices)
        self.assertEqual(estimate.missing, ["missing output price"])
        self.assertIsNone(estimate.bound)
        self.assertIsNone(quote(req, prices | {"entry": None}).bound)

    def test_charge_takes_precedence_and_preserves_both_accounting_methods(self):
        body = {"status": "completed", "output": [{"type": "message"}],
                "usage": {"input_tokens": 19, "output_tokens": 19, "output_tokens_details": {"reasoning_tokens": 12}}}
        for amount in ("0", "0.002007"):
            charge = {"currency": "USD", "amount": amount, "source": "fixture provider charge receipt"}
            state, cost, details = observed("openai", body, charge=charge)
            self.assertEqual((state, cost, details["reported_charge"], details["kind"]), ("settled", amount, charge, "reported"))
            self.assertEqual(Decimal(details["calculated_usd"]), Decimal("0.0000114"))
            self.assertEqual((details["token_counts"]["total"], details["token_counts"]["reasoning"]), (38, 12))
        charge = {"currency": "EUR", "amount": "4.20", "source": "fixture provider charge receipt"}
        _, cost, details = observed("openai", body, charge=charge)
        self.assertEqual(details["reported_charge"], charge)
        self.assertEqual((details["kind"], Decimal(cost)), ("calculated", Decimal("0.0000114")))

    def test_openai_cache_tiers_long_context_and_completed_search_actions(self):
        usage = {"input_tokens": 300000, "output_tokens": 500, "output_tokens_details": {"reasoning_tokens": 450},
                 "input_tokens_details": {"cached_tokens": 3000, "cache_write_tokens": 2500,
                     "cache_write_tokens_details": {"ttl_30m_tokens": 2000, "ttl_12h_tokens": 500}}}
        actions = [{"type": "web_search_call", "status": "completed", "id": key, "action": {"type": kind}}
                   for key, kind in [("s", "search"), ("s", "search"), ("p", "open_page"), ("f", "find_in_page")]]
        body = {"status": "completed", "output": actions, "usage": usage}
        state, cost, detail = observed("openai", body, search=True)
        self.assertEqual((state, detail["counts"]["search"], detail["counts"]["input"]), ("settled", 1, 294500))
        self.assertEqual(Decimal(cost), Decimal("0.070085"))
        actions[0]["action"] = {}
        self.assertIsNone(observed("openai", body, search=True)[1])

    def test_anthropic_cache_splits_reported_search_zero_and_mixed_error(self):
        usage = {"input_tokens": 9, "output_tokens": 12, "cache_creation_input_tokens": 10,
                 "cache_creation": {"ephemeral_5m_input_tokens": 7, "ephemeral_1h_input_tokens": 3},
                 "cache_read_input_tokens": 11, "server_tool_use": {"web_search_requests": 1}}
        body = {"content": [{"type": "web_search_tool_result", "content": {"type": "web_search_tool_result_error"}}],
                "usage": usage}
        _, cost, _ = observed("anthropic", body, search=True)
        self.assertEqual(Decimal(cost), Decimal("0.01008485"))
        usage["server_tool_use"]["web_search_requests"] = 0
        self.assertEqual(Decimal(observed("anthropic", body, search=True)[1]), Decimal("0.00008485"))
        del usage["server_tool_use"]
        self.assertIsNone(observed("anthropic", body, search=True)[1])

    def test_gemini_usage_and_grounding_lower_bound(self):
        usage = {"promptTokenCount": 12, "cachedContentTokenCount": 2, "toolUsePromptTokenCount": 4,
                 "candidatesTokenCount": 6, "thoughtsTokenCount": 8, "totalTokenCount": 30}
        body = {"usageMetadata": usage}
        _, cost, detail = observed("gemini", body)
        self.assertEqual(Decimal(cost), Decimal("0.00003926"))
        self.assertEqual(detail["token_counts"], {"input": 16, "output": 14, "reported_total": 30, "total": 30,
                                                 "cached_input": 2, "cache_write": None, "reasoning": 8})
        body["candidates"] = [{"groundingMetadata": {"webSearchQueries": ["one", "", "one", "two"]}}]
        state, cost, detail = observed("gemini", body, search=True)
        self.assertEqual((state, cost, detail["counts"]["search"]), ("unpriced", None, 2))
        self.assertEqual(Decimal(detail["known_subtotal_usd"]), Decimal("0.02803926"))
        self.assertIn("omit billed queries", " ".join(detail["missing"]))
        self.assertIsNone(observed("gemini", body)[1])  # Unexpected grounding on a search-off receipt.

    def test_search_bounds_use_wire_limits_even_with_free_tool_price(self):
        for provider in MODELS:
            req, prices = priced(provider, True, wire={"tools": [{}]})
            prices["entry"]["usd_per_search"] = "0"
            self.assertIsNone(quote(req, prices).bound)
        req, prices = priced("anthropic", True, wire={"tools": [{"max_uses": 1}]})
        self.assertEqual(quote(req, prices).bound, Decimal("0.81043"))

    def test_receipt_calibration_is_model_specific_and_old_snapshots_retain_their_estimates(self):
        prompt = "What color is a clear daytime sky? Answer in one word."
        for provider, previous, off, on in (("openai", 30, 19, 4455), ("anthropic", 526, 21, 2227), ("gemini", 30, 14, 14)):
            with self.subTest(provider=provider):
                req, prices = priced(provider, True, catalog=BUILTIN.with_name("prices-2026-11-27.2.json"),
                                     prompt=prompt, system_prompt=None, wire={"tools": [{"max_uses": 1}]})
                current = quote(req, prices)
                self.assertEqual(current.expected_input, on)
                self.assertEqual(quote(req | {"web_search": False}, prices).expected_input, off)
                allowance = prices.pop("input_allowance")
                self.assertEqual(set(allowance["receipts"]), {"off", "on"})
                self.assertEqual(quote(req | {"web_search": False}, prices).expected_input, 30)
                adjustment = prices["entry"].pop("search_input_adjustment", None)
                if adjustment:
                    self.assertEqual(adjustment["date"], "2026-11-26")
                    self.assertIn("receipt", adjustment["source"])
                legacy = quote(req, prices)
                self.assertEqual((legacy.expected_input, legacy.bound), (previous, current.bound))
        req, _ = priced("openai", True, prompt=prompt, system_prompt=None)
        req["model"] = "gpt-6.2-astra"
        previous = load_catalog(BUILTIN.with_name("prices-2026-11-27.2.json"))
        self.assertEqual(quote(req, snapshot(previous, req)).expected_input, 30)

    def test_unsampled_model_uses_provider_receipts_without_borrowing_prices(self):
        catalog = load_catalog()
        req = request("openai", model="unlisted-search-model", web_search=True, generation={})
        prices = snapshot(catalog, req)
        forecast = quote(req, prices)
        self.assertEqual((forecast.expected_searches, forecast.expected_input, forecast.expected_output),
                         (3, 24528, 667))
        self.assertIn("12 receipts for provider fallback gpt-6-luna on direct", forecast.search_basis)
        self.assertIsNone(prices["entry"])
        self.assertIn("missing input price", forecast.missing)
        self.assertIsNone(forecast.bound)
        self.assertNotIn("search_estimate", snapshot(catalog, req | {"web_search": False}))

        measured = req | {"model": "gpt-6.1-terra"}
        own = quote(measured, snapshot(catalog, measured))
        self.assertEqual((own.expected_searches, own.expected_input), (2, 17338))
        self.assertIn("this model and requested route", own.search_basis)

        del catalog["search_estimate"]["provider_fallback"]
        original = snapshot(catalog, req)
        self.assertNotIn("search_estimate", original)
        self.assertEqual(quote(req, original).expected_searches, 1)

    def test_gateway_fallback_shares_exa_samples_only_for_exa_estimates(self):
        catalog = load_catalog()
        req = request("openrouter", model="other/model", route="other/route", web_search=True,
                      search_options={"engine": "exa", "max_uses": 2})
        forecast = quote(req, snapshot(catalog, req))
        self.assertEqual((forecast.expected_searches, forecast.expected_input), (2, 26530))
        self.assertIn("provider fallback deepseek/deepseek-v4-flash-0731 on baseten/fp32", forecast.search_basis)
        native = req | {"search_options": {"engine": "native"}}
        prices = snapshot(catalog, native)
        self.assertNotIn("search_estimate", prices)
        self.assertEqual(quote(native, prices).expected_searches, 1)

    def test_absent_anthropic_counter_requires_a_complete_message_without_tool_evidence(self):
        body = BODIES["anthropic"] | {"usage": {"input_tokens": 2227, "output_tokens": 5}}
        state, cost, detail = observed("anthropic", body, search=True)
        self.assertEqual((state, Decimal(cost), detail["counts"]["search"]), ("settled", Decimal("0.002252"), 0))
        self.assertEqual(search_evidence("anthropic", body, True)["observed"], "not_used")
        cases = (
            {"stop_reason": "pause_turn"}, {"stop_reason": "max_tokens"}, {"content": []}, {"content": [None]},
            {"content": [{"type": "server_tool_use", "name": "web_search"}]},
            {"content": [{"type": "text"}]}, {"content": [{"type": "future_block"}]}, {"usage": {}},
            {"usage": body["usage"] | {"server_tool_use": None}},
            {"usage": body["usage"] | {"server_tool_use": {}}},
            {"usage": body["usage"] | {"server_tool_use": {"web_search_requests": False}}},
        )
        for delta in cases:
            with self.subTest(delta=delta):
                partial = body | delta
                state, cost, detail = observed("anthropic", partial, search=True)
                self.assertIsNone(cost)
                self.assertIn("missing billed web_search_requests", detail["missing"])
                self.assertNotEqual(search_evidence("anthropic", partial, True)["observed"], "not_used")

    def test_openai_complete_zero_and_gemini_missing_metadata_have_different_billing_evidence(self):
        body = BODIES["openai"]
        self.assertEqual(observed("openai", body, search=True)[0], "settled")
        self.assertEqual(search_evidence("openai", body, True)["observed"], "not_used")
        for delta in ({"status": "incomplete"}, {"output": []}, {"output": [{"type": "message", "content": []}]},
                      {"output": [{"type": "message", "content": [{"type": "output_text"}]}]}):
            partial = body | delta
            self.assertIsNone(observed("openai", partial, search=True)[1])
            self.assertEqual(search_evidence("openai", partial, True)["observed"], "unknown")
        for meta in ({}, {"groundingMetadata": {"webSearchQueries": []}}):
            body = BODIES["gemini"] | {"candidates": [BODIES["gemini"]["candidates"][0] | meta],
                                      "usageMetadata": {"promptTokenCount": 14, "candidatesTokenCount": 1}}
            state, cost, detail = observed("gemini", body, search=True)
            self.assertEqual((state, cost, detail["counts"]["search"]), ("unpriced", None, 0))
            self.assertEqual(Decimal(detail["known_subtotal_usd"]), Decimal("0.0000067"))
            self.assertEqual(search_evidence("gemini", body, True)["observed"], "unknown")
