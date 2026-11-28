from collections import deque
from email.parser import BytesParser
from importlib import import_module, metadata
import os
from pathlib import Path
import platform
from shutil import copy2, copytree, ignore_patterns
import subprocess
import sys
from tempfile import TemporaryDirectory
import tomllib
from unittest import TestCase, skipUnless
from zipfile import ZipFile

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

from tests.network_guard import sitecustomize

ROOT = Path(__file__).resolve().parents[1]
SDK_MODULES = {"openai": "openai", "anthropic": "anthropic", "google-genai": "google.genai",
               "xai-sdk": "xai_sdk", "mistralai": "mistralai.client", "openrouter": "openrouter"}


def copy_project_source(source: Path) -> None:
    copytree(ROOT / "src", source / "src", ignore=ignore_patterns("__pycache__", "*.egg-info"))
    copy2(ROOT / "pyproject.toml", source)


def build_wheel(source: Path, destination: Path) -> Path:
    env = dict(os.environ, PYTHONPATH=str(Path(sitecustomize.__file__).parent),
               PIP_DISABLE_PIP_VERSION_CHECK="1", PIP_NO_INDEX="1", PIP_CONFIG_FILE=os.devnull)
    command = [sys.executable, "-m", "pip", "wheel", "--no-index", "--no-cache-dir", "--no-deps",
               "--no-build-isolation", "--wheel-dir", str(destination), str(source)]
    result = subprocess.run(command, env=env, capture_output=True, text=True, check=False)
    if result.returncode:
        raise AssertionError(result.stderr)
    wheel, = destination.glob("*.whl")
    return wheel


class PackagingTests(TestCase):
    def test_wheel_declares_runtime_dependencies_and_console(self):
        project = tomllib.loads((ROOT / "pyproject.toml").read_text("utf-8"))
        with TemporaryDirectory() as dest:
            source = Path(dest) / "source"
            copy_project_source(source)
            with ZipFile(build_wheel(source, Path(dest))) as archive:
                name, = (p for p in archive.namelist() if p.endswith(".dist-info/METADATA"))
                wheel_metadata = BytesParser().parsebytes(archive.read(name))
                requirements = {Requirement(r) for r in wheel_metadata.get_all("Requires-Dist", [])}
                core = {r for r in requirements if r.marker is None}
                self.assertEqual(core, {Requirement(r) for r in project["project"]["dependencies"]})
                app = {Requirement(f'{raw}; extra == "app"') for raw in project["project"]["optional-dependencies"]["app"]}
                self.assertEqual(requirements - core, app)
                self.assertTrue(SDK_MODULES.keys() <= {r.name for r in requirements})
                console = archive.read(name.replace("METADATA", "entry_points.txt")).decode()
                self.assertIn("vectorprobe = vectorprobe.cli:main", console)
                self.assertIn("vectorprobe/providers/worker.py", archive.namelist())
                for file in (ROOT / "src/vectorprobe/app").rglob("*"):
                    if file.is_file() and "__pycache__" not in file.parts:
                        relative = file.relative_to(ROOT / "src").as_posix()
                        self.assertEqual(archive.read(relative), file.read_bytes(), relative)
                self.assertEqual(archive.read("vectorprobe/prices.json"), (ROOT / "src/vectorprobe/prices.json").read_bytes())
                for gateway in ("vectorprobe/openrouter-models.json", "vectorprobe/openrouter-model-aliases.json"):
                    self.assertEqual(archive.read(gateway), (ROOT / "src" / gateway).read_bytes())
                previous_catalog = "vectorprobe/prices-2026-11-26.2.json"
                self.assertEqual(archive.read(previous_catalog), (ROOT / "src" / previous_catalog).read_bytes())

    @skipUnless(sys.platform == "win32" and sys.version_info[:2] == (3, 14) and platform.machine() == "AMD64",
                "lock qualifies Windows x64 on CPython 3.14")
    def test_installed_build_runtime_and_extra_dependencies_match_lock(self):
        project = tomllib.loads((ROOT / "pyproject.toml").read_text("utf-8"))
        pins = dict(line.split("==") for line in (ROOT / "requirements.lock").read_text("utf-8").splitlines()
                    if line and not line.startswith("#"))
        requirements = project["project"]["dependencies"] + project["build-system"]["requires"]
        queue = deque(Requirement(raw) for raw in requirements)
        visited = set()
        while queue:
            req = queue.popleft()
            name = canonicalize_name(req.name)
            self.assertIn(name, pins)
            installed = metadata.distribution(name)
            self.assertEqual(installed.version, pins[name], name)
            self.assertTrue(req.specifier.contains(pins[name], prereleases=True), str(req))
            for extra in {""} | req.extras:
                if (name, extra) in visited:
                    continue
                visited.add((name, extra))
                for raw in installed.requires or ():
                    dep = Requirement(raw)
                    if dep.marker is None or dep.marker.evaluate({"extra": extra}):
                        queue.append(dep)
        self.assertEqual({name for name, _ in visited}, set(pins))
        for module in SDK_MODULES.values():
            self.assertIsNotNone(import_module(module))
