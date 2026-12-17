"""Exercise learning through receipt commit, interrupted recovery, replay, and CLI exchange."""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from unittest.mock import Mock, patch

from tests.support import ROW, StudyCase, forbid_provider_key_reads
from tests.support.blueprint_models import DRAFT_MODEL, DRAFT_STUDY, write_draft_prices
from tests.support.campaigns import Interrupted, TestClock, interrupt, records, silent
from tests.support.reasoning import study_text
from vectorprobe.auth import protection
from vectorprobe.auth.store import CredentialStore
from vectorprobe.cli import main
from vectorprobe.configuration.schema import StudyError
from vectorprobe.execution.adapter import fake_transport
from vectorprobe.execution.campaign import read_campaign
from vectorprobe.execution.journal import connect
from vectorprobe.execution.runner import publish, resume
from vectorprobe.knowledge import ledger
from vectorprobe.knowledge.evidence import lookup, rebuild
from vectorprobe.knowledge.observations import attempt_observation
from vectorprobe.knowledge.reliability import summarize
from vectorprobe.planning.planner import compile_plan


DIRECT = DRAFT_STUDY + ROW + '\n[budget]\nprice_catalog="prices.json"\n[run]\ntransport="direct"\n'
ERROR = dict(code="unsupported_parameter", type="invalid_request_error",
             param="reasoning.effort", message="Unsupported effort. Espera…")


def answer(req, output=17, reasoning=5):
    body = fake_transport(req["wire"])
    body["usage"] = {"input_tokens": 12, "output_tokens": output,
                     "output_tokens_details": {"reasoning_tokens": reasoning}}
    return dict(receipt="received", raw_response=body, http_status=200, transport_mode="direct")


def reject(error=ERROR, *, status=400):
    return dict(receipt="received_error", http_status=status, raw_response={"error": error},
                transport_mode="direct")


class KnowledgeTests(StudyCase):
    def setUp(self):
        super().setUp()
        write_draft_prices(self.root)
        self.enterContext(forbid_provider_key_reads())
        self.enterContext(patch.object(CredentialStore, "read", return_value={"openai": "test-only-key"}))
        self.enterContext(patch("vectorprobe.providers.direct.subprocess.run", side_effect=AssertionError))
        self.home = protection.home_path()
        self.file = self.home / "knowledge" / "observations.jsonl"

    def invoke(self, *args, code=0, dispatch=None, machine=True):
        argv = list(map(str, args)) + (["--json"] if machine else [])
        with redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
            rc = main(argv, dispatch=dispatch)
        self.assertEqual(rc, code, err.getvalue())
        if not out.getvalue() and code:
            return err.getvalue()
        if machine:
            self.assertEqual(err.getvalue(), "")
            return json.loads(out.getvalue())
        return out.getvalue()

    def assert_cleared(self):
        self.assertEqual(ledger.read(), [])
        self.assertEqual(ledger.read_attempts(), [])
        cutoff, = [json.loads(line) for line in self.file.read_bytes().splitlines()]
        self.assertEqual(cutoff, dict(version=1, kind="exclusion", provider=None, model=None,
                                      through=cutoff["through"]))

    def test_received_answers_and_median_cost_leave_bounds_and_admissions_intact(self):
        cfg = DIRECT.replace("[study]", '[study]\nsystem_prompt="private system text"')
        self.write(cfg)
        initial = self.invoke("estimate", self.path)["pricing"]["selected"]
        self.assertFalse(self.file.exists())
        samples = iter([(10, 2), (20, 4), (200, 12)])
        self.write(cfg + "repetitions=3\n")
        result = self.invoke("run", self.path, dispatch=lambda req, *_a, **_k: answer(req, *next(samples)))
        self.assertEqual(result["results"]["counts"], {"answered": 3})
        self.assertEqual(self.invoke("resume", self.path)["results"]["calls"], 0)
        protection.check_private(self.file)
        raw = self.file.read_text("utf-8")
        for text in ("Where do leaves", "private system text", "Offline fixture response", "test-only-key", "raw_request"):
            self.assertNotIn(text, raw)
        rows = ledger.read()
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[0]["usage"], {"input": 12, "output": 10, "reasoning": 2})
        self.assertIsNotNone(rows[0]["cost_usd"])
        self.assertEqual(rows[0]["campaign"], result["run_id"])
        self.assertEqual(rows[0]["adapter"], "openai-direct/1")
        self.write(cfg + 'key="next"\n')
        report = self.invoke("estimate", self.path)
        selected = report["pricing"]["selected"]
        self.assertEqual(selected["upper_usd"], initial["upper_usd"])
        self.assertNotEqual(selected["estimated_usd"], initial["estimated_usd"])
        group, = selected["groups"]
        self.assertEqual((group["expected_output"], group["expected_reasoning"], group["expected_non_reasoning"]),
                         (20, 4, 16))
        tokens, = group["learned_tokens"]
        self.assertEqual(tokens["output"], {"count": 3, "median": 20, "p90": 200})
        self.assertEqual(tokens["reasoning"]["p90"], 12)
        text = self.invoke("estimate", self.path, machine=False)
        self.assertRegex(text, r"total +1 +1 +[0-9.]+ +1 of 1 +0")
        self.assertIn("✓ Answered", text)
        self.assertNotIn("200 p90", text)
        self.assertNotIn(result["run_id"][:8], text)
        self.write(cfg + 'key="changed"\nweb_search=[true]\n')
        other = self.invoke("estimate", self.path)
        self.assertFalse(other["pricing"]["selected"]["groups"][0]["learned_tokens"])
        self.assertEqual(raw, self.file.read_text("utf-8"))

    def test_prior_rejection_is_unsupported_but_sent_and_later_answer_clears_it(self):
        cfg = study_text("openai", "future-model", [False], 'transport="direct"\nrepetitions=2\n')
        self.write(cfg)
        rejected = self.invoke("run", self.path, dispatch=Mock(return_value=reject()), code=1)
        self.assertEqual(rejected["results"]["counts"], {"received_error": 1, "unsupported": 1})
        row, = ledger.read()
        self.assertEqual(row["error"], {k: ERROR[k] for k in ("code", "type", "message")})
        self.assertEqual(row["control"], "reasoning.effort")
        self.assertEqual(row["condition"]["effort"], "none")
        self.write(cfg + 'key="new-study"\n')
        for verb in ("validate", "estimate"):
            data = self.invoke(verb, self.path)
            self.assertEqual((data["eligible_calls"], data["unverified_calls"]), (2, 2))
            self.assertEqual(data["unconfirmed"][0]["source_kind"], "learned")
            text = self.invoke(verb, self.path, machine=False)
            self.assertEqual(data["capability_groups"]["unsupported"]["rejected_cells"], 2)
            self.assertIn("✗ Unsupported", text)
            self.assertIn("Tried again in each run; an answer marks it supported.", text)
            self.assertRegex(text, "future-model +reasoning off")
            self.assertIn("reasoning.effort = none", text)
            self.assertNotIn("Warning", text)
            self.assertNotIn("Vectorprobe expects", text)
        sent = Mock(side_effect=lambda req, *_a, **_k: answer(req))
        text = self.invoke("run", self.path, dispatch=sent, machine=False)
        self.assertIn("✗ Unsupported", text)
        self.assertIn("reasoning.effort = none", text)
        self.assertNotIn("Warning", text)
        self.assertNotIn("Vectorprobe expects", text)
        self.assertEqual(sent.call_count, 2)
        new = next(self.root.rglob("run.summary.json"))
        result = json.loads(new.read_bytes())["results"]
        self.assertEqual((result["calls"], result["unverified_attempted"]), (2, 2))
        self.assertEqual(result["counts"], {"answered": 2})
        self.write(cfg + 'key="third"\n')
        fresh = self.invoke("validate", self.path)
        self.assertEqual(fresh["predictions"][0]["outcome"], "accepted")
        self.assertEqual(fresh["capabilities"]["supported"], 2)
        self.assertFalse(fresh["unconfirmed"])
        self.assertEqual(fresh["capability_groups"]["unsupported"]["model_count"], 0)
        self.assertEqual(fresh["capability_groups"]["answered"]["model_count"], 1)
        text = self.invoke("validate", self.path, machine=False)
        self.assertIn("✓ Answered", text)
        self.assertNotIn("Unsupported", text)
        override = '[providers.openai.model_settings."future-model".rules]\noff="unsupported"\n'
        self.write(cfg + 'key="fourth"\n' + override)
        self.assertEqual(self.invoke("validate", self.path)["unconfirmed"][0]["source_kind"], "study TOML")
        self.write(cfg)
        self.assertEqual(self.invoke("resume", self.path, code=1)["results"]["calls"], 0)
        retry = self.invoke("resume", self.path, "--retry-unsupported", dispatch=lambda req, *_a, **_k: answer(req))
        self.assertEqual(retry["results"]["calls"], 2)
        self.assertEqual(len(ledger.read()), 5)

    def test_dispatch_without_receipt_is_analytics_only(self):
        fixture = DRAFT_STUDY + ROW + '\n[budget]\nprice_catalog="prices.json"\n'
        publish(compile_plan(self.study(fixture)), fake_transport, silent)
        for point in ("after_prepared", "after_dispatch_marker"):
            plan = compile_plan(self.study(DIRECT + f'key="{point}"\n'))
            never = Mock(side_effect=AssertionError)
            with self.assertRaises(Interrupted):
                publish(plan, fake_transport, silent, dispatch=never, fault=interrupt(point))
            self.assertFalse(self.file.exists())
            if point == "after_dispatch_marker":
                resume(self.path, fake_transport, silent, dispatch=never)
                resume(self.path, fake_transport, silent, dispatch=never)
            never.assert_not_called()
        for kind in ("fake", "missing", "unsent"):
            cfg = DIRECT + f'key="{kind}"\n'
            reply = (answer(compile_plan(self.study(cfg)).cells[0].request) | {"transport_mode": "fake"}
                     if kind == "fake" else {"receipt": kind, "transport_mode": "direct"})
            publish(compile_plan(self.study(cfg)), fake_transport, silent, dispatch=Mock(return_value=reply))
        rows = ledger.read_attempts()
        marker, missing, unsent = [r["attempt"] for r in rows]
        self.assertIsNone(marker["latency_seconds"])
        self.assertIsNone(marker["transport_started_at"])
        self.assertEqual(marker["delivery"], "missing")
        self.assertEqual((missing["delivery"], missing["outcome"]), ("missing", "outcome_unknown"))
        self.assertIsNone(missing["settled_usd"])
        self.assertEqual((unsent["delivery"], unsent["exposure"], unsent["settled_usd"]),
                         ("unsent", "uncharged", "0"))
        self.assertEqual(rows[-1]["cost_kind"], "proven_unsent")
        self.assertTrue(all(row["outcome"] is None and row["served_route"] is None for row in rows))
        self.assertEqual(ledger.read(), [])
        self.assertEqual(rebuild(rows), {})
        report = self.invoke("knowledge", "show")
        self.assertEqual(report["observations"], 0)
        counts = report["reliability"]["providers"]["openai"]["outcomes"]
        self.assertEqual((sum(counts.values()), counts["missing"], counts["unsent"]), (3, 2, 1))
        self.assertEqual(self.invoke("knowledge", "export", self.root / "empty.json")["observations"], 0)
        self.assertEqual(ledger.forget("openai", DRAFT_MODEL), 3)
        self.assertEqual(ledger.read_attempts(), [])

    def test_attempt_observation_replays_once(self):
        plan = compile_plan(self.study(DIRECT))
        send = Mock(return_value=answer(plan.cells[0].request))
        with self.assertRaises(Interrupted):
            publish(plan, fake_transport, silent, fault=interrupt("after_receipt"), dispatch=send)
        self.assertFalse(self.file.exists())
        with patch("vectorprobe.execution.attempts.rate_limits.record_route", side_effect=Interrupted), \
                self.assertRaises(Interrupted):
            resume(self.path, fake_transport, silent, dispatch=send)
        original = self.file.read_bytes()
        resume(self.path, fake_transport, silent, dispatch=send)
        self.assertEqual(self.file.read_bytes(), original)
        self.assertEqual(len(ledger.read()), 1)
        row, = ledger.read_attempts()
        self.assertEqual(row["version"], 2)
        self.assertEqual(ledger.append([row]), 0)
        with self.assertRaisesRegex(StudyError, "Conflicting"):
            ledger.append([row | {"observed_at": "2020-01-01T00:00:00Z"}])
        self.assertEqual(self.file.read_bytes(), original)
        send.assert_called_once()

    def publish_retry(self):
        cfg = DIRECT + "reasoning=[false]\n[operations]\nmax_attempts=2\n"
        plan = compile_plan(self.study(cfg))
        rejection = reject({"code": "rate_limit_exceeded"}, status=429)
        rejection["billing_evidence"] = {"kind": "measured_unbilled", "scope": "entire attempt"}
        send = Mock(side_effect=[rejection, answer(plan.cells[0].request)])
        publish(plan, fake_transport, silent, clock=TestClock(), dispatch=send)
        return ledger.read_attempts()

    def test_retry_attempts_keep_their_own_outcome_time_and_identity(self):
        first, second = self.publish_retry()
        before, after = first["attempt"], second["attempt"]
        self.assertEqual((before["ordinal"], after["ordinal"], after["reason"]), (1, 2, "retry"))
        self.assertEqual(before["job_id"], after["job_id"])
        self.assertNotEqual(first["receipt"], second["receipt"])
        self.assertEqual(after["previous_attempt_id"], first["receipt"])
        self.assertEqual((before["outcome"], before["error_class"]), ("received_error", "transient"))
        self.assertEqual((first["outcome"], second["outcome"]), ("received_error", "accepted"))
        self.assertEqual((before["settled_usd"], before["exposure"]), ("0", "uncharged"))
        self.assertEqual((after["outcome"], after["charge_kind"]), ("answered", "calculated"))
        self.assertEqual(after["wait_seconds"], 1.25)
        self.assertLess(before["dispatched_at"], after["dispatched_at"])
        self.assertEqual((after["latency_seconds"], after["pricing_revision"], after["active_revision"]), (0, 1, 1))
        self.assertEqual((after["language"], after["prompt_bytes"], after["system_bytes"]),
                         ("en", len("Where do leaves emerge?"), 0))
        self.assertEqual(before["prompt_digest"], after["prompt_digest"])

    def test_reliability_attempt_denominator_and_outcomes(self):
        self.publish_retry()
        cfg = DIRECT + "reasoning=[false]\n"
        refusal = answer(compile_plan(self.study(cfg)).cells[0].request)
        refusal["raw_response"]["output"] = [dict(type="message", content=[dict(type="refusal", refusal="No")])]
        replies = [reject(), refusal, dict(receipt="missing", transport_mode="direct"), reject({"message": "Refused"})]
        for index, reply in enumerate(replies):
            plan = compile_plan(self.study(cfg + f'key="case{index}"\n'))
            publish(plan, fake_transport, silent, dispatch=Mock(return_value=reply))
        rows = ledger.read_attempts()
        result = summarize(rows[:5])
        expected = dict(count=1, denominator=5, pct=25, dispatch_pct=20, evidence_n=4, availability="partial")
        self.assertEqual(result["rates"], dict.fromkeys(("rejected", "transient", "refused"), expected))
        self.assertEqual(result["outcomes"]["missing"], 1)
        self.assertEqual(summarize(rows)["outcomes"]["terminal_error"], 1)

    def test_latency_and_retry_summaries_ignore_missing_timing(self):
        first, second = self.publish_retry()
        first["attempt"].update(transport_started_at=None, latency_seconds=10)
        second["attempt"]["latency_seconds"] = None
        report = summarize([second, first])
        self.assertEqual(report["latency_seconds"], dict(count=0, missing=2, p50=None, p90=None))
        self.assertEqual(report["rates"]["transient"]["pct"], 50)
        self.assertEqual(report["retries"]["repeat"]["pct"], 100)
        self.assertEqual(report["retries"]["wait_seconds"], dict(count=1, missing=0, p50=1.25, p90=1.25))
        self.assertEqual(summarize([first])["retries"]["censored_chains"], 1)
        self.assertIsNone(summarize([second])["retries"]["repeat"]["pct"])
        second["attempt"]["wait_seconds"] = None
        self.assertIsNone(summarize([first, second])["retries"]["wait_seconds"]["p50"])

    def test_private_measurements_survive_exchange_replay_and_legacy_upgrade(self):
        self.write(DIRECT)
        self.invoke("run", self.path, dispatch=lambda req, *_a, **_k: answer(req))
        row, = ledger.read_attempts()
        path = self.root / "exchange.json"
        self.assertEqual(ledger.export_file(path), 1)
        exchange = json.loads(path.read_bytes())
        legacy, = exchange["observations"]
        self.assertEqual(legacy["version"], 1)
        self.assertNotIn("attempt", legacy)
        self.assertEqual(ledger.import_file(path), 0)
        self.assertEqual(ledger.read_attempts(), [row])
        ledger.forget(None, None)
        self.assertEqual(ledger.import_file(path), 1)
        imported, = ledger.read()
        self.assertTrue(imported["imports"])
        self.assertEqual(ledger.read_attempts(), [])
        self.assertEqual(ledger.append([row]), 1)
        self.assertEqual(ledger.read(), [imported])
        self.assertEqual(ledger.read_attempts(), [row | {"imports": imported["imports"]}])
        other = legacy | {"receipt": "d" * 64, "model": "earlier"}
        self.assertEqual(ledger.append([other]), 1)
        saved = [json.loads(line) for line in self.file.read_bytes().splitlines()]
        self.assertEqual([row["version"] for row in saved if row["kind"] == "api"], [2, 1])
        self.assertEqual(sum(row["kind"] == "exclusion" for row in saved), 1)
        self.assertEqual(self.invoke("knowledge", "show")["observations"], 2)
        self.assertEqual(ledger.forget("openai", "earlier"), 1)
        self.assertEqual(ledger.read_attempts(), [row | {"imports": imported["imports"]}])
        exchange["observations"] = [row]
        path.write_text(json.dumps(exchange), "utf-8")
        with self.assertRaises(StudyError):
            ledger.import_file(path)
        original = self.file.read_bytes()
        for bad in ({"prompt": "private"}, {"latency_seconds": float("inf")}, {"ordinal": True},
                    {"search": row["attempt"]["search"] | {"paths": ["private data"]}},
                    {"tokens": row["attempt"]["tokens"] | {"reasoning": 100}}):
            with self.subTest(bad=bad), self.assertRaises(StudyError):
                ledger.append([row | {"attempt": row["attempt"] | bad}])
        self.assertEqual(self.file.read_bytes(), original)

    def test_policy_errors_and_prompt_echoes_do_not_teach_a_control(self):
        self.write(DIRECT)
        error = dict(type="invalid_request_error", code="content_policy_violation",
                     message="Bad prompt: Where do leaves emerge?")
        self.invoke("run", self.path, dispatch=Mock(return_value=reject(error)), code=1)
        row, = ledger.read()
        self.assertIsNone(row["error"]["message"])
        group, = rebuild([row]).values()
        self.assertIsNone(group["latest"])
        self.assertIsNone(group["tokens"])
        self.assertNotIn("Where do leaves", self.file.read_text("utf-8"))

    def test_incomplete_tail_is_ignored_then_repaired_and_reported_once(self):
        self.write(DIRECT)
        self.invoke("run", self.path, dispatch=lambda req, *_a, **_k: answer(req))
        first, = ledger.read()
        with self.file.open("ab") as stream:
            stream.write(b'{"study_id":"broken \xe2\x80')
        self.assertEqual(ledger.read(), [first])
        self.write(DIRECT + 'key="next"\n')
        self.assertEqual(self.invoke("validate", self.path)["predictions"][0]["source_kind"], "learned")
        self.invoke("run", self.path, dispatch=lambda req, *_a, **_k: answer(req))
        self.assertEqual(len(ledger.read()), 2)
        report = self.invoke("knowledge", "show")
        self.assertEqual(report["observations"], 2)
        self.assertTrue(report["recovered_incomplete_record"])
        self.assertFalse(self.invoke("knowledge", "show")["recovered_incomplete_record"])
        self.assertNotIn(b"broken", self.file.read_bytes())
        with self.file.open("ab") as stream:
            stream.write(b'{"partial":')
        self.assertIn("incomplete final record", self.invoke("knowledge", "show", machine=False))
        self.assertNotIn("Recovery", self.invoke("knowledge", "show", machine=False))
        self.assertEqual(self.invoke("knowledge", "forget", "--all")["removed"], 2)
        self.assert_cleared()

    def test_corrupt_complete_line_stops_recovery_without_altering_the_file(self):
        self.write(DIRECT)
        self.invoke("run", self.path, dispatch=lambda req, *_a, **_k: answer(req))
        row, = ledger.read()
        raw = self.file.read_bytes() + b'bad\n{"partial":'
        self.file.write_bytes(raw)
        for action in (ledger.read, ledger.read_for_display, lambda: ledger.append([row]),
                       lambda: ledger.forget(None, None)):
            with self.assertRaises(StudyError):
                action()
            self.assertEqual(self.file.read_bytes(), raw)

    def test_truncated_prompt_echo_is_absent_from_observations_and_exchange(self):
        prompt = "The experiment tracks the colour of new leaves over a whole growing season in three cities."
        self.write(DIRECT.replace("Where do leaves emerge?", prompt))
        quote = prompt[:60].upper().replace(" ", " \n ")
        error = ERROR | {"message": f'Invalid content "{quote}…"'}
        self.invoke("run", self.path, dispatch=Mock(return_value=reject(error)), code=1)
        row, = ledger.read()
        self.assertEqual(row["error"], dict(code=ERROR["code"], type=ERROR["type"], message=None))
        path = self.root / "knowledge.json"
        self.invoke("knowledge", "export", path)
        self.assertNotIn("EXPERIMENT", path.read_text("utf-8"))

    def test_latest_decisive_evidence_wins_by_time_and_specific_route(self):
        self.write(DIRECT)
        self.invoke("run", self.path, dispatch=lambda req, *_a, **_k: answer(req))
        row, = ledger.read()
        req = compile_plan(self.study(DIRECT)).cells[0].request
        stale = row | dict(outcome="rejected", observed_at="2020-01-01T00:00:00Z",
                          control="temperature", error=dict(code=400, type=None, message="Unsupported temperature."))
        history = rebuild([row, stale])
        facts = lookup(history, req)
        self.assertEqual((facts["count"], facts["accepted"], facts["rejected"]), (2, 1, 1))
        self.assertEqual(facts["latest"]["outcome"], "accepted")
        self.assertEqual(facts["first_seen"], stale["observed_at"])
        self.assertEqual(facts["last_seen"], row["observed_at"])
        self.assertIsNone(lookup(history, req | {"api_version": "other"}))
        self.assertIsNone(lookup(history, req | {"route": "other"}))
        self.assertIsNone(lookup(history, req | {"search_location": {"profile": "other"}}))
        self.assertIsNone(lookup(history, req | {"generation_policy": {"effective": {"temperature": 0.4}}}))
        self.assertEqual(lookup(rebuild([stale]), req)["latest"]["outcome"], "rejected")

    def test_unknown_and_fallback_upstreams_do_not_teach_the_preferred_route(self):
        self.write(DIRECT)
        self.invoke("run", self.path, dispatch=lambda req, *_a, **_k: answer(req))
        row, = ledger.read()
        condition = row["condition"] | dict(allowed_routes=["preferred", "other"], allow_fallbacks=True)
        gateway = row | dict(provider="openrouter", route="preferred", condition=condition)
        for upstream in ("other", None):
            facts, = rebuild([gateway | dict(served_route=upstream)]).values()
            self.assertNotEqual(facts["route"], "preferred")
            self.assertEqual(facts["route"], upstream)

    def test_knowledge_write_failure_never_repeats_or_hides_a_received_answer(self):
        plan = compile_plan(self.study(DIRECT))
        send = Mock(return_value=answer(plan.cells[0].request))
        with patch.object(ledger, "append", side_effect=OSError("private path")), redirect_stderr(StringIO()) as err:
            counts = publish(plan, fake_transport, silent, dispatch=send)
        self.assertEqual(counts, {"answered": 1})
        self.assertIn("receipt saved in campaign", err.getvalue())
        self.assertNotIn("private path", err.getvalue())
        receipt, = records(plan.study.output / plan.run_id, "attempts.jsonl")
        self.assertEqual((receipt["state"], receipt["status"]), ("finished", "answered"))
        self.assertTrue(receipt["raw_response"])
        self.assertEqual(ledger.read_attempts(), [])
        with connect(plan.study.output / plan.run_id, readonly=True) as db:
            campaign = read_campaign(db, plan.run_id)
            record = db.execute("""SELECT a.*, e.accounting, e.cost_usd, e.state AS exposure, e.pricing_revision
                                   FROM attempts a JOIN exposures e USING(attempt_id)""").fetchone()
            row = attempt_observation(
                campaign.manifest["study_id"], campaign.jobs[record["job_id"]], record,
                json.loads(record["observation"]), json.loads(record["outcome"]),
                json.loads(record["accounting"]), record["cost_usd"], mode=campaign.manifest["transport_mode"],
                exposure=record["exposure"], pricing_revision=record["pricing_revision"],
            )
        self.assertEqual(ledger.append([row]), 1)
        self.assertEqual(ledger.read_attempts()[0]["receipt"], receipt["attempt_id"])
        resume(self.path, fake_transport, silent, dispatch=send)
        send.assert_called_once()

    def test_share_round_trip_validates_schema_and_merges_provenance(self):
        self.write(DIRECT)
        self.invoke("run", self.path, dispatch=lambda req, *_a, **_k: answer(req))
        path = self.root / "exchange.json"
        def command(*args, **kwargs):
            return self.invoke("knowledge", *args, **kwargs)
        self.assertEqual(command("export", path)["observations"], 1)
        protection.check_private(path)
        self.assertEqual(command("import", path)["observations"], 0)
        self.assertEqual(command("show", "--provider", "openai", "--model", DRAFT_MODEL)["observations"], 1)
        self.assertEqual(command("show", "--provider", "anthropic")["observations"], 0)
        self.assertIn("✓ 1", command("show", machine=False))
        self.assertIn("--all", command("forget", code=2))
        self.assertEqual(command("forget", "--provider", "openai", "--model", DRAFT_MODEL)["removed"], 1)
        self.assertEqual(command("import", path)["observations"], 1)
        self.assertEqual(command("import", path)["observations"], 0)
        row, = ledger.read()
        self.assertEqual(len(row["imports"]), 1)
        self.assertIn("imported_at", row["imports"][0])
        contents = json.loads(path.read_bytes())
        contents["observations"].append(row | {"receipt": "bad", "prompt": "private"})
        bad = self.root / "bad.json"
        bad.write_text(json.dumps(contents), encoding="utf-8")
        with self.assertRaises(StudyError):
            ledger.import_file(bad)
        self.assertEqual(ledger.read(), [row])
        self.assertEqual(command("forget", "--all")["removed"], 1)
        self.assertTrue(next(self.root.rglob("journal.sqlite")).is_file())

    def test_mixed_legacy_store_skips_surface_facts_until_forget_all(self):
        self.write(DIRECT)
        self.invoke("run", self.path, dispatch=lambda req, *_a, **_k: answer(req))
        api, = ledger.read()
        legacy = dict(version=1, kind="surface", provider=None, surface="example-web", model=DRAFT_MODEL,
                      campaign="a" * 64, receipt="b" * 64, study_id="example", observed_at=api["observed_at"],
                      outcome="answer", supersedes=None, imports=[],
                      condition=dict(ui_search_shown="on", ui_reasoning_shown="unknown"))
        with self.file.open("ab") as target:
            target.write(ledger._encode([legacy]))
        original = self.file.read_bytes()
        self.assertEqual(ledger.read(), [api])
        report = self.invoke("knowledge", "show")
        self.assertEqual(report["observations"], 1)
        self.assertNotIn("surfaces", report)
        self.assertNotIn("Surface", self.invoke("knowledge", "show", machine=False))
        self.assertEqual(self.file.read_bytes(), original)
        for verb in ("forget", "show"):
            with redirect_stderr(StringIO()) as err, self.assertRaises(SystemExit) as stop:
                main(["knowledge", verb, "--provider", "surface"])
            self.assertEqual(stop.exception.code, 2)
            self.assertIn("invalid choice", err.getvalue())
        path = self.root / "records.json"
        self.invoke("knowledge", "export", path)
        exchange = json.loads(path.read_bytes())
        self.assertEqual(exchange["observations"], [api])
        exchange["observations"].append(legacy)
        path.write_text(json.dumps(exchange), encoding="utf-8")
        self.assertEqual(ledger.import_file(path), 0)
        self.assertEqual(ledger.forget(None, DRAFT_MODEL), 1)
        self.assertEqual(ledger.read(), [])
        self.assertEqual(self.invoke("knowledge", "forget", "--all")["removed"], 1)
        self.assert_cleared()
