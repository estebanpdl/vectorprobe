import json
from shutil import copyfile

from tests.support.blueprint_models import DRAFT_STUDY
from vectorprobe.blueprint.draft_plan import propose
from vectorprobe.configuration.schema import StudyError
from vectorprobe.configuration.study import load_study
from vectorprobe.planning.planner import digest
from .test_draft import DraftCase, response, sdk


class DraftSourceTests(DraftCase):
    def import_pair(self, result):
        self.approved = self.folder / "selected.csv"
        self.manifest = self.approved.with_suffix(".manifest.json")
        copyfile(result["draft_csv"], self.approved)
        copyfile(result["manifest"], self.manifest)
        self.study = self.folder / "study.toml"
        self.study.write_text(DRAFT_STUDY + '\n[[queries.files]]\nid="reviewed"\npath="selected.csv"\n', "utf-8")
        return load_study(self.study)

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
