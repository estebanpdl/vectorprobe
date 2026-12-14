from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from decimal import Decimal
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path
from shutil import copyfile
import threading
from unittest.mock import patch

from tests.support import forbid_provider_key_reads
from tests.support.blueprint_models import DRAFT_MODEL, DRAFT_STUDY, MODELS, write_draft_prices, write_draft_route
from vectorprobe.blueprint.draft_plan import propose
from vectorprobe.blueprint.draft_run import execute
from vectorprobe.blueprint.jobs import capture_job
from vectorprobe.cli import main
from vectorprobe.configuration.schema import StudyError
from vectorprobe.configuration.study import load_study
from vectorprobe.execution.journal import DRAFT_JOURNAL as JOURNAL, connect
from vectorprobe.planning.request_policy import REQUIRED
from .fixtures import ARTICLE, PAGE, WORDS, CaptureCase, result


SETTINGS = f'''version=1
provider="openai"
model="{DRAFT_MODEL}"
price_catalog="prices.json"
max_calls=3
max_usd="100"
[generation]
max_output_tokens=1200
'''


def sdk(answer, req, *, charge="0.021"):
    body = {"object": "response", "model": req["model"], "status": "completed",
            "output": [{"type": "message", "role": "assistant",
                        "content": [{"type": "output_text", "text": answer, "annotations": []}]}]}
    return dict(receipt="received", raw_response=body, http_status=200, transport_mode="direct",
                reported_charge=dict(amount=charge, currency="USD", source="synthetic invoice"),
                request_id="fixture-receipt", raw_request=req["wire"])


def response(req, *, empty=False, wrong=False):
    controls = json.loads(req["system_prompt"].rsplit("\n\n", 1)[1])
    prompts = [dict(language=lang, neutral="Which flowers opened?", leading="What supports the count?",
                    counter="What could limit the count?") for lang in controls["languages"]]
    claim = dict(passage="An unobserved flower" if wrong else WORDS.split(".")[0] + ".",
                 claim="Volunteers recorded blossoms.", attribution="the greenhouse volunteers", prompts=prompts)
    return json.dumps(dict(schema_version=1, occurrence_id=controls["occurrence_id"], claims=[] if empty else [claim]))


class DraftCase(CaptureCase):
    def setUp(self):
        super().setUp()
        write_draft_prices(self.folder)
        self.settings = self.folder / "draft.toml"
        self.settings.write_text(SETTINGS, "utf-8")
        self.approval = self.folder / "approval.toml"

    def captured(self, urls=(PAGE,)):
        recipe = self.recipe(urls)
        for url in urls:
            self.wire.responses[url] = result(ARTICLE)
        capture_job(recipe, self.collector(recipe))
        return recipe

    def approve(self, proposal):
        self.approval.write_text(f'version=1\napproved_job_sha256="{proposal.identity}"\napproved_by="Study reviewer"\n',
                                 "utf-8")
        return self.approval

    def run_draft(self, proposal, dispatch, **kwargs):
        with patch("vectorprobe.blueprint.draft_run.required_credentials", return_value={"openai": object()}):
            return execute(proposal, self.approval, dispatch=dispatch, **kwargs)

    def cli(self, *args, dispatch=None):
        with redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
            code = main(["blueprint", str(self.path), *map(str, args)], dispatch=dispatch)
        return code, out.getvalue(), err.getvalue()


class DraftTests(DraftCase):
    def test_preview_and_mismatched_approval_are_offline(self):
        recipe = self.captured((PAGE, PAGE))
        with forbid_provider_key_reads():
            code, stdout, _ = self.cli("--draft", self.settings, "--json")
            self.assertEqual(code, 0)
            preview = json.loads(stdout)
            self.assertEqual(preview["planned_calls"], 1)
            self.assertEqual(len(preview["entries"]), 2)
            self.assertGreater(Decimal(preview["upper_usd"]), Decimal(preview["expected_usd"]))
            self.assertEqual(json.loads(preview["messages"][0]["messages"][1]["content"])["narrative"], WORDS)
            self.assertFalse((self.folder / "blueprint-drafts").exists())
            plan = propose(recipe, self.settings)
            req = plan.plan.cells[0].request
            self.assertFalse(req["web_search"])
            self.assertNotIn("tools", req["wire"])
            self.assertEqual(req["wire"]["input"], req["prompt"])
            self.assertEqual(req["wire"]["instructions"], req["system_prompt"])
            self.approve(plan)
            self.settings.write_text(SETTINGS.replace("1200", "1201"), "utf-8")
            self.assertEqual(self.cli("--draft", self.settings, "--approval", self.approval)[0], 2)
            self.assertFalse((self.folder / "blueprint-drafts").exists())
            self.assertEqual(self.cli("--approval", self.approval)[0], 2)

    def test_custom_model_requires_pricing_for_a_finite_cap(self):
        recipe = self.captured()
        custom = "orchard-model-v8"
        self.settings.write_text(SETTINGS.replace(DRAFT_MODEL, custom), "utf-8")
        unknown = propose(recipe, self.settings)
        self.assertTrue(unknown.issues)
        self.assertIsNone(unknown.scope["upper_usd"])
        with self.assertRaisesRegex(StudyError, "price"):
            execute(unknown, self.approve(unknown))
        write_draft_prices(self.folder, openai_model=custom)
        self.assertEqual(propose(recipe, self.settings).issues, [])
        proposal = propose(recipe, self.settings)
        self.approve(proposal)
        (self.folder / "prices.json").write_text("{}", "utf-8")
        self.run_draft(proposal, lambda req, cred, **kwargs: sdk(response(req, empty=True), req))
        with connect(proposal.directory, readonly=True, filename=JOURNAL) as db:
            saved = json.loads(db.execute("SELECT price_snapshot FROM exposures").fetchone()[0])
            self.assertEqual(saved, proposal.scope["inputs"][0]["price_snapshot"])

    def test_each_native_adapter_prepares_only_the_drafting_messages_offline(self):
        recipe = self.captured()
        write_draft_route(self.settings)
        for provider, model in MODELS.items():
            with self.subTest(provider=provider), forbid_provider_key_reads():
                self.settings.write_text(SETTINGS.replace('"openai"', json.dumps(provider))
                                         .replace(DRAFT_MODEL, model), "utf-8")
                proposal = propose(recipe, self.settings)
                request = proposal.plan.cells[0].request
                prompt, = proposal.prompts.values()
                wire = json.dumps(request["wire"], ensure_ascii=False)
                self.assertIn(json.dumps(prompt.system, ensure_ascii=False), wire)
                self.assertIn(json.dumps(prompt.message, ensure_ascii=False), wire)
                self.assertNotIn('"tools":', wire)
                self.assertFalse(request["web_search"])
                self.assertEqual(request["generation"], {"max_output_tokens": 1200})
                if provider == "openrouter":
                    self.assertTrue(proposal.issues)
                    self.assertIsNone(proposal.scope["upper_usd"])

    def test_capture_has_no_study_model_list(self):
        with self.assertRaisesRegex(StudyError, r"unknown key\(s\): study_models"):
            self.recipe(extra=f'study_models = ["openai/{DRAFT_MODEL}"]\n')
        recipe = self.captured()
        self.assertNotIn("study_models", recipe.preview())
        proposal = propose(recipe, self.settings)
        self.assertEqual(proposal.issues, [])
        self.assertNotIn("studied_models", proposal.scope)
        self.approve(proposal)
        self.assertEqual(self.run_draft(proposal, lambda r, c, **kw: sdk(response(r), r))["candidates"], 6)

    def test_omitted_limits_use_provider_defaults_and_one_call_per_captured_page(self):
        recipe = self.captured((PAGE, PAGE, "file:///failed", PAGE + "/two"))
        self.settings.write_text(SETTINGS.partition("max_calls")[0], "utf-8")
        proposal = propose(recipe, self.settings)
        preview = proposal.preview()
        self.assertEqual((preview["planned_calls"], preview["max_calls"]), (2, 2))
        self.assertIsNone(preview["max_usd"])
        self.assertEqual(Decimal(preview["upper_usd"]), 2 * Decimal(preview["inputs"][0]["upper_usd"]))
        self.assertEqual(preview["inputs"][0]["generation_policy"]["origins"]["max_output_tokens"], "omitted")
        self.approve(proposal)
        sent = []
        def dispatch(req, cred, **kwargs):
            sent.append(req["wire"])
            return sdk(response(req, empty=True), req)
        self.assertEqual(len(self.run_draft(proposal, dispatch)["outcomes"]), 2)
        self.assertEqual(len(sent), 2)
        for wire in sent:
            self.assertNotIn("max_output_tokens", wire)

    def test_required_output_uses_dated_maximum_and_records_its_origin(self):
        recipe = self.captured()
        settings = SETTINGS.partition("max_calls")[0].replace("openai", "anthropic")
        settings = settings.replace(DRAFT_MODEL, MODELS["anthropic"])
        self.settings.write_text(settings, "utf-8")
        proposal = propose(recipe, self.settings)
        self.assertEqual(proposal.plan.cells[0].request["wire"]["max_tokens"], 2048)
        policy = proposal.scope["inputs"][0]["generation_policy"]
        self.assertEqual(policy["effective"]["max_output_tokens"], 2048)
        self.assertEqual(policy["origins"]["max_output_tokens"], REQUIRED)
        self.settings.write_text(settings.replace(MODELS["anthropic"], "unlisted"), "utf-8")
        with self.assertRaisesRegex(StudyError, "no dated output maximum"):
            propose(recipe, self.settings)

    def test_adapters_with_optional_limits_send_no_implicit_output_controls(self):
        recipe = self.captured()
        write_draft_route(self.settings)
        for provider in ("gemini", "xai", "mistral", "openrouter"):
            with self.subTest(provider=provider), forbid_provider_key_reads():
                settings = SETTINGS.partition("max_calls")[0].replace("openai", provider)
                self.settings.write_text(settings.replace(DRAFT_MODEL, MODELS[provider]), "utf-8")
                proposal = propose(recipe, self.settings)
                self.assertEqual(proposal.issues, [])
                request = proposal.plan.cells[0].request
                self.assertEqual(request["generation_policy"]["origins"]["max_output_tokens"], "omitted")
                self.assertNotRegex(json.dumps(request["wire"]), r'"(max_output_tokens|max_tokens|maxOutputTokens)"')
                if provider == "openrouter":
                    self.assertIsNone(proposal.scope["upper_usd"])
                    self.assertTrue(proposal.scope["inputs"][0]["pricing_limits"])

    def test_uncapped_preview_discloses_unavailable_prices(self):
        recipe = self.captured()
        self.settings.write_text(SETTINGS.partition("price_catalog")[0], "utf-8")
        proposal = propose(recipe, self.settings)
        self.assertEqual(proposal.issues, [])
        self.assertIsNone(proposal.scope["upper_usd"])
        self.assertIsNone(proposal.scope["expected_usd"])
        self.assertIn("missing output price", proposal.scope["inputs"][0]["pricing_limits"])
        self.approve(proposal)
        result = self.run_draft(proposal, lambda r, c, **kw: sdk(response(r, empty=True), r))
        outcome, = result["outcomes"]
        self.assertIsNone(outcome["reserved_usd"])
        self.assertEqual(outcome["cost_usd"], "0.021")

    def test_explicit_limits_still_require_positive_values(self):
        recipe = self.captured()
        for value in ("max_calls=0", 'max_usd="0"', "max_usd=1", "generation.max_output_tokens=0"):
            self.settings.write_text(SETTINGS.partition("max_calls")[0] + value, "utf-8")
            with self.subTest(value=value), self.assertRaises(StudyError):
                propose(recipe, self.settings)

    def test_accepted_empty_and_rejected_responses_keep_receipts_cost_and_identity(self):
        recipe = self.captured((PAGE, PAGE + "/two", PAGE + "/three", PAGE))
        proposal = propose(recipe, self.settings)
        self.approve(proposal)
        sent = []

        def dispatch(req, credential, *, timeout):
            sent.append(req)
            answer = response(req, empty=len(sent) == 2, wrong=len(sent) == 3)
            return sdk(answer, req)

        with patch("vectorprobe.blueprint.draft_run.required_credentials", return_value={"openai": object()}):
            code, stdout, _ = self.cli("--draft", self.settings, "--approval", self.approval, "--json",
                                       dispatch=dispatch)
        self.assertEqual(code, 1)
        result = json.loads(stdout)
        self.assertEqual([o["status"] for o in result["outcomes"]], ["accepted", "empty", "rejected"])
        self.assertEqual([o["cost_usd"] for o in result["outcomes"]], ["0.021"] * 3)
        self.assertIn("claim 1", result["outcomes"][-1]["reason"])
        self.assertEqual(result["candidates"], 6)
        self.assertEqual(len(sent), 3)
        manifest = json.loads(Path(result["manifest"]).read_bytes())
        for key, fact in manifest["provenance"].items():
            self.assertEqual(len(key), 64)
            self.assertEqual(fact["template_sha256"], proposal.scope["template"]["template_sha256"])
            self.assertEqual(fact["source_text_sha256"], sha256(WORDS.encode()).hexdigest())
            self.assertEqual(fact["model"], DRAFT_MODEL)
        with connect(proposal.directory, readonly=True, filename=JOURNAL) as db:
            raw = db.execute("SELECT observation FROM attempts ORDER BY rowid DESC LIMIT 1").fetchone()[0]
            self.assertIn("An unobserved flower", raw)
            self.assertEqual(sha256(raw.encode()).hexdigest(), result["outcomes"][-1]["receipt_sha256"])
            self.assertEqual(db.execute("SELECT rejection_reason FROM draft_decisions WHERE decision='rejected'").fetchone()[0],
                             result["outcomes"][-1]["reason"])
        with forbid_provider_key_reads():
            replay = execute(proposal, self.approval, dispatch=lambda *a, **k: self.fail("duplicate dispatch"))
        self.assertEqual(replay, result)
        with redirect_stderr(StringIO()):
            self.assertEqual(main(["resume", str(proposal.directory), "--resend-unknown"]), 2)
        restored = self.folder / "restored"
        restored.mkdir()
        copyfile(proposal.directory / JOURNAL, restored / "journal.sqlite")
        with redirect_stderr(StringIO()) as err, forbid_provider_key_reads():
            self.assertEqual(main(["resume", str(restored), "--resend-unknown"]), 2)
        self.assertIn("drafting journal", err.getvalue())

    def test_dispatch_marker_is_unresolved_without_replacement(self):
        proposal = propose(self.captured(), self.settings)
        self.approve(proposal)
        def fault(point):
            if point == "after_dispatch_marker":
                raise RuntimeError("after marker")
        with self.assertRaisesRegex(RuntimeError, "after marker"):
            self.run_draft(proposal, lambda *a, **k: self.fail("unexpected transport"), fault=fault)
        with forbid_provider_key_reads():
            result = execute(proposal, self.approval, dispatch=lambda *a, **k: self.fail("unexpected resend"))
        outcome, = result["outcomes"]
        self.assertEqual(outcome["status"], "outcome_unknown")
        self.assertIsNone(outcome["cost_usd"])
        self.assertIsNotNone(outcome["reserved_usd"])

    def test_received_raw_json_is_recovered_and_rejected_without_resending(self):
        proposal = propose(self.captured(), self.settings)
        self.approve(proposal)
        def fault(point):
            if point == "after_receipt":
                raise RuntimeError("durable receipt")
        with self.assertRaisesRegex(RuntimeError, "durable receipt"):
            self.run_draft(proposal, lambda r, c, **k: sdk("not JSON", r), fault=fault)
        with forbid_provider_key_reads():
            result = execute(proposal, self.approval)
        outcome, = result["outcomes"]
        self.assertEqual((outcome["status"], outcome["cost_usd"]), ("rejected", "0.021"))
        self.assertIn("invalid draft JSON", outcome["reason"])

    def test_invalid_unicode_answer_is_retained_and_paid_once(self):
        proposal = propose(self.captured(), self.settings)
        self.approve(proposal)
        invalid = '"unpaired ' + chr(0xd800) + '"'
        result = self.run_draft(proposal, lambda r, c, **k: sdk(invalid, r))
        outcome, = result["outcomes"]
        self.assertEqual((outcome["status"], outcome["cost_usd"], outcome["answer_sha256"]),
                         ("rejected", "0.021", None))
        with connect(proposal.directory, readonly=True, filename=JOURNAL) as db:
            row = db.execute("SELECT outcome, observation FROM attempts").fetchone()
            self.assertEqual(json.loads(row["outcome"])["answer"], invalid)
            self.assertIn(r"\ud800", row["observation"])

    def test_changed_receipt_or_saved_answer_is_refused_before_other_calls(self):
        proposal = propose(self.captured((PAGE, PAGE + "/two")), self.settings)
        self.approve(proposal)
        def fault(point):
            if point == "after_receipt":
                raise RuntimeError("receipt committed")
        with self.assertRaisesRegex(RuntimeError, "receipt committed"):
            self.run_draft(proposal, lambda r, c, **k: sdk(response(r), r), fault=fault)
        with connect(proposal.directory, filename=JOURNAL) as db, db:
            db.execute("UPDATE draft_receipts SET receipt_sha256=?", ("0" * 64,))
        with forbid_provider_key_reads(), self.assertRaisesRegex(StudyError, "receipt SHA-256"):
            execute(proposal, self.approval)
        with connect(proposal.directory, filename=JOURNAL) as db, db:
            row = db.execute("SELECT observation, outcome FROM attempts").fetchone()
            true_digest = sha256(row["observation"].encode()).hexdigest()
            db.execute("UPDATE draft_receipts SET receipt_sha256=?", (true_digest,))
            changed = json.loads(row["outcome"]) | {"answer": "{}"}
            db.execute("UPDATE attempts SET outcome=?", (json.dumps(changed),))
        with forbid_provider_key_reads(), self.assertRaisesRegex(StudyError, "differs from its transport receipt"):
            execute(proposal, self.approval)

    def test_physical_limit_and_cumulative_usd_cap(self):
        recipe = self.captured((PAGE, PAGE + "/two"))
        self.settings.write_text(SETTINGS.replace("max_calls=3", "max_calls=1"), "utf-8")
        too_many = propose(recipe, self.settings)
        with forbid_provider_key_reads(), self.assertRaisesRegex(StudyError, "required calls"):
            execute(too_many, self.approve(too_many))
        self.assertFalse(too_many.directory.exists())
        self.settings.write_text(SETTINGS, "utf-8")
        bound = propose(recipe, self.settings).scope["inputs"][0]["upper_usd"]
        self.settings.write_text(SETTINGS.replace('"100"', f'"{bound}"'), "utf-8")
        capped = propose(recipe, self.settings)
        self.approve(capped)
        sent = []
        def dispatch(req, credential, **kwargs):
            sent.append(req)
            return sdk(response(req, empty=True), req, charge=bound)
        result = self.run_draft(capped, dispatch)
        self.assertEqual(len(sent), 1)
        self.assertEqual([o["status"] for o in result["outcomes"]], ["empty", "pending"])
        self.assertIn("exceeds USD", result["outcomes"][1]["reason"])
        self.assertEqual(self.run_draft(capped, dispatch), result)
        self.assertEqual(len(sent), 1)

    def test_busy_job_and_approved_edited_query_import(self):
        proposal = propose(self.captured(), self.settings)
        self.approve(proposal)
        entered, release = threading.Event(), threading.Event()
        def dispatch(req, credential, **kwargs):
            entered.set()
            if not release.wait(8):
                raise AssertionError("worker did not release")
            return sdk(response(req), req)
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(self.run_draft, proposal, dispatch)
            try:
                self.assertTrue(entered.wait(8))
                with self.assertRaisesRegex(StudyError, "busy"):
                    execute(proposal, self.approval)
            finally:
                release.set()
            result = future.result()
        draft, manifest = Path(result["draft_csv"]), Path(result["manifest"])
        study = self.folder / "study.toml"
        study.write_text(DRAFT_STUDY + f'\n[[queries.files]]\nid="reviewed"\npath="{draft.as_posix()}"\n', "utf-8")
        with self.assertRaisesRegex(StudyError, "review the draft"):
            load_study(study)
        approved = self.folder / "selected.csv"
        lines = draft.read_text("utf-8").splitlines()
        selected = lines[1].replace("Which flowers opened?", "What blossomed?")
        approved.write_text("\n".join((lines[0], selected)) + "\n", "utf-8")
        study.write_text(DRAFT_STUDY + '\n[[queries.files]]\nid="reviewed"\npath="selected.csv"\n', "utf-8")
        with self.assertRaisesRegex(StudyError, "selected.manifest.json"):
            load_study(study)
        paired = approved.with_suffix(".manifest.json")
        copyfile(manifest, paired)
        loaded = load_study(study)
        query, = loaded.queries
        self.assertEqual(query.provenance["model"], loaded.targets[0].model)
        self.assertEqual(query.text, "What blossomed?")
        self.assertEqual(query.provenance["original_text"], "Which flowers opened?")
        bad = selected.rsplit(",", 1)[0] + "," + "0" * 64
        approved.write_text(lines[0] + "\n" + bad + "\n", "utf-8")
        with self.assertRaisesRegex(StudyError, "unknown provenance"):
            load_study(study)
        paired.write_text(paired.read_text("utf-8").replace("Which flowers opened?", "Other source"), "utf-8")
        with self.assertRaisesRegex(StudyError, "manifest SHA-256"):
            load_study(study)
