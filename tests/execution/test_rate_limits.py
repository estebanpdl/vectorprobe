from decimal import Decimal
import json
from unittest.mock import Mock, patch

from vectorprobe.execution.adapter import fake_transport
from vectorprobe.auth.store import CredentialStore
from vectorprobe.execution.journal import connect
from vectorprobe.planning.planner import compile_plan
from vectorprobe.accounting.pricing import load_catalog, quote, snapshot
from vectorprobe.evidence.evidence import received_error
from vectorprobe.evidence.route_evidence import reported_charge
from vectorprobe.execution.runner import publish, resume
from vectorprobe.accounting.spend import balance, CapStop, check_cap
from tests.support import ROW, StudyCase
from tests.support.campaigns import TestClock, records, silent
from tests.support.providers import http_body
from tests.support.studies import CONFIG


MODEL = "deepseek/deepseek-v4.1-flash"
GATEWAY = f'''schema_version=1
[study]
id="congestion"
languages=["en"]
[output]
directory="observations"
[run]
transport="direct"
[operations]
max_attempts=3
max_in_flight=1
[providers.openrouter]
zdr=false
models=["{MODEL}"]
[providers.openrouter.model_settings."{MODEL}"]
route="featherless/fp8"
''' + ROW


def pressure(**metadata):
    return {"error": {"code": 429, "message": "Provider returned error", "metadata": {
        "provider_error_code": "rate_limit_exceeded", "limit_source": "upstream_provider_shared_pool",
        "provider_name": "Featherless", "is_byok": False, **metadata}}}


def report(body, status=429, *, hint=None, charge=None):
    return {"receipt": "received_error" if status >= 400 else "received", "transport_mode": "direct",
            "raw_response": body, "http_status": status, "retry_after": hint,
            "reported_charge": charge or reported_charge("openrouter", body, failed=status >= 400)}


class RateLimitTests(StudyCase):
    def setUp(self):
        super().setUp()
        self.clock = TestClock()
        self.enterContext(patch.object(CredentialStore, "read", return_value={
            "openrouter": "local-fixture", "openai": "local-fixture"}))
        self.enterContext(patch("vectorprobe.providers.campaign_transport.dispatch_once", side_effect=AssertionError))

    def campaign(self, config=GATEWAY, runs=1):
        plan = compile_plan(self.study(config, runs=runs))
        return plan, plan.study.output / plan.run_id

    def test_pinned_shared_pool_retry_keeps_the_original_exposure_in_the_cap(self):
        plan, directory = self.campaign()
        request = plan.cells[0].request
        prices = snapshot(load_catalog(), request)
        self.assertIsNone(quote(request, prices).bound)
        upper = quote(request, prices, gateway_credits_confirmed=True).bound
        self.assertEqual(upper, Decimal("0.1179648"))
        response = http_body("openrouter", False, model=MODEL, upstream="Featherless")
        rejected = pressure()
        dispatch = Mock(side_effect=[report(rejected), report(response, 200)])
        self.assertEqual(publish(plan, fake_transport, silent, dispatch=dispatch, clock=self.clock), {"answered": 1})
        first, second = records(directory, "attempts.jsonl")
        policy = first["outcome"]["retry_policy"]
        self.assertEqual((policy["classification"], policy["reason"], policy["decision"], policy["wait_source"]),
                         ("transient", "rate_limit_exceeded", "bounded open exposure", "exponential backoff"))
        self.assertEqual((first["raw_response"], first["exposure"], first["cost_usd"], first["reservation_usd"]),
                         (rejected, "unresolved", None, None))
        self.assertIsNone(first["billing_evidence"])
        self.assertEqual((second["ordinal"], second["admission_reason"], second["wait_seconds"]), (2, "retry", 1.25))
        self.assertEqual(first["job_id"], second["job_id"])
        self.assertNotEqual(first["attempt_id"], second["attempt_id"])
        with connect(directory, readonly=True) as db:
            view = balance(db)
            self.assertEqual((view.reserved, view.unknown, view.settled), (upper, 0, Decimal("0.000005")))
            with self.assertRaises(CapStop):
                check_cap(db, str(upper), Decimal("0"))
        row, = records(directory)
        self.assertEqual(row["outstanding_exposure"][0]["upper_usd"], str(upper))

    def test_receipt_bound_covers_all_permitted_tools_and_request_fees(self):
        req = self.campaign()[0].cells[0].request
        prices = snapshot(load_catalog(), req)
        entry = prices["entry"] | {"usd_per_request": "0.1", "usd_per_search": "0.007"}
        prices = prices | {"entry": entry}
        single = quote(req, prices, gateway_credits_confirmed=True).bound
        self.assertEqual(single, Decimal("0.2179648"))
        params = {"engine": "exa", "max_uses": 2, "max_results": 5}
        req = req | {"web_search": True, "wire": req["wire"] | {"tools": [{"type": "openrouter:web_search", "parameters": params}]}}
        self.assertEqual(quote(req, prices, gateway_credits_confirmed=True).bound, 3 * single + Decimal("0.014"))
        del params["max_uses"]
        self.assertIsNone(quote(req, prices, gateway_credits_confirmed=True).bound)

    def test_direct_nonempty_or_unbounded_rejections_need_explicit_action(self):
        base = {"error": {"code": "rate_limit_exceeded"}}
        cases = [
            ("zero usage", CONFIG, base | {"usage": {"input_tokens": 0}}, None, "reported charge or usage"),
            ("content", CONFIG, base | {"output": [{"text": "partial"}]}, None, "response content or stream events"),
            ("unbounded tools", CONFIG + "web_search=[true]\n", base, None, "unbounded prior exposure"),
            ("charge", CONFIG, base, {"currency": "USD", "amount": "0.01", "source": "meter"}, "reported charge or usage"),
            ("wrong route", GATEWAY, pressure(provider_name="Other"), None, "unverified or mismatched route"),
            ("conflicting endpoint", GATEWAY, pressure(endpoint_tag="featherless/other"), None, "unverified or mismatched route"),
            ("missing route", GATEWAY, pressure(provider_name=None), None, "unverified or mismatched route"),
            ("unknown funding", GATEWAY, pressure(is_byok=None), None, "unbounded prior exposure"),
            ("conflicting funding", GATEWAY, pressure() | {"usage": {"is_byok": True}}, None, "unbounded prior exposure"),
            ("nested usage", GATEWAY, pressure(raw=json.dumps({"usage": {"total_tokens": 0}})), None, "reported charge or usage"),
        ]
        for i, (name, config, body, charge, decision) in enumerate(cases):
            with self.subTest(name):
                plan, directory = self.campaign(config.replace("observations", f"case-{i}"))
                dispatch = Mock(return_value=report(body, charge=charge))
                publish(plan, fake_transport, silent, dispatch=dispatch, clock=self.clock)
                resume(directory, fake_transport, silent, dispatch=dispatch, clock=self.clock)
                dispatch.assert_called_once()
                attempt, = records(directory, "attempts.jsonl")
                self.assertEqual(attempt["outcome"]["retry_policy"]["decision"], decision)
                self.assertFalse(attempt["outcome"]["safe_to_retry"])
                self.assertEqual(attempt["cost_usd"], "0.01" if charge else None)

    def test_conflicting_unavailable_receipt_requires_explicit_resend(self):
        busy = {"code": "server_is_overloaded"}
        quota = {"type": "invalid_request_error", "message": "Daily quota exceeded."}
        cases = [
            ("mixed", {"error": busy | quota}),
            ("no overload code", {"error": quota | {"code": "invalid_request_error"}}),
            ("terminal type", {"error": busy | {"type": "permission_error"}}),
            ("terminal code", {"error": {"code": "invalid_api_key", "type": "overloaded_error"}}),
            ("daily quota", {"error": busy | {"message": "Daily quota exceeded."}}),
            ("hard quota", {"error": busy | {"message": "Hard quota exceeded."}}),
            ("policy code", {"error": {"code": "image_content_policy_violation", "type": "overloaded_error"}}),
            ("policy envelope", {"error": busy, "error_type": "content_policy_violation"}),
        ]
        for i, (name, body) in enumerate(cases):
            with self.subTest(name):
                config = CONFIG.replace("observations", f"mixed-{i}") + "[operations]\nmax_attempts=2\nmax_in_flight=1\n"
                plan, directory = self.campaign(config)
                dispatch = Mock(return_value=report(body, 503))
                publish(plan, fake_transport, silent, dispatch=dispatch, clock=self.clock)
                dispatch.assert_called_once()
                resume(directory, fake_transport, silent, dispatch=dispatch, clock=self.clock)
                dispatch.assert_called_once()
                first, = records(directory, "attempts.jsonl")
                self.assertEqual(first["outcome"]["error_class"], "transient")
                self.assertFalse(first["outcome"]["safe_to_retry"])
                self.assertEqual((first["raw_response"], first["billing_evidence"], first["exposure"]),
                                 (body, None, "unresolved"))
                if name == "no overload code":
                    self.assertNotIn("retry_policy", first["outcome"])
                else:
                    self.assertEqual(first["outcome"]["retry_policy"]["decision"],
                                     "terminal signal requires unbilled evidence")
                dispatch.return_value = report(http_body("openai", False), 200)
                counts = resume(directory, fake_transport, silent, dispatch=dispatch, clock=self.clock, resend=True)[1]
                self.assertEqual(counts, {"answered": 1})
                self.assertEqual(dispatch.call_count, 2)
                original, replacement = records(directory, "attempts.jsonl")
                self.assertEqual(original, first)
                self.assertEqual((replacement["admission_reason"], replacement["resend_of_attempt_id"]),
                                 ("resend_received_error", first["attempt_id"]))
                outstanding, = records(directory)[0]["outstanding_exposure"]
                self.assertEqual((outstanding["attempt_id"], outstanding["state"]), (first["attempt_id"], "unresolved"))

    def test_conflict_checks_transport_status_and_billing_scope_independently(self):
        grpc = {"reason": "provider_busy", "message": "Daily quota exceeded."}
        outcome = received_error("xai", None, grpc, grpc_status="UNAVAILABLE")
        self.assertEqual((outcome["error_class"], outcome["pressure_reason"]), ("transient", "provider_busy"))
        self.assertTrue(outcome["terminal_signal"])
        self.assertFalse(outcome["safe_to_retry"])

        gemini = {"error": {"code": 500, "status": "INTERNAL", "message": "Daily quota exceeded."}}
        confirmed = received_error("gemini", 500, gemini)
        self.assertEqual(confirmed["billing_evidence"]["kind"], "documented_unbilled")
        self.assertTrue(confirmed["safe_to_retry"])
        for search, response in ((True, gemini), (False, gemini | {"usageMetadata": {"promptTokenCount": 1}})):
            unconfirmed = received_error("gemini", 500, response, search_requested=search)
            self.assertEqual(unconfirmed["error_class"], "transient")
            self.assertIsNone(unconfirmed["billing_evidence"])
            self.assertFalse(unconfirmed["safe_to_retry"])

    def test_ordinary_overload_and_confirmed_unbilled_conflict_can_retry(self):
        busy = {"code": "server_is_overloaded", "message": "Provider is busy."}
        mixed = busy | {"type": "invalid_request_error", "message": "Daily quota exceeded."}
        unbilled = {"kind": "documented_unbilled", "scope": "entire attempt", "source": "fixture statement"}
        for name, error, billing, exposure, decision in (
            ("busy", busy, None, "unresolved", "bounded open exposure"),
            ("confirmed", mixed, unbilled, "uncharged", "confirmed uncharged"),
        ):
            with self.subTest(name):
                plan, directory = self.campaign(CONFIG.replace("observations", name) + "[operations]\nmax_attempts=2\n")
                rejected = report({"error": error}, 503) | {"billing_evidence": billing}
                dispatch = Mock(side_effect=[rejected, report(http_body("openai", False), 200)])
                self.assertEqual(publish(plan, fake_transport, silent, dispatch=dispatch, clock=self.clock), {"answered": 1})
                self.assertEqual(dispatch.call_count, 2)
                first, second = records(directory, "attempts.jsonl")
                self.assertEqual((first["billing_evidence"], first["exposure"]), (billing, exposure))
                self.assertTrue(first["outcome"]["safe_to_retry"])
                self.assertEqual(first["outcome"]["retry_policy"]["decision"], decision)
                self.assertEqual((second["ordinal"], second["admission_reason"]), (2, "retry"))

    def test_native_busy_honors_header_and_allowance_across_invocations(self):
        plan, directory = self.campaign(CONFIG + "[operations]\nmax_attempts=2\nretry_window_seconds=600\n")
        busy = {"error": {"code": "server_is_overloaded"}}
        dispatch = Mock(return_value=report(busy, 503, hint="450"))
        publish(plan, fake_transport, silent, dispatch=dispatch, clock=self.clock)
        resume(directory, fake_transport, silent, dispatch=dispatch, clock=self.clock)
        dispatch.assert_called_once()
        first, = records(directory, "attempts.jsonl")
        self.assertEqual(first["outcome"]["retry_policy"]["delay_seconds"], 450)
        self.assertEqual(first["outcome"]["retry_policy"]["wait_source"], "server delay")
        self.clock.t += 450
        resume(directory, fake_transport, silent, dispatch=dispatch, clock=self.clock)
        self.clock.t += 900
        resume(directory, fake_transport, silent, dispatch=dispatch, clock=self.clock)
        self.assertEqual(dispatch.call_count, 2)
        self.assertEqual(records(directory)[0]["normal_attempts_remaining"], 0)

    def test_native_rate_limit_rechecks_cap_before_an_ordinary_retry(self):
        req = self.campaign(CONFIG)[0].cells[0].request
        upper = quote(req, snapshot(load_catalog(), req)).bound
        plan, directory = self.campaign(CONFIG + f'\n[budget]\nmax_usd="{upper}"\n')
        dispatch = Mock(return_value=report({"error": {"code": "rate_limit_exceeded"}}))
        stops = []
        publish(plan, fake_transport, silent, dispatch=dispatch, clock=self.clock,
                on_stop=lambda job, reason: stops.append(reason))
        dispatch.assert_called_once()
        self.assertIn("outstanding", stops[0])
        with connect(directory, readonly=True) as db:
            self.assertEqual(balance(db).reserved, upper)

    def test_durable_route_breaker_allows_a_second_pin_on_the_same_provider(self):
        other = "mistralai/mistral-small-2603"
        config = GATEWAY.replace(f'models=["{MODEL}"]', f'models=["{MODEL}","{other}"]')
        config += f'\n[providers.openrouter.model_settings."{other}"]\nroute="mistral/zdr"\n'
        plan, directory = self.campaign(config, runs=4)
        calls = []
        stops = []
        def dispatch(req, credential, **kwargs):
            calls.append(req["model"])
            if req["model"] == MODEL:
                return report(pressure())
            return report(http_body("openrouter", False, model=other), 200)
        publish(plan, fake_transport, silent, dispatch=dispatch, clock=self.clock,
                on_stop=lambda job, why: stops.append(why))
        self.assertEqual((calls.count(MODEL), calls.count(other), len(stops)), (3, 4, 1))
        self.assertIn("Route paused | openrouter/featherless/fp8", stops[0])
        with connect(directory, readonly=True) as db:
            row, = db.execute("SELECT * FROM route_limits WHERE paused_until>0")
            self.assertEqual(row["consecutive"], 3)
            until = row["paused_until"]
        resume(directory, fake_transport, silent, dispatch=dispatch, clock=self.clock)
        self.assertEqual(len(calls), 7)
        self.clock.t = until
        success = Mock(return_value=report(http_body("openrouter", False, model=MODEL, upstream="Featherless"), 200))
        resume(directory, fake_transport, silent, dispatch=success, clock=self.clock)
        self.assertEqual(success.call_count, 4)
        self.assertTrue(all(r["status"] == "answered" for r in records(directory)))

    def test_quota_and_untyped_errors_do_not_qualify_for_bounded_retries(self):
        for status, body, classification in [
            (402, pressure(), "terminal"),
            (429, pressure(provider_error_code="insufficient_quota"), "terminal"),
            (429, pressure(limit_source="daily_quota"), "terminal"),
            (429, pressure(provider_error_code="invalid_api_key"), "terminal"),
            (429, {"error": {"code": 429, "message": "Provider returned error"}}, "unclassified"),
            (503, {"error": {"code": 503}}, "transient"),
        ]:
            with self.subTest(status=status, body=body):
                receipt = received_error("openrouter", status, body)
                self.assertEqual(receipt["error_class"], classification)
                self.assertNotIn("pressure_reason", receipt)
                self.assertFalse(receipt["safe_to_retry"])

    def test_documented_direct_shapes_and_a_contradicted_billing_rule(self):
        gemini = {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED", "details": [
            {"violations": [{"quotaId": "RequestsPerMinutePerProjectPerModel"}]}]}}
        for provider, status, body, grpc in [
            ("anthropic", 529, {"type": "error", "error": {"type": "overloaded_error"}}, None),
            ("gemini", 429, gemini, None),
            ("mistral", 429, {"type": "rate_limit_error", "code": 429}, None),
            ("xai", None, {"code": 8, "message": "per minute rate limit"}, "RESOURCE_EXHAUSTED"),
        ]:
            with self.subTest(provider):
                receipt = received_error(provider, status, body, grpc_status=grpc)
                self.assertEqual(receipt["error_class"], "transient")
                self.assertTrue(receipt["pressure_reason"])
        anthropic = {"type": "error", "error": {"type": "rate_limit_error"}}
        self.assertTrue(received_error("anthropic", 429, anthropic)["safe_to_retry"])
        receipt = received_error("anthropic", 429, anthropic | {"usage": {"input_tokens": 0}})
        self.assertFalse(receipt["safe_to_retry"])
        self.assertIsNone(receipt["billing_evidence"])
