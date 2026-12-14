"""Golden terminal output and exact JSON for each blueprint operation."""

from hashlib import sha256
import json
import sys
from unittest.mock import patch
import warnings

from urllib3.exceptions import DependencyWarning

from tests.support import forbid_provider_key_reads
from tests.support.blueprint_models import DRAFT_MODEL, MODELS, write_draft_route
from vectorprobe.auth import protection
from vectorprobe.blueprint.draft_plan import propose
from vectorprobe.blueprint.draft_run import execute
from vectorprobe.blueprint.jobs import draft_inputs, replay_job
from vectorprobe.blueprint.prompt_template import load_template
from vectorprobe.cli_output import one_line
from .fixtures import ARTICLE, PAGE, WORDS, fixture_extractor, result
from .test_draft import DraftCase, SETTINGS, response, sdk


URLS = (PAGE, "file:///unavailable", PAGE)


def as_json(payload):
    return json.dumps(payload, ensure_ascii=False, indent=2) + "\n"


class BlueprintOutputTests(DraftCase):
    def setUp(self):
        super().setUp()
        self.previews = self.folder / "blueprint-previews"
        self.template = self.folder / "trial.toml"
        self.template.write_text('version="trial"\nschema_version=1\nsystem="Draft in español."\n'
                                 'message="$narrative"\n', "utf-8")

    def check_detail(self, payload, filename):
        encoded = as_json(payload).encode("utf-8")
        path = self.previews / sha256(encoded).hexdigest()[:16] / filename
        protection.check_private(path)
        self.assertEqual(path.read_bytes(), encoded)
        return path

    def test_recipe_and_edited_template(self):
        recipe = self.recipe(URLS)
        for options, path in (((), None), (("--template", self.template), self.template)):
            with self.subTest(path=path), forbid_provider_key_reads():
                template = load_template(path)
                payload = dict(**recipe.preview(), draft_template=dict(
                    **template.identity(), system=template.system, message=template.message))
                self.assertEqual(self.cli(*options, "--json"), (0, as_json(payload), ""))
                code, text, err = self.cli(*options)
                details = self.check_detail(payload, "recipe.summary.json")
                self.assertEqual((code, err), (0, ""))
                self.assertEqual(text, f"""Blueprint preview | spring

  Pages      2 distinct, 3 entries
  Languages  en, es
  Template   {template.version}

  Next       Check the URLs and scope before using --capture-only.

  Details    {details}
""")
        self.assertFalse(recipe.directory.exists())

    def test_capture_and_replay_count_each_distinct_page_once(self):
        recipe = self.recipe(URLS)
        self.wire.responses[PAGE] = result(ARTICLE)
        with (patch("vectorprobe.blueprint.jobs.Client", return_value=self.client(recipe)),
              patch("vectorprobe.blueprint.jobs.Extractor", return_value=fixture_extractor())):
            code, text, err = self.cli("--capture-only")
        self.assertEqual(code, 1)
        self.assertEqual(err, f"""  Page 1/2  captured      {PAGE}
  Page 2/2  invalid URL   file:///unavailable

""")
        expected = f"""Blueprint capture | spring

  Pages     2 total, 1 captured, 1 failed

  Failed    file:///unavailable - invalid URL
  Next      Check the receipts. Use a new job name to retry capture.

  Job       {recipe.directory / "job.json"}
  Receipts  {recipe.directory / "receipts"}
"""
        self.assertEqual(text, expected)
        replay = expected.replace("Blueprint capture", "Blueprint replay")
        self.assertEqual(self.cli("--saved-snapshots"), (1, replay, ""))
        payload = dict(job=recipe.job, directory=str(recipe.directory), entries=replay_job(recipe)["entries"])
        self.assertEqual(self.cli("--saved-snapshots", "--json"), (1, as_json(payload), ""))
        self.assertFalse(self.previews.exists())

    def test_capture_json_retains_each_original_entry_without_progress(self):
        recipe = self.recipe(URLS)
        self.wire.responses[PAGE] = result(ARTICLE)
        with (patch("vectorprobe.blueprint.jobs.Client", return_value=self.client(recipe)),
              patch("vectorprobe.blueprint.jobs.Extractor", return_value=fixture_extractor())):
            captured = self.cli("--capture-only", "--json")
        # Capture emits construction order. Replay reads the sorted, sealed job.
        keys = ("entry", "named_url", "receipt", "receipt_sha256", "outcome", "snapshot_id", "languages", "narrative")
        entries = [{key: entry[key] for key in keys} for entry in replay_job(recipe)["entries"]]
        payload = dict(job=recipe.job, directory=str(recipe.directory), entries=entries)
        self.assertEqual(len(entries), 3)
        self.assertEqual(captured, (1, as_json(payload), ""))

    def test_replay_with_rendered_messages(self):
        recipe = self.captured(URLS)
        template = load_template(self.template)
        manifest, prompts = draft_inputs(recipe, template)
        payload = dict(job=recipe.job, directory=str(recipe.directory), entries=manifest["entries"],
                       draft_template=template.identity(), draft_inputs=[p.preview() for p in prompts])
        args = ("--saved-snapshots", "--template", self.template)
        self.assertEqual(self.cli(*args, "--json"), (1, as_json(payload), ""))
        code, text, err = self.cli(*args)
        details = self.check_detail(payload, "template.summary.json")
        self.assertEqual((code, err), (1, ""))
        self.assertEqual(text, f"""Blueprint replay | spring

  Pages          2 total, 1 captured, 1 failed
  Message pairs  1

  Failed         file:///unavailable - invalid URL
  Next           Check the receipts. Use a new job name to retry capture.

  Job            {recipe.directory / "job.json"}
  Receipts       {recipe.directory / "receipts"}
  Messages       {details}
""")

    def test_draft_review_and_decline(self):
        recipe = self.captured(URLS)
        proposal = propose(recipe, self.settings)
        args = ("--draft", self.settings)
        prefix = proposal.identity[:16]
        folder = self.previews / prefix
        expected = f"""Blueprint draft review | spring

  Pages        2 total, 1 captured, 1 failed

  Captured     {PAGE} ({len(WORDS)} characters, en, es)
  Failed       file:///unavailable (invalid URL)

  Model        openai/{DRAFT_MODEL}
  Route        direct
  Calls        1 planned, limit 3
  Estimate     USD {proposal.scope["expected_usd"]}
  Worst case   USD {proposal.scope["upper_usd"]}
  Spend cap    USD 100
  Job SHA-256  {prefix}

  Next         Review the full messages before using --approve.

  Messages     {folder / "preview.txt"}
  Details      {folder / "preview.summary.json"}
"""
        with (forbid_provider_key_reads(), patch("vectorprobe.blueprint.approval.is_terminal", return_value=True),
              patch("builtins.input", return_value="no")):
            self.assertEqual(self.cli(*args, "--json"), (0, as_json(proposal.preview()), ""))
            self.assertFalse(self.previews.exists())
            self.assertEqual(self.cli(*args), (0, expected, ""))
            code, text, err = self.cli(*args, "--approve", "--approved-by", "Reviewer")
            self.assertEqual(text, expected.replace("using --approve", "typing yes"))
            self.assertEqual(code, 2)
            self.assertIn("cancelled", err)
        self.assertFalse(proposal.directory.exists())
        self.assertEqual((folder / "preview.summary.json").read_bytes(), as_json(proposal.preview()).encode())

    def test_altered_preview_cannot_be_approved(self):
        proposal = propose(self.captured(), self.settings)
        self.assertEqual(self.cli("--draft", self.settings)[0], 0)
        path = self.previews / proposal.identity[:16] / "preview.txt"
        path.write_text("unexpected replacement", "utf-8")
        with (forbid_provider_key_reads(), patch("vectorprobe.blueprint.approval.is_terminal", return_value=True),
              patch("builtins.input", side_effect=AssertionError)):
            code, text, err = self.cli("--draft", self.settings, "--approve")
        self.assertEqual((code, text), (2, ""))
        self.assertIn("Preview differs", err)
        self.assertFalse(proposal.directory.exists())

    def test_route_and_unbounded_exposure(self):
        self.captured()
        settings = SETTINGS.replace("openai", "openrouter").replace(DRAFT_MODEL, MODELS["openrouter"])
        self.settings.write_text(settings.replace("max_calls=3", 'route="orchard"'), "utf-8")
        write_draft_route(self.settings)
        code, text, _ = self.cli("--draft", self.settings)
        self.assertEqual(code, 1)
        self.assertIn("Route        orchard", text)
        self.assertIn("Worst case   USD unknown", text)
        self.assertIn("Blocked", text)

    def test_result_and_scripted_recovery(self):
        proposal = propose(self.captured(URLS), self.settings)
        args = ("--draft", self.settings, "--approval", self.approve(proposal))
        with patch("vectorprobe.blueprint.draft_run.required_credentials", return_value={"openai": object()}):
            code, text, err = self.cli(*args, dispatch=lambda req, cred, **kw: sdk(response(req), req))
        self.assertEqual(code, 1)
        self.assertEqual(err, f"  Call 1/1  accepted      {PAGE}\n\n")
        with forbid_provider_key_reads():
            result = execute(proposal, self.approval)
            self.assertEqual(self.cli(*args, "--json"), (1, as_json(result), ""))
            self.assertEqual(self.cli(*args), (1, text, f"  Call 1/1  saved accepted  {PAGE}\n\n"))
        self.assertEqual(text, f"""Blueprint draft | spring

  Candidates  6
  Calls       1 accepted
  Known cost  USD 0.021

  Failed      file:///unavailable - invalid URL
  Next        Review the questions and save the selected rows under a new name.

  Review      {result["directory"]}
  Files       queries.draft.csv, queries.draft.xlsx, queries.manifest.json
  Journal     {proposal.directory / "draft.sqlite"}
  Approval    {self.approval}
""")

    def test_json_interactive_approval_keeps_stdout_parseable(self):
        self.captured()
        args = ("--draft", self.settings, "--json")
        with (patch("vectorprobe.blueprint.approval.is_terminal", return_value=True),
              patch("vectorprobe.blueprint.draft_run.required_credentials", return_value={"openai": object()}),
              patch("builtins.input", return_value="yes")):
            code, text, err = self.cli(*args, "--approve", "--approved-by", "Reviewer",
                                       dispatch=lambda req, cred, **kw: sdk(response(req), req))
        self.assertEqual(code, 0)
        self.assertIn("Type yes", err)
        self.assertNotIn(WORDS, err)
        self.assertEqual(json.loads(text)["candidates"], 6)
        approval, = self.folder.rglob("approval.toml")
        with forbid_provider_key_reads():
            self.assertEqual(self.cli(*args, "--approval", approval), (0, text, ""))

    def test_progress_arrives_before_next_call_and_rejection_has_a_reason(self):
        proposal = propose(self.captured((PAGE, PAGE + "/two")), self.settings)
        observed = []

        def dispatch(request, credential, **kwargs):
            observed.append(sys.stderr.getvalue())
            return sdk(response(request, wrong=True), request)

        with patch("vectorprobe.blueprint.draft_run.required_credentials", return_value={"openai": object()}):
            code, text, err = self.cli("--draft", self.settings, "--approval", self.approve(proposal),
                                       dispatch=dispatch)
        self.assertEqual(code, 1)
        self.assertEqual(observed, ["", f"  Call 1/2  rejected      {PAGE}\n"])
        self.assertEqual(len(err.strip().splitlines()), 2)
        self.assertIn("2 rejected", text)
        self.assertEqual(text.count("no exact matching passage"), 2)
        self.assertNotIn(WORDS, text)

    def test_cap_stop_includes_unsent_call_and_known_cost(self):
        recipe = self.captured((PAGE, PAGE + "/two"))
        limit = propose(recipe, self.settings).scope["inputs"][0]["upper_usd"]
        self.settings.write_text(SETTINGS.replace('"100"', f'"{limit}"'), "utf-8")
        proposal = propose(recipe, self.settings)

        def dispatch(req, cred, **kwargs):
            return sdk(response(req, empty=True), req, charge=limit)

        with patch("vectorprobe.blueprint.draft_run.required_credentials", return_value={"openai": object()}):
            code, text, err = self.cli("--draft", self.settings, "--approval", self.approve(proposal),
                                       dispatch=dispatch)
        self.assertEqual(code, 1)
        self.assertIn("1 empty, 1 pending", text)
        self.assertIn("exceeds USD", text)
        self.assertIn(f"Known cost  USD {limit}", text)
        self.assertIn("Call 2/2  pending", err)

    def test_only_the_optional_socks_dependency_warning_is_silenced(self):
        message = "SOCKS support in urllib3 requires the installation of optional dependencies: specifically, PySocks."
        module = "urllib3.contrib.socks"

        def emit(*args):
            warnings.warn_explicit(message, DependencyWarning, "socks.py", 1, module=module)
            warnings.warn_explicit("Different warning", DependencyWarning, "socks.py", 2, module=module)
            warnings.warn_explicit(message, UserWarning, "socks.py", 3, module=module)
            warnings.warn_explicit(message, DependencyWarning, "other.py", 4, module="other")
            return 0

        with warnings.catch_warnings(record=True) as seen, patch("vectorprobe.cli._dispatch", side_effect=emit):
            warnings.simplefilter("always")
            self.cli("--json")
            warnings.warn_explicit(message, DependencyWarning, "socks.py", 5, module=module)
        self.assertEqual([w.lineno for w in seen], [2, 3, 4, 5])

    def test_terminal_controls_cannot_add_a_progress_line(self):
        self.assertEqual(one_line("Media  folder\n\x1b[31m\u202e"), r"Media  folder\n\x1b[31m\u202e")
