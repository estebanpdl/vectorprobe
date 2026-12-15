"""Check the operator and JSON forms of each records command."""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
from unittest.mock import patch

from tests.manual.support import ManualCase
from tests.providers.openrouter.test_model_catalog import CFG
from tests.support import forbid_provider_key_reads
from tests.support.openrouter import public_listing
from vectorprobe.auth import protection
from vectorprobe.auth.store import CredentialStore
from vectorprobe.cli import main
from vectorprobe.providers.openrouter import catalog


class UtilityOutputTests(ManualCase):
    def invoke(self, *args, code=0):
        with redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err, forbid_provider_key_reads():
            try:
                actual = main(list(map(str, args)))
            except SystemExit as exc:
                actual = exc.code
        self.assertEqual(actual, code, err.getvalue())
        return out.getvalue(), err.getvalue()

    def machine(self, *args):
        out, err = self.invoke(*args, "--json")
        self.assertEqual(err, "")
        data = json.loads(out)
        self.assertEqual((data["version"], data["command"]), (1, args[0]))
        return data

    def test_export_reconcile_and_reproject(self):
        directory = Path(self.machine("run", self.path)["results"]["files"]["results.jsonl"]).parent
        target = self.root / "cells.csv"
        sources = self.root / "cells.sources.csv"
        self.assertEqual(self.invoke("export", directory, target), (f"""Export | CSV

  Rows         2
  Source rows  0

  Cells        {target}
  Sources      {sources}
""", ""))
        saved = [p.read_bytes() for p in (target, sources)]
        data = self.machine("export", directory, target)
        self.assertEqual((data["rows"], data["sources"]), (2, 0))
        self.assertEqual(data["files"], dict(cells=str(target), sources=str(sources)))
        self.assertEqual(saved, [p.read_bytes() for p in (target, sources)])
        self.assertEqual(self.invoke("reconcile", self.path), (f"""Receipt reconciliation

  Changed attempts  0
  Settled           USD 0

  Directory         {directory}
  Records           results.jsonl, attempts.jsonl, study.snapshot.json
""", ""))
        balance = self.machine("reconcile", directory)
        self.assertEqual(balance["balance"]["settled_usd"], "0")
        self.assertEqual(balance["changed_attempts"], 0)
        self.assertEqual(self.invoke("reproject", directory), (f"""Campaign projections

  Cells      2

  Directory  {directory}
  Records    results.jsonl, attempts.jsonl, study.snapshot.json
""", ""))
        projection = self.machine("reproject", self.path)
        self.assertEqual(projection["counts"], {"answered": 2})
        self.assertEqual(projection["files"], balance["files"])
        self.assertTrue(all(Path(p).is_file() for p in projection["files"].values()))

    def test_manual_template_import_and_replay(self):
        path = self.root / "sheet.xlsx"
        self.assertEqual(self.invoke("manual", "template", self.path, path), (f"""Manual template | canopy

  Created   2 starter rows

  Template  {path}
  Evidence  {self.root / "ev"}
""", ""))
        self.assertEqual(self.machine("manual", "template", self.path, path)["rows"], 2)
        self.assertEqual(self.invoke("manual", "import", self.path, path), (f"""Manual import

  Ready  0 observations

  Next   Fill in the observation rows before importing.

  Input  {path}
""", ""))
        path = self.save([self.row])
        text, err = self.invoke("manual", "import", self.path, path)
        self.assertEqual(err, "")
        detail, = self.root.rglob("import.summary.json")
        self.assertEqual(text, f"""Manual import

  Published     1 observation
  Verified      0 attachments

  Directory     {detail.parent}
  Journal       journal.sqlite
  Revision IDs  import.summary.json
""")
        published = json.loads(detail.read_bytes())
        self.assertFalse(published["replay"])
        self.assertEqual(published["revisions"][0]["source_row"], 2)
        self.assertNotIn("literal answer", detail.read_text("utf-8"))
        replay = self.machine("manual", "import", self.path, path)
        self.assertEqual(replay, published | {"replay": True})
        self.assertEqual(json.loads(detail.read_bytes()), published)
        with patch("vectorprobe.utility_commands.save_summary", side_effect=OSError("disk full")):
            text, err = self.invoke("manual", "import", self.path, path)
        self.assertEqual(err, "")
        self.assertIn("Journal saved", text)
        self.assertIn("Already imported", text)

    def test_auth_json_only_exposes_action_provider_and_status(self):
        with patch("vectorprobe.auth.commands.is_terminal", return_value=True), \
                patch("getpass.getpass", return_value="private-fixture"), \
                patch.object(CredentialStore, "read", return_value={"openai": "private-fixture"}), \
                patch.object(CredentialStore, "update", side_effect=["saved", "removed"]):
            for action, status in (("set", "saved"), ("status", "store"), ("remove", "removed")):
                self.assertEqual(self.machine("auth", action, "openai"),
                                 dict(version=1, command="auth", action=action, provider="openai", status=status))
        out, err = self.invoke("auth", "set", "openai", "--json", "private-fixture", code=2)
        self.assertEqual(out, "")
        self.assertNotIn("private-fixture", err)

    def test_model_refresh_counts_public_requests_and_keeps_json_quiet(self):
        self.write(CFG)
        directory = protection.home_path() / "knowledge" / "catalog"
        with patch("vectorprobe.providers.openrouter.catalog.public_json", side_effect=public_listing().__getitem__) as fetch:
            text, err = self.invoke("refresh-models", self.path)
            self.assertEqual(fetch.call_count, 3)
            self.assertFalse(catalog.sidecar(self.path).exists())
            snapshot = directory / json.loads((directory / "current").read_bytes())["file"]
            stamp = json.loads(snapshot.read_bytes())["retrieved_at"]
            self.assertEqual(err, """  Call 1/3  received      model catalog
  Call 2/3  received      retention policies
  Call 3/3  received      example/new-text-model
""")
            self.assertEqual(text, f"""
OpenRouter catalog

  Models     1
  Endpoints  3
  Retrieved  {stamp}

  Snapshot   {snapshot}
""")
            data = self.machine("refresh-models", self.path)
            self.assertEqual((data["models"], data["endpoints"]), (1, 3))
            self.assertNotEqual(data["file"], str(snapshot))
            snapshot = Path(data["file"])
            self.assertEqual(snapshot.parent, directory)
            self.assertEqual(snapshot.name, json.loads((directory / "current").read_bytes())["file"])
            saved = snapshot.read_bytes()
            fetch.side_effect = OSError("offline")
            out, err = self.invoke("refresh-models", self.path, code=2)
            self.assertEqual(out, "")
            self.assertIn("Call 1/3  failed", err)
            self.assertEqual(saved, snapshot.read_bytes())
            self.assertEqual(snapshot.name, json.loads((directory / "current").read_bytes())["file"])
