from contextlib import contextmanager
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from tests import ROOT
from vectorprobe.configuration.study import load_study

FIXTURE_ROOT = ROOT / "tests" / "fixtures"
EXAMPLE = ROOT / "examples" / "study.toml"
PROVIDER_KEY_VARIABLES = ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY",
                          "XAI_API_KEY", "MISTRAL_API_KEY", "OPENROUTER_API_KEY")


@contextmanager
def forbid_provider_key_reads():
    env_type = type(os.environ)
    original = env_type.__getitem__
    reads = []

    def guarded(env, name):
        if name.upper() in PROVIDER_KEY_VARIABLES:
            reads.append(name)
            raise AssertionError(f"Attempted to read {name}")
        return original(env, name)

    with patch.object(env_type, "__getitem__", guarded):
        yield
    if reads:
        raise AssertionError(f"Provider environment lookups: {reads}")


STUDY_HEADER = """schema_version = 1
[study]
id = "canopy"
languages = ["en", "es"]
[output]
directory = "observations"
"""
BASE = STUDY_HEADER + """[providers.openai]
models = ["gpt-6-luna"]
"""
ROW = """
[[queries.inline]]
id = "q1"
text = "Where do leaves emerge?"
language = "en"
"""
SECOND = """
[[queries.inline]]
id = "q2"
text = "¿Dónde brotan?"
language = "es"
"""


class StudyCase(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root / "study.toml"
        # A refresh or receipt in one study must never change a later test's predictions.
        home = Path(self.enterContext(TemporaryDirectory())) / "private"
        self.addCleanup(os.environ.__setitem__, "VECTORPROBE_HOME", os.environ["VECTORPROBE_HOME"])
        os.environ["VECTORPROBE_HOME"] = str(home)

    def write(self, data=BASE + ROW):
        self.path.write_text(data, encoding="utf-8")
        return self.path

    def study(self, data=BASE + ROW, **flags):
        return load_study(self.write(data), **flags)
