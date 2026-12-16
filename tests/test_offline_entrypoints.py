"""Offline interpreter, installed console and wheel contracts."""

from hashlib import sha256
import json
import os
from pathlib import Path
import re
from shutil import copy2
import subprocess
import sys
import venv

from tests.network_guard import sitecustomize
from vectorprobe.execution.adapter import fake_transport
from vectorprobe.execution.runner import resume
from tests.support import EXAMPLE, ROOT, StudyCase
from tests.support.blueprint_models import DRAFT_MODEL, write_draft_prices
from tests.support.campaigns import silent, unpack_campaign
from tests.support.packaging import build_wheel, copy_project_source


CATALOGS = (
    "resources/pricing/prices.json",
    "resources/pricing/prices-2026-11-26.2.json",
    "resources/pricing/prices-2026-11-27.1.json",
    "resources/pricing/prices-2026-11-27.2.json",
    "resources/openrouter/openrouter-models.json",
    "resources/openrouter/openrouter-model-aliases.json",
)
PROMPT_ASSETS = (
    "blueprint/templates/study-prompts-v1.toml",
    "blueprint/templates/study-prompts-v1.schema.json",
)
PROBE = """
import os, sys
from pathlib import Path
try:
    sys.audit("socket.connect", None, ("192.0.2.1", 443))
except AssertionError as exc:
    assert "network disabled" in str(exc)
else:
    raise RuntimeError("offline network guard missing")
home = Path(os.environ["VECTORPROBE_HOME"])
assert home.is_absolute()
print(home)
"""


class OfflineEntrypointTests(StudyCase):
    def child(self, command, env, code=0):
        result = subprocess.run(command, cwd=self.root, env=env, capture_output=True, encoding="utf-8")
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        return result.stdout, result.stderr

    def test_targeted_import_overrides_inherited_home_and_guards_children(self):
        decoy = self.root / "parent-store"
        env = dict(os.environ, PYTHONPATH=str(ROOT), VECTORPROBE_HOME=str(decoy),
                   VECTORPROBE_TEST_TMPDIR=str(self.root))
        script = ("import tests.configuration.test_study\n" + PROBE + "\nimport subprocess\n"
                  f"os.environ['VECTORPROBE_HOME'] = {str(decoy)!r}\n"
                  f"print(subprocess.check_output([sys.executable, '-c', {PROBE!r}], text=True).strip())")
        stdout, _ = self.child([sys.executable, "-c", script], env)
        parent, child = map(Path, stdout.splitlines())
        self.assertEqual(parent, child)
        self.assertTrue(parent.is_relative_to(self.root))
        self.assertNotEqual(parent, decoy)
        self.assertFalse(parent.parent.exists())
        self.assertFalse(decoy.exists())

    def test_isolated_wheel_console_and_module_from_foreign_directory(self):
        self.assertFalse(self.root.resolve().is_relative_to(ROOT))
        env = dict(os.environ, PYTHONPATH=str(Path(sitecustomize.__file__).parent),
                   PIP_NO_INDEX="1", PIP_CONFIG_FILE=os.devnull, PIP_DISABLE_PIP_VERSION_CHECK="1")
        self.child([sys.executable, "-c", PROBE], env)
        source = self.root / "source"
        copy_project_source(source)
        wheel = build_wheel(source, self.root)
        prefix = self.root / "installed"
        venv.EnvBuilder(with_pip=False, system_site_packages=True).create(prefix)
        scripts = prefix / ("Scripts" if os.name == "nt" else "bin")
        python = scripts / ("python.exe" if os.name == "nt" else "python")
        console = scripts / ("vectorprobe.exe" if os.name == "nt" else "vectorprobe")
        self.child([sys.executable, "-m", "pip", "--python", str(python), "install",
                    "--no-index", "--no-deps", "--no-cache-dir", "--ignore-installed", str(wheel)], env)
        aliases = str(ROOT / "tests" / "support" / "module_aliases.py")
        for interpreter, child_env, package_root in (
            (sys.executable, os.environ, ROOT / "src"), (str(python), env, prefix),
        ):
            with self.subTest(module_identity=str(package_root)):
                self.child([interpreter, "-P", aliases, str(package_root)], child_env)
        # The worker, catalog loaders and reader assets must resolve inside the wheel.
        probe = PROBE + """
import json
from hashlib import sha256
from importlib.resources import files
from vectorprobe.providers.openrouter import catalog as gateway_catalog
from vectorprobe.accounting import pricing
from vectorprobe.blueprint.prompt_output import checked_candidates
from vectorprobe.blueprint.prompt_template import load_template
from vectorprobe.providers import worker
prefix = Path(sys.argv[1])
assert Path(worker.__file__).resolve().is_relative_to(prefix)
package = Path(files("vectorprobe")).resolve()
assert package.is_relative_to(prefix)
prompt = load_template().render("a" * 64, "Empty observation card.", ("en",))
response = dict(schema_version=1, occurrence_id=prompt.occurrence_id, claims=[])
assert checked_candidates(json.dumps(response), prompt) == []
assert pricing.BUILTIN == package / "resources/pricing/prices.json"
assert gateway_catalog.BUNDLED == package / "resources/openrouter/openrouter-models.json"
assert pricing.load_catalog()["version"] == json.loads(pricing.BUILTIN.read_text("utf-8"))["version"]
for path in pricing.BUILTIN.parent.glob("prices-*.json"):
    assert pricing.load_catalog(path)["version"] == path.stem.removeprefix("prices-"), path.name
assert gateway_catalog.read_snapshot(gateway_catalog.BUNDLED)["models"]
aliases = gateway_catalog.BUNDLED.with_name("openrouter-model-aliases.json")
for listing in json.loads(aliases.read_text("utf-8")):
    for tag, provider in listing["endpoints"].items():
        facts = dict(model=listing["model"], source=listing["source"], retrieved_at=listing["snapshot_at"],
                     tag=tag, provider=provider)
        assert gateway_catalog.endpoint_alias(listing["model"], facts) == listing["model_alias"]
print(json.dumps({name: sha256((package / name).read_bytes()).hexdigest() for name in sys.argv[2:]}))
"""
        package = ROOT / "src/vectorprobe"
        reader = package / "app/streamlit_app"
        assets = sorted(path.relative_to(package).as_posix() for path in reader.rglob("*")
                        if path.is_file() and "__pycache__" not in path.parts)
        names = (*CATALOGS, *PROMPT_ASSETS, *assets)
        stdout, _ = self.child([str(python), "-c", probe, str(prefix), *names], env)
        expected = {name: sha256((package / name).read_bytes()).hexdigest() for name in names}
        self.assertEqual(json.loads(stdout.splitlines()[-1]), expected)

        def both(args, code=0):
            cli = self.child([str(console), *args], env, code)
            module = self.child([str(python), "-m", "vectorprobe", *args], env, code)
            if args[0] == "resume":
                # Separate processes can finish on opposite sides of a second boundary.
                def comparable(output):
                    stdout, stderr = output
                    text, matches = re.subn(r"(?m)^( Resume · .+ · finished in )\d{2,}:[0-5]\d$",
                                            r"\1<elapsed>", stdout)
                    self.assertEqual(matches, 1, stdout)
                    return text, stderr
                self.assertEqual(comparable(cli), comparable(module))
            else:
                self.assertEqual(cli, module)
            return cli[0]

        example = copy2(EXAMPLE, self.root / "example.toml")
        self.assertIn("16 cells", both(["validate", str(example)]))
        recipe = self.root / "sources.toml"
        recipe.write_text('version=1\njob="spring"\nurls=["https://source.test/notes"]\n'
                          'languages=["en"]\n', encoding="utf-8")
        preview = json.loads(both(["blueprint", str(recipe), "--json"]))
        self.assertEqual(preview["job"], "spring")
        self.assertEqual(preview["draft_template"]["template_sha256"], expected[PROMPT_ASSETS[0]])
        self.assertEqual(preview["draft_template"]["schema_sha256"], expected[PROMPT_ASSETS[1]])
        edited = self.root / "prompt.toml"
        edited.write_bytes((package / PROMPT_ASSETS[0]).read_bytes() + b"\n# Trial wording\n")
        trial = json.loads(both(["blueprint", str(recipe), "--template", str(edited), "--json"]))["draft_template"]
        self.assertEqual(trial["template_version"], preview["draft_template"]["template_version"])
        self.assertEqual(trial["template_sha256"], sha256(edited.read_bytes()).hexdigest())
        self.assertNotEqual(trial["template_sha256"], preview["draft_template"]["template_sha256"])
        self.assertFalse((self.root / "blueprint").exists())
        recipe.write_text(recipe.read_text("utf-8").replace("https://source.test/notes", "file:///unavailable"), "utf-8")
        self.child([str(console), "blueprint", str(recipe), "--capture-only"], env, code=1)
        drafting = self.root / "draft.toml"
        write_draft_prices(self.root)
        drafting.write_text(f'version=1\nprovider="openai"\nmodel="{DRAFT_MODEL}"\n'
                            'price_catalog="prices.json"\n', "utf-8")
        preview = json.loads(both(["blueprint", str(recipe), "--draft", str(drafting), "--json"]))
        self.assertEqual(preview["planned_calls"], 0)
        self.assertEqual(preview["max_calls"], 0)
        self.assertIsNone(preview["max_usd"])
        approval = self.root / "approval.toml"
        approval.write_text(f'version=1\napproved_by="Fixture"\napproved_job_sha256="{preview["job_sha256"]}"\n', "utf-8")
        args = ["blueprint", str(recipe), "--draft", str(drafting), "--approval", str(approval), "--json"]
        outcome = json.loads(both(args, code=1))
        self.assertEqual(outcome["candidates"], 0)
        self.assertTrue(Path(outcome["manifest"]).is_file())
        template = str(self.root / "manual.csv")
        self.assertIn("starter rows", both(["manual", "template", str(example), template]))
        self.assertIn("0 observations", both(["manual", "import", str(example), template]))
        self.assertIn("24 cells", both(["validate", str(example), "--runs", "3"]))
        both(["validate", str(example), "--unknown-option"], code=2)
        study, directory = unpack_campaign("interrupted", self.root / "saved")
        for locator in (study, directory):
            both(["export", str(locator), str(self.root / "cells.csv")])
            for name in ("cells.csv", "cells.sources.csv"):
                self.assertEqual((self.root / name).read_bytes(), (study.parent / "expected" / name).read_bytes())
        resume(study, fake_transport, silent)
        for locator in (study, directory):
            self.assertIn("1 unknown outcome", both(["resume", str(locator)], code=1))
