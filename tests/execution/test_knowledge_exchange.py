"""Exchange files must stay outside the private application home."""

import os
from pathlib import Path
from unittest.mock import patch

from tests.support import StudyCase
from vectorprobe.auth import protection
from vectorprobe.configuration.schema import StudyError
from vectorprobe.knowledge import ledger


class ExchangeBoundaryTests(StudyCase):
    def test_linked_parent_cannot_import_from_or_export_to_home(self):
        home = protection.home_path()
        protection.ensure_home(home)
        alias = self.root / "elsewhere"
        if os.name == "nt":
            from _winapi import CreateJunction
            CreateJunction(str(home), str(alias))
            self.addCleanup(alias.rmdir)
        else:
            alias.symlink_to(home, target_is_directory=True)
        source = home / "input.json"
        source.write_bytes(b"must remain unread")
        for directory in (home, alias):
            with self.subTest(directory=directory):
                with self.assertRaisesRegex(StudyError, "outside the application home"):
                    ledger.import_file(directory / "input.json")
                with self.assertRaisesRegex(StudyError, "outside the application home"):
                    ledger.export_file(directory / "new.json")
        self.assertEqual(list(home.iterdir()), [source])

    def test_import_rejects_a_different_opened_file_before_reading(self):
        source = self.root / "exchange.json"
        ledger.export_file(source)
        other = self.root / "different.json"
        other.write_bytes(b"must remain unread")
        original_open = os.open

        def redirect(path, flags):
            self.assertEqual(path, source)
            return original_open(other, flags)

        with patch.object(os, "open", side_effect=redirect), \
                self.assertRaisesRegex(StudyError, "changed while opening"):
            ledger.import_file(source)
        self.assertFalse(protection.home_path().exists())

    def test_import_uses_one_open_file_and_rejects_multiple_links(self):
        source = self.root / "exchange.json"
        ledger.export_file(source)
        with patch.object(Path, "read_bytes", side_effect=AssertionError("path reopened")):
            self.assertEqual(ledger.import_file(source), 0)
        os.link(source, self.root / "another.json")
        with self.assertRaisesRegex(StudyError, "regular, unlinked"):
            ledger.import_file(source)

    def test_export_creates_a_private_file_exclusively(self):
        destination = self.root / "exchange.json"
        self.assertEqual(ledger.export_file(destination), 0)
        protection.check_private(destination)
        saved = destination.read_bytes()
        with self.assertRaises(FileExistsError):
            ledger.export_file(destination)
        self.assertEqual(destination.read_bytes(), saved)
