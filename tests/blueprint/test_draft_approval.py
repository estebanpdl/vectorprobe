import json
import subprocess
import sys
import tomllib
from unittest.mock import patch

from tests.support import forbid_provider_key_reads
from tests.support.blueprint_models import DRAFT_MODEL
from vectorprobe.auth import protection
from vectorprobe.blueprint.draft_plan import propose
from vectorprobe.execution.journal import DRAFT_JOURNAL, connect
from .fixtures import PAGE, WORDS
from .test_draft import DraftCase, SETTINGS, response, sdk


class ApprovalTests(DraftCase):
    def setUp(self):
        super().setUp()
        self.recipe_data = self.captured()
        self.options = ("--draft", self.settings, "--approve")

    def test_piped_yes_and_devnull_cannot_approve(self):
        command = [sys.executable, "-m", "vectorprobe", "blueprint", str(self.path), *map(str, self.options)]
        for options in (dict(input="yes\n"), dict(stdin=subprocess.DEVNULL)):
            with self.subTest(options=options):
                result = subprocess.run(command, cwd=self.folder, encoding="utf-8", capture_output=True,
                                        timeout=30, **options)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("interactive terminal", result.stderr)
                self.assertIn("--approval FILE", result.stderr)
                self.assertNotIn("Type yes", result.stdout)
        self.assertFalse((self.folder / "blueprint-drafts").exists())

    def test_decline_eof_and_blocked_preflight_do_not_approve_or_send(self):
        with (patch("vectorprobe.blueprint.approval.is_terminal", return_value=True),
              patch("getpass.getuser", return_value="Reviewer"), forbid_provider_key_reads()):
            for answer in ("no", "y", "YES", "", EOFError()):
                with self.subTest(answer=answer), patch("builtins.input", side_effect=[answer]):
                    code, stdout, error = self.cli(*self.options)
                    self.assertEqual(code, 2)
                    self.assertIn("cancelled", error)
                    self.assertIn("USD 100", stdout)
            self.settings.write_text(SETTINGS.replace('"100"', '"0.000001"'), "utf-8")
            with patch("builtins.input", side_effect=AssertionError):
                code, _, error = self.cli(*self.options)
                self.assertEqual(code, 2)
                self.assertIn("exceeds the USD cap", error)
        self.assertFalse((self.folder / "blueprint-drafts").exists())

    def test_approved_by_and_approve_require_the_interactive_draft_mode(self):
        with forbid_provider_key_reads(), patch("builtins.input", side_effect=AssertionError):
            self.assertEqual(self.cli("--approve")[0], 2)
            self.assertEqual(self.cli("--approved-by", "Reviewer")[0], 2)
            self.assertEqual(self.cli("--draft", self.settings, "--approved-by", "Reviewer")[0], 2)
            with self.assertRaises(SystemExit) as stopped:
                self.cli(*self.options, "--approval", self.approval)
            self.assertEqual(stopped.exception.code, 2)
        self.assertFalse((self.folder / "blueprint-drafts").exists())

    def test_confirmation_previews_exact_job_and_saves_approval_before_dispatch(self):
        self.settings.write_text(SETTINGS.partition("max_calls")[0], "utf-8")
        proposal = propose(self.recipe_data, self.settings)
        path = proposal.directory / "approval.toml"
        signer = 'Reviewer "A" \\ Лето 🌿'
        sent = []

        def confirm(prompt):
            self.assertIn("Type yes", prompt)
            self.assertFalse(path.exists())
            printed = sys.stdout.getvalue()
            folder = self.folder / "blueprint-previews" / proposal.identity[:16]
            for name in ("preview.txt", "preview.summary.json"):
                protection.check_private(folder / name)
                self.assertIn(str(folder / name), printed)
            preview = json.loads((folder / "preview.summary.json").read_text("utf-8"))
            self.assertEqual(preview, proposal.preview())
            messages = (folder / "preview.txt").read_text("utf-8")
            self.assertIn(proposal.identity, messages)
            for message in preview["messages"][0]["messages"]:
                self.assertIn(message["content"], messages)
            self.assertNotIn(WORDS, printed)
            self.assertNotIn(proposal.identity, printed)
            for item in (PAGE, DRAFT_MODEL, "uncapped", proposal.identity[:16], str(len(WORDS)) + " characters",
                         "USD " + preview["upper_usd"], "USD " + preview["expected_usd"]):
                self.assertIn(item, printed)
            return "yes"

        def dispatch(req, credential, **kwargs):
            sent.append(req)
            protection.check_private(path)
            self.assertEqual(tomllib.loads(path.read_text("utf-8")),
                             dict(version=1, approved_job_sha256=proposal.identity, approved_by=signer))
            return sdk(response(req), req)

        with (patch("vectorprobe.blueprint.approval.is_terminal", return_value=True),
              patch("getpass.getuser", side_effect=AssertionError),
              patch("builtins.input", side_effect=confirm),
              patch("vectorprobe.blueprint.draft_run.required_credentials", return_value={"openai": object()})):
            code, stdout, error = self.cli(*self.options, "--approved-by", signer, dispatch=dispatch)
        self.assertEqual(code, 0, error)
        self.assertIn(str(path), stdout)
        self.assertEqual(len(sent), 1)
        with connect(proposal.directory, readonly=True, filename=DRAFT_JOURNAL) as db:
            scope, approval = db.execute("SELECT scope, approval FROM draft_approval").fetchone()
        self.assertEqual(json.loads(scope), proposal.scope)
        self.assertEqual(json.loads(approval), dict(approved_job_sha256=proposal.identity, approved_by=signer))
        with forbid_provider_key_reads(), patch("builtins.input", side_effect=AssertionError):
            code, stdout, error = self.cli("--draft", self.settings, "--approval", path, "--json")
            self.assertEqual(code, 0, error)
            self.assertEqual(json.loads(stdout)["candidates"], 6)
            self.settings.write_text(SETTINGS, "utf-8")
            code, _, error = self.cli("--draft", self.settings, "--approval", path)
            self.assertEqual(code, 2)
            self.assertIn("differs from the exact drafting proposal", error)

    def test_os_user_and_existing_approval_are_preserved_on_recovery(self):
        proposal = propose(self.recipe_data, self.settings)
        path = proposal.directory / "approval.toml"
        with (patch("vectorprobe.blueprint.approval.is_terminal", return_value=True),
              patch("builtins.input", return_value="yes"), patch("getpass.getuser", return_value="Local reviewer")):
            with patch("vectorprobe.blueprint.draft_run.required_credentials", return_value={"openai": object()}):
                code, _, error = self.cli(*self.options, dispatch=lambda r, c, **kw: sdk(response(r, empty=True), r))
                self.assertEqual(code, 0, error)
            saved = path.read_bytes()
            self.assertEqual(tomllib.loads(saved.decode())["approved_by"], "Local reviewer")
            with forbid_provider_key_reads():
                self.assertEqual(self.cli(*self.options)[0], 0)
                self.assertEqual(self.cli(*self.options, "--approved-by", "Second reviewer")[0], 2)
            self.assertEqual(path.read_bytes(), saved)
