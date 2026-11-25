from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from vectorprobe.study import load_study

EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "study.toml"
BASE = """schema_version = 1
[study]
id = "canopy"
languages = ["en", "es"]
[output]
directory = "observations"
[providers.openai]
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

    def write(self, data=BASE + ROW):
        self.path.write_text(data, encoding="utf-8")
        return self.path

    def study(self, data=BASE + ROW, **flags):
        return load_study(self.write(data), **flags)
