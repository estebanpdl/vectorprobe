import json
from unittest.mock import patch

from tests.manual.support import ManualCase
from vectorprobe.knowledge import ledger
from vectorprobe.knowledge.storage import knowledge_directory
from vectorprobe.manual.journal import namespace, published_campaigns


class ManualKnowledgeTests(ManualCase):
    def test_import_replay_and_correction_stay_in_study_journals(self):
        path = self.save([dict(self.row, model_label="example-reasoner")])
        with patch.object(ledger, "append", side_effect=AssertionError("unexpected knowledge write")):
            result = json.loads(self.cli("import", path, "--json"))
            self.cli("import", path)
            revision = result["revisions"][0]["revision_id"]
            corrected = dict(self.row, model_label="example-reasoner", supersedes=revision, ui_search_shown="off")
            self.cli("import", self.save([corrected]))

        self.assertIsNone(knowledge_directory())
        study = self.study_config
        campaigns = list(published_campaigns(namespace(study.output, study.id), study.id))
        self.assertEqual(len(campaigns), 2)
        changes = {r.supersedes: r.record["ui_search_shown"] for c in campaigns for r in c.revisions}
        self.assertEqual(changes, {None: "on", revision: "off"})

    def test_invalid_batch_cannot_publish_observations(self):
        path = self.save([self.row, self.rows[1] | {"observer": "invalid"}])
        self.cli("import", path, code=2)
        self.assertIsNone(knowledge_directory())
