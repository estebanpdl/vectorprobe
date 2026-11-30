from collections import deque
from email.parser import BytesParser
from importlib import import_module, metadata
from importlib.util import find_spec
from pathlib import Path
import platform
import sys
from tempfile import TemporaryDirectory
import tomllib
from unittest import TestCase, skipUnless
from zipfile import ZipFile

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

from tests.support import ROOT
from tests.support.packaging import build_wheel, copy_project_source

SDK_MODULES = {"openai": "openai", "anthropic": "anthropic", "google-genai": "google.genai",
               "xai-sdk": "xai_sdk", "mistralai": "mistralai.client", "openrouter": "openrouter"}


def locked_versions(path):
    return dict(line.split("==") for line in path.read_text("utf-8").splitlines()
                if line and not line.startswith("#"))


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
                core = {Requirement(r) for r in project["project"]["dependencies"]}
                app = {Requirement(f'{raw}; extra == "app"') for raw in project["project"]["optional-dependencies"]["app"]}
                self.assertEqual(requirements, core | app)
                self.assertTrue(SDK_MODULES.keys() <= {r.name for r in requirements})
                console = archive.read(name.replace("METADATA", "entry_points.txt")).decode()
                self.assertIn("vectorprobe = vectorprobe.cli:main", console)
                self.assertIn("vectorprobe/providers/worker.py", archive.namelist())
                for file in (ROOT / "src/vectorprobe/app").rglob("*"):
                    if file.is_file() and "__pycache__" not in file.parts:
                        relative = file.relative_to(ROOT / "src").as_posix()
                        self.assertEqual(archive.read(relative), file.read_bytes(), relative)
                for catalog in (ROOT / "src/vectorprobe/resources").rglob("*.json"):
                    relative = catalog.relative_to(ROOT / "src").as_posix()
                    self.assertEqual(archive.read(relative), catalog.read_bytes(), relative)

    @skipUnless(sys.platform == "win32" and sys.version_info[:2] == (3, 14) and platform.machine() == "AMD64",
                "lock qualifies Windows x64 on CPython 3.14")
    def test_installed_build_runtime_and_extra_dependencies_match_lock(self):
        project = tomllib.loads((ROOT / "pyproject.toml").read_text("utf-8"))
        pins = locked_versions(ROOT / "requirements.lock")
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
        if find_spec("streamlit") is not None:
            app_pins = locked_versions(ROOT / "app/requirements.lock")
            for raw in project["project"]["optional-dependencies"]["app"]:
                req = Requirement(raw)
                self.assertIn(app_pins[canonicalize_name(req.name)], req.specifier)
            for name, version in app_pins.items():
                self.assertEqual(metadata.version(name), version, name)
