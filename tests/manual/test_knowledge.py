import json

from tests.manual.support import ManualCase
from vectorprobe.knowledge import ledger
from vectorprobe.knowledge.evidence import rebuild


class SurfaceEvidenceTests(ManualCase):
    def test_surface_facts_only_and_replay_is_idempotent(self):
        path = self.save([dict(self.row, model_label="example-reasoner")])
        result = json.loads(self.cli("import", path, "--json"))
        self.cli("import", path)
        self.assertEqual(rebuild(ledger.read()), {})
        row, = ledger.read()
        self.assertEqual(row["receipt"], result["revisions"][0]["revision_id"])
        self.assertEqual(row["campaign"], result["run_id"])
        self.assertIsNone(row["provider"])
        self.assertEqual(row["kind"], "surface")
        self.assertEqual(row["surface"], "example-web")
        self.assertEqual(row["condition"], {"ui_search_shown": "on", "ui_reasoning_shown": "unknown"})
        for key in ("usage", "error", "answer_text", "prompt_text", "observer", "ui_message", "notes", "sources"):
            self.assertNotIn(key, row)
            if self.row.get(key):
                self.assertNotIn(self.row[key], json.dumps(row, ensure_ascii=False))

        corrected = dict(self.row, model_label="example-reasoner", supersedes=row["receipt"], ui_search_shown="off")
        self.cli("import", self.save([corrected]))
        first, second = ledger.read()
        self.assertEqual(first, row)
        self.assertEqual(second["supersedes"], first["receipt"])
        self.assertEqual(second["condition"]["ui_search_shown"], "off")
        self.assertEqual(ledger.forget("openai", None), 0)
        self.assertEqual(ledger.forget("surface", None), 2)
        self.assertEqual(ledger.read(), [])

    def test_invalid_batch_cannot_publish_observations(self):
        path = self.save([self.row, self.rows[1] | {"observer": "invalid"}])
        self.cli("import", path, code=2)
        self.assertEqual(ledger.read(), [])
