import contextlib
import getpass
import io
import os
from pathlib import Path
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from tempfile import TemporaryDirectory
from unittest import TestCase, mock

from tests.network_guard import sitecustomize
from vectorprobe.auth import protection
from vectorprobe.auth.commands import resolve
from vectorprobe.auth.schema import AuthError, ENVIRONMENT
from vectorprobe.auth.store import CredentialStore
from vectorprobe.cli import main

SECRET = "fixture-secret-for-credential-checks"


class AuthTests(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.home = self.root / "isolated"
        self.target = self.home / "credentials.json"
        self.env = self.enterContext(mock.patch.dict(os.environ, {"VECTORPROBE_HOME": str(self.home)}))
        for name in ENVIRONMENT.values():
            self.env.pop(name, None)
        self.store = CredentialStore()

    def cli(self, action, provider, *extra):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                result = main(["auth", action, provider, *extra])
            except SystemExit as exc:
                result = exc.code
        return result, out.getvalue() + err.getvalue()

    def test_precedence_per_provider_and_no_default_home_access(self):
        with mock.patch.object(Path, "home", side_effect=AssertionError("real home access")):
            for provider in ENVIRONMENT:
                self.assertEqual(self.cli("status", provider), (0, f"{provider}: missing\n"))
            self.assertFalse(self.home.exists())
            self.store.update("gemini", SECRET)
            self.store.update("openai", "stored-placeholder")
            self.env["OPENAI_API_KEY"] = SECRET
            with mock.patch.object(CredentialStore, "read", side_effect=AssertionError("shadowed store")):
                self.assertEqual(resolve("openai").value, SECRET)
                self.assertEqual(self.cli("status", "openai"), (0, "openai: environment\n"))
                self.env["OPENAI_API_KEY"] = " "
                self.assertEqual(self.cli("status", "openai")[0], 2)
            self.assertEqual(self.cli("status", "gemini"), (0, "gemini: store\n"))
            self.assertNotIn(SECRET, repr(resolve("gemini")))
            self.assertEqual(self.cli("remove", "gemini"), (0, "gemini: removed\n"))
            self.assertEqual(self.cli("remove", "gemini"), (0, "gemini: absent\n"))
            self.assertEqual(self.store.read(), {"version": 1, "openai": "stored-placeholder"})

    def test_default_store_resolves_inside_a_disposable_user_home(self):
        del self.env["VECTORPROBE_HOME"]
        with mock.patch.object(Path, "home", return_value=self.root):
            self.assertEqual(self.cli("status", "xai"), (0, "xai: missing\n"))
            self.assertFalse((self.root / ".vectorprobe").exists())
            self.store.update("xai", SECRET)
            self.assertTrue((self.root / ".vectorprobe" / "credentials.json").is_file())
            self.assertEqual(self.cli("status", "xai"), (0, "xai: store\n"))

    def test_masked_prompt_refuses_echo_cancellation_and_secret_arguments(self):
        with mock.patch("vectorprobe.auth.commands._terminal", return_value=True):
            with mock.patch("getpass.getpass", return_value=SECRET) as masked:
                self.assertEqual(self.cli("set", "openai"), (0, "openai: saved\n"))
                masked.assert_called_once()
            for problem in (getpass.GetPassWarning(), EOFError(), KeyboardInterrupt()):
                with mock.patch("getpass.getpass", side_effect=problem):
                    self.assertEqual(self.cli("set", "openai")[0], 2)
        self.assertEqual(self.store.read()["openai"], SECRET)
        for args in (("set", "openai", SECRET), ("set", SECRET), (SECRET, "openai")):
            code, output = self.cli(*args)
            self.assertEqual(code, 2)
            self.assertNotIn(SECRET, output)
        with mock.patch("vectorprobe.auth.commands._terminal", return_value=False), mock.patch("getpass.getpass") as masked:
            self.assertEqual(self.cli("set", "openai")[0], 2)
            masked.assert_not_called()

    def test_owner_only_creation_and_refusal_of_insecure_home_and_file(self):
        self.store.update("anthropic", SECRET)
        for path in (self.home, self.target, self.home / ".credentials.lock"):
            protection.check_private(path, directory=path == self.home)
        if os.name == "nt":
            command = ["icacls", str(self.target), "/grant", "*S-1-1-0:R"]
            subprocess.run(command, check=True, stdout=subprocess.DEVNULL)
        else:
            self.target.chmod(0o644)
        for action in ("status", "remove"):
            code, output = self.cli(action, "anthropic")
            self.assertEqual(code, 2)
            self.assertNotIn(SECRET, output)
        with self.assertRaises(AuthError):
            self.store.update("gemini", "another-fixture")
        self.assertIn(SECRET, self.target.read_text("utf-8"))
        self.env["VECTORPROBE_HOME"] = str(self.root / "insecure")
        insecure = Path(self.env["VECTORPROBE_HOME"])
        insecure.mkdir()
        if os.name == "posix":
            insecure.chmod(0o755)
        self.assertEqual(self.cli("status", "anthropic")[0], 2)

    def test_redirected_ancestors_and_hard_links_refused(self):
        self.store.update("openrouter", SECRET)
        linked = self.root / "linked"
        if os.name == "nt":
            # Create a junction with the native PowerShell filesystem provider.
            subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command",
                            "New-Item -ItemType Junction -Path $env:VP_LINK -Target $env:VP_TARGET | Out-Null"],
                           env=dict(os.environ, VP_LINK=str(linked), VP_TARGET=str(self.home)), check=True)
        else:
            linked.symlink_to(self.home, target_is_directory=True)
        for path in (linked, linked / "nested", self.home / ".." / "other", Path("relative")):
            self.env["VECTORPROBE_HOME"] = str(path)
            self.assertEqual(self.cli("status", "openrouter")[0], 2)
        self.env["VECTORPROBE_HOME"] = str(self.home)
        os.link(self.target, self.root / "alias")
        self.assertEqual(self.cli("remove", "openrouter")[0], 2)
        self.assertTrue(self.target.exists())

    def test_corrupt_bytes_and_replacement_failure_preserve_store(self):
        self.store.update("openai", SECRET)
        before = self.target.read_bytes()
        with mock.patch("os.replace", side_effect=OSError(SECRET)):
            with self.assertRaises(AuthError) as caught:
                self.store.update("openai", "replacement")
        self.assertNotIn(SECRET, str(caught.exception))
        self.assertEqual(self.target.read_bytes(), before)
        self.assertFalse(list(self.home.glob("*.tmp")))
        for text in ('{"version":1,"version":1}', '{"version":2}', '{"version":1,"other":"secret"}', SECRET):
            self.target.write_text(text, "utf-8")
            code, output = self.cli("status", "openai")
            self.assertEqual(code, 2)
            self.assertNotIn(SECRET, output)

    def test_concurrent_updates_preserve_other_providers(self):
        with ThreadPoolExecutor(max_workers=3) as pool:
            list(pool.map(lambda p: self.store.update(p, "fixture-" + p), ENVIRONMENT))
        self.assertEqual(self.store.read(), {"version": 1, **{p: "fixture-" + p for p in ENVIRONMENT}})

    def test_redirected_console_input_never_reads_key(self):
        result = subprocess.run([sys.executable, "-m", "vectorprobe", "auth", "set", "openai"],
                                input=SECRET, capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 2)
        self.assertIn("masked terminal", result.stderr)
        self.assertNotIn(SECRET, result.stdout + result.stderr)
        self.assertFalse(self.home.exists())
