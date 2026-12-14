from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from unittest.mock import patch

from vectorprobe.blueprint.jobs import capture_job, read_snapshot, replay_job
from vectorprobe.blueprint.recipe import load_recipe
from vectorprobe.cli import main
from vectorprobe.configuration.schema import StudyError
from .fixtures import ARTICLE, PAGE, SITE, WORDS, CaptureCase, fixture_extractor, result


class JobTests(CaptureCase):
    def cli(self, *args):
        output = StringIO()
        error = StringIO()
        with redirect_stdout(output), redirect_stderr(error):
            code = main(["blueprint", str(self.path), *args])
        return code, output.getvalue(), error.getvalue()

    def test_preview_capture_and_verified_replay_through_cli(self):
        recipe = self.recipe((PAGE, "file:///unavailable", PAGE))
        self.wire.responses[PAGE] = result(ARTICLE)
        with (patch("vectorprobe.blueprint.jobs.Client", side_effect=AssertionError),
              patch("vectorprobe.blueprint.jobs.Extractor", side_effect=AssertionError)):
            code, text, _ = self.cli("--json")
            self.assertEqual(code, 0)
            preview = json.loads(text)
            self.assertEqual(preview["urls"], list(recipe.urls))
            self.assertEqual(preview["languages"], ["en", "es"])
            self.assertEqual(len(preview["archive_origins"]), 2)
            self.assertFalse(recipe.directory.parent.exists())
        with (patch("vectorprobe.blueprint.jobs.Client", return_value=self.client(recipe)),
              patch("vectorprobe.blueprint.jobs.Extractor", return_value=fixture_extractor())):
            code, text, _ = self.cli("--capture-only", "--json")
            self.assertEqual(code, 1)
            self.assertEqual(self.cli("--capture-only")[0], 2)
        manifest = json.loads(text)
        a, b, c = manifest["entries"]
        self.assertEqual([a["outcome"], b["outcome"], c["outcome"]], ["captured", "invalid_url", "captured"])
        self.assertEqual(a["receipt"], c["receipt"])
        self.assertEqual(a["snapshot_id"], c["snapshot_id"])
        self.assertEqual(self.wire.counts[PAGE], 1)
        with (patch("vectorprobe.blueprint.jobs.Client", side_effect=AssertionError),
              patch("vectorprobe.blueprint.jobs.Extractor", side_effect=AssertionError)):
            code, replay, _ = self.cli("--saved-snapshots", "--json")
            self.assertEqual(code, 1)
            self.assertEqual(manifest, json.loads(replay))
        metadata, body = read_snapshot(recipe.directory, a["snapshot_id"], PAGE)
        self.assertEqual(metadata["named_url"], PAGE)
        self.assertEqual(body, WORDS)

    def test_bytes_receipts_and_recipe_are_all_bound_to_the_seal(self):
        recipe = self.recipe()
        self.wire.responses[PAGE] = result(ARTICLE)
        manifest = capture_job(recipe, self.collector(recipe))
        entry, = manifest["entries"]
        snapshot = recipe.directory / "snapshots" / entry["snapshot_id"]
        for path in (snapshot / "main.html", snapshot / "text.txt", snapshot / "snapshot.json",
                     recipe.directory / "receipts" / entry["receipt"], recipe.directory / "job.json",
                     recipe.directory / "recipe.toml", recipe.directory / "job.sha256"):
            with self.subTest(name=path.name):
                original = path.read_bytes()
                path.write_bytes(original + b"x")
                self.assertEqual(self.cli("--saved-snapshots")[0], 2)
                path.write_bytes(original)
        self.path.write_bytes(recipe.source + b"\n")
        with self.assertRaisesRegex(StudyError, "match this recipe"):
            replay_job(load_recipe(self.path))

    def test_empty_named_entry_does_not_suppress_other_pages(self):
        recipe = self.recipe(("", PAGE))
        self.wire.responses[PAGE] = result(ARTICLE)
        outcomes = [entry["outcome"] for entry in capture_job(recipe, self.collector(recipe))["entries"]]
        self.assertEqual(outcomes, ["invalid_url", "captured"])

    def test_interrupted_job_preserves_completed_receipts_and_never_recaptures(self):
        recipe = self.recipe((PAGE, SITE + "/next"))
        self.wire.responses[PAGE] = result(ARTICLE)
        collector = self.collector(recipe)
        original = collector.collect
        def interrupt(url):
            if url != PAGE:
                raise KeyboardInterrupt
            return original(url)
        with patch.object(collector, "collect", interrupt), self.assertRaises(KeyboardInterrupt):
            capture_job(recipe, collector)
        self.assertTrue((recipe.directory / "receipts" / "000001.json").is_file())
        with self.assertRaisesRegex(StudyError, "completion seal"):
            replay_job(recipe)
        with self.assertRaisesRegex(StudyError, "already exists"):
            capture_job(recipe, collector)
        self.assertEqual(self.wire.counts[PAGE], 1)

    def test_simultaneous_capture_has_one_writer(self):
        recipe = self.recipe()
        self.wire.responses[PAGE] = result(ARTICLE)
        def capture():
            try:
                return capture_job(recipe, self.collector(recipe))["entries"][0]["outcome"]
            except StudyError as exc:
                return str(exc)
        with ThreadPoolExecutor(max_workers=2) as pool:
            answers = list(pool.map(lambda _: capture(), range(2)))
        self.assertIn("captured", answers)
        self.assertTrue(any("already exists" in answer for answer in answers), answers)
        self.assertEqual(self.wire.counts[PAGE], 1)
        self.assertEqual(replay_job(recipe)["entries"][0]["outcome"], "captured")

    def test_recipe_rejects_unsafe_names_scopes_unknown_keys_and_nonprivate_destinations(self):
        for change in ('job="../escape"', 'job="NUL"', 'version=2', 'languages=["invalid@"]',
                       'redirect_origins=["https://source.test/pages"]', 'extra=true',
                       'archive_origins=["https://source.test"]', '[limits]\nmax_bytes=0'):
            with self.subTest(change=change):
                self.recipe()
                key = change.partition("=")[0]
                lines = [line for line in self.path.read_text().splitlines() if line.split(" = ")[0] != key]
                self.path.write_text("\n".join([*lines, change]))
                self.assertEqual(self.cli()[0], 2)
        self.recipe()
        (self.folder / ".git").mkdir()
        self.assertIn("outside the Git repository", self.cli()[2])

    def test_replay_rejects_a_singly_named_digest_file_replaced_by_a_hardlink(self):
        recipe = self.recipe()
        self.wire.responses[PAGE] = result(ARTICLE)
        entry, = capture_job(recipe, self.collector(recipe))["entries"]
        text = recipe.directory / "snapshots" / entry["snapshot_id"] / "text.txt"
        os.link(text, self.folder / "alias")
        self.assertEqual(self.cli("--saved-snapshots")[0], 2)
