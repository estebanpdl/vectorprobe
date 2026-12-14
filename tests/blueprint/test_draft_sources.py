import json
from dataclasses import replace
from pathlib import Path
from shutil import copyfile

from tests.support import forbid_provider_key_reads
from tests.support.blueprint_models import DRAFT_STUDY
from vectorprobe.blueprint.draft_plan import propose
from vectorprobe.blueprint.jobs import capture_job, replay_job
from vectorprobe.blueprint.recipe import load_recipe
from vectorprobe.configuration.schema import StudyError
from vectorprobe.configuration.study import load_study
from vectorprobe.execution.campaign import verify_cell
from vectorprobe.planning.planner import compile_plan, digest
from .fixtures import ARTICLE, PAGE, WORDS, result as page_result
from .test_draft import DraftCase, response, sdk


class DraftSourceTests(DraftCase):
    def import_pair(self, result):
        self.approved = self.folder / "selected.csv"
        self.manifest = self.approved.with_suffix(".manifest.json")
        copyfile(result["draft_csv"], self.approved)
        copyfile(result["manifest"], self.manifest)
        self.study = self.folder / "study.toml"
        config = DRAFT_STUDY.replace('["en", "es"]', '["en", "es", "ru"]')
        self.study.write_text(config + '\n[[queries.files]]\nid="reviewed"\npath="selected.csv"\n', "utf-8")
        return load_study(self.study)

    def test_source_languages_and_local_narrative_survive_the_review_round_trip(self):
        label = "Flower counts, весна"
        tagged = f'{{url="{PAGE}", languages=["en","ru"], narrative="{label}"}}'
        self.path.write_text(f'version=1\njob="garden"\nlanguages=["es"]\n'
                             f'urls=[{tagged}, "{PAGE}/two", {tagged}]\n', "utf-8")
        recipe = load_recipe(self.path)
        for url in recipe.urls:
            self.wire.responses[url] = page_result(ARTICLE)
        capture_job(recipe, self.collector(recipe))
        self.assertEqual(self.wire.counts[PAGE], 1)
        self.assertEqual(recipe.preview()["urls"][0]["narrative"], label)
        for old, new in ((label, "Another label"), ('"ru"', '"fr"')):
            self.path.write_bytes(recipe.source.replace(old.encode(), new.encode()))
            edited = load_recipe(self.path)
            self.assertNotEqual(edited.preview()["recipe_sha256"], recipe.preview()["recipe_sha256"])
            with self.assertRaisesRegex(StudyError, "does not match"):
                replay_job(edited)
        self.path.write_bytes(recipe.source)
        template = self.folder / "paired.toml"
        template.write_text('''version="two"
schema_version=1
variants=["neutral","leading"]
system="Write a neutral and a leading question."
message="$narrative"
''', "utf-8")
        with forbid_provider_key_reads():
            code, stdout, error = self.cli("--saved-snapshots", "--template", template, "--json")
            self.assertEqual(code, 0, error)
            preview = json.loads(stdout)
            proposal = propose(recipe, self.settings, template)
        self.assertEqual(preview["draft_inputs"], proposal.preview()["messages"])
        self.assertEqual([m["languages"] for m in preview["draft_inputs"]], [["en", "ru"], ["es"]])
        self.assertEqual(proposal.scope["planned_calls"], 2)
        self.approve(proposal)

        def dispatch(req, credential, **kwargs):
            self.assertNotIn(label, req["system_prompt"] + req["prompt"])
            self.assertEqual(json.loads(req["prompt"]), WORDS)
            answer = json.loads(response(req))
            for group in answer["claims"][0]["prompts"]:
                group.pop("counter")
            return sdk(json.dumps(answer), req)

        result = self.run_draft(proposal, dispatch)
        study = self.import_pair(result)
        self.assertEqual([(q.language, q.narrative, q.variant) for q in study.queries],
                         [(lang, name, variant) for lang, name in (("en", label), ("ru", label), ("es", None))
                          for variant in ("neutral", "leading")])
        manifest = json.loads(self.manifest.read_bytes())
        self.assertEqual([s["narrative"] for s in manifest["sources"]], [label, None, label])
        selected = self.approved.with_suffix(".xlsx")
        copyfile(Path(result["directory"]) / "queries.draft.xlsx", selected)
        config = self.study.read_text("utf-8")
        self.study.write_text(config.replace("selected.csv", "selected.xlsx"), "utf-8")
        self.assertEqual(load_study(self.study).queries, study.queries)
        self.study.write_text(config, "utf-8")
        for query in study.queries:
            self.assertEqual(manifest["provenance"][query.provenance_id]["narrative"], query.narrative)
        cell = compile_plan(study).cells[0]
        verify_cell(cell, active=True)
        with self.assertRaisesRegex(StudyError, "provenance mismatch"):
            verify_cell(replace(cell, admission=replace(cell.admission, narrative="Other")), active=False)
        self.approved.write_text(self.approved.read_text("utf-8").replace(label, "Changed"), "utf-8")
        with self.assertRaisesRegex(StudyError, "mismatched source row"):
            load_study(self.study)

    def test_url_tables_validate_overrides_and_conflicting_repeats(self):
        for entry in ('{}', '{url=2}', '{url="a", unexpected=1}', '{url="a", narrative=" "}',
                      '{url="a", languages=[]}', '{url="a", languages=["en","EN"]}',
                      '{url="a", languages=["invalid@"]}', '{url="a", narrative="First"}, "a"'):
            self.path.write_text(f'version=1\njob="garden"\nlanguages=["en"]\nurls=[{entry}]', "utf-8")
            with self.subTest(entry=entry), self.assertRaisesRegex(StudyError, "urls"):
                load_recipe(self.path)
        self.assertEqual(self.wire.calls, [])

    def test_custom_variant_survives_review_and_must_match_the_manifest(self):
        template = self.folder / "single.toml"
        template.write_text('''version = "single"
schema_version = 1
variants = ["follow up"]
system = "Write one follow-up question in each language."
message = "$narrative"
''', encoding="utf-8")
        proposal = propose(self.captured(), self.settings, template)
        self.approve(proposal)

        def dispatch(req, credential, **kwargs):
            answer = json.loads(response(req))
            for group in answer["claims"][0]["prompts"]:
                group.pop("leading")
                group.pop("counter")
                group["follow up"] = group.pop("neutral")
            return sdk(json.dumps(answer), req)

        result = self.run_draft(proposal, dispatch)
        self.assertEqual(result["candidates"], 2)
        study = self.import_pair(result)
        for query in study.queries:
            self.assertEqual(query.variant, "follow up")
            self.assertEqual(query.provenance["variant"], "follow up")
        original = self.approved.read_text("utf-8")
        self.approved.write_text(original.replace("follow up", "neutral"), "utf-8")
        with self.assertRaisesRegex(StudyError, "mismatched source row"):
            load_study(self.study)
        self.approved.write_text(original, "utf-8")
        payload = json.loads(self.manifest.read_bytes())
        self.assertEqual(payload["template"]["variants"], ["follow up"])
        payload.pop("manifest_sha256")
        payload["template"]["variants"] = ["neutral"]
        payload["manifest_sha256"] = digest("draft-manifest", payload)
        self.manifest.write_text(json.dumps(payload), encoding="utf-8")
        with self.assertRaisesRegex(StudyError, "invalid provenance"):
            load_study(self.study)
