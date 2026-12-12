"""Check the published TOML tables against the allowlists used by load_study."""

from collections import defaultdict
from contextlib import ExitStack
import re
from unittest.mock import Mock, patch

from vectorprobe.accounting import model_prices
from vectorprobe.configuration import gui, queries, schema, search_locations, settings, study
from vectorprobe.planning.planner import compile_plan
from tests.support import BASE, EXAMPLE, ROW, StudyCase
from tests.support.openrouter import deepseek_listing


REFERENCE = EXAMPLE.parents[1] / "docs" / "study-reference.md"


def documented_tables(markdown):
    tables = {}
    headings = set()
    for line in markdown.splitlines():
        if line.startswith("#"):
            headings = set()
            if line == "### File root":
                headings.add("study file")
            elif line.startswith("### "):
                for template in re.findall(r"`(\[+[^`]+\]+)`", line):
                    for provider in settings.ENDPOINTS:
                        if "<direct>" in template and provider == "openrouter":
                            continue
                        headings.add(template.replace("<direct>", provider).replace("<provider>", provider))
            for heading in headings:
                tables.setdefault(heading, set())
        elif match := re.match(r"\| `([^`]+)` \|", line):
            for heading in headings:
                tables[heading].add(match[1])
    return tables


def loader_table(context, keys, models, surfaces):
    if context == "study file":
        return context, keys
    if context.startswith("search_locations."):
        return "[search_locations.<name>]", keys
    if context == "gui.surface_settings":
        return "[gui.surface_settings]", {'"<surface>"' if key in surfaces else key for key in keys}
    if context.startswith("gui.surface_settings."):
        return '[gui.surface_settings."<surface>"]', keys
    if row := re.fullmatch(r"(queries\.\w+)\[\d+\]", context):
        return f"[[{row[1]}]]", keys
    if ".model_settings" in context:
        provider = context.split(".")[1]
        parent = f"providers.{provider}.model_settings"
        model = models[provider]
        if context == parent:
            keys = {'"<model>"' if name == model else name for name in keys}
        else:
            context = context.replace(f"{parent}.{model}", f'{parent}."<model>"', 1)
    return f"[{context}]", keys


class StudyReferenceTests(StudyCase):
    def test_reference_covers_every_loader_table_and_key(self):
        # Exercise both query sources and the optional direct-price validation branch.
        (self.root / "questions.txt").touch()
        spec = ['''schema_version = 1
[study]
id = "reference"
languages = ["en"]
[search_locations.sample]
country = "CO"
[gui]
surfaces = ["browser"]
[gui.surface_settings.browser]
web_search = [true]
[output]
directory = "results"
[[queries.inline]]
id = "leaves"
text = "When do leaves emerge?"
language = "en"
[[queries.files]]
id = "season"
path = "questions.txt"
language = "en"
''']
        for provider in settings.ENDPOINTS:
            model = "example/model.1" if provider == "openrouter" else "model.1"
            spec.extend([f"[providers.{provider}]", f'models = ["{model}"]'])
            for arm in ("on", "off"):
                spec.append(f'[providers.{provider}.model_settings."{model}".reasoning_{arm}]')
            if provider != "openrouter":
                spec.extend([f'[providers.{provider}.model_settings."{model}".price]',
                             "date = 2026-01-01", 'source = "Published tariff"', 'input_per_million = "1"'])

        validate_table = Mock(wraps=schema.table)
        with ExitStack() as patches:
            for module in (study, gui, queries, settings, model_prices, search_locations):
                patches.enter_context(patch.object(module, "table", validate_table))
            loaded = self.study("\n".join(spec))

        models = {target.provider: target.model for target in loaded.targets}
        allowed = defaultdict(set)
        for call in validate_table.call_args_list:
            _, context, keys = call.args
            heading, fields = loader_table(context, keys, models, loaded.gui.surfaces)
            allowed[heading].update(fields)

        documented = documented_tables(REFERENCE.read_text(encoding="utf-8"))
        self.assertSetEqual(set(documented), set(allowed))
        for heading, fields in allowed.items():
            with self.subTest(table=heading):
                self.assertEqual(documented[heading], fields)

    def test_one_file_example_plans_both_efforts(self):
        markdown = REFERENCE.read_text(encoding="utf-8").split("## One study, one file\n")[1]
        excerpt = re.search(r"^```toml\n(.*?)^```$", markdown, re.MULTILINE | re.DOTALL)[1]
        deepseek_listing(self.path)
        plan = compile_plan(self.study(BASE.split("[providers.")[0] + ROW + excerpt))
        self.assertEqual(len(plan.cells), 8)
        for cell in plan.cells:
            self.assertEqual(cell.admission.capability, "supported")
            requested = cell.request["reasoning"]
            on = cell.admission.coordinate.reasoning_requested
            self.assertEqual(requested["requested"], "on" if on else "off")
            self.assertEqual(list(requested["controls"].values()), ["high" if on else "none"])

    def test_annotated_example_plans_the_documented_comparison(self):
        markdown = REFERENCE.read_text(encoding="utf-8")
        blocks = re.findall(r"^```toml\n(.*?)^```$", markdown, flags=re.MULTILINE | re.DOTALL)
        plan = compile_plan(self.study(blocks[-1]))
        self.assertEqual(plan.study.transport, "fake")
        self.assertEqual(len(plan.cells), 48)
        for cell in plan.cells:
            coordinate = cell.admission.coordinate
            beam_off = coordinate.provider == "openrouter" and not coordinate.reasoning_requested
            self.assertEqual(cell.admission.capability, "unsupported" if beam_off else "supported")
