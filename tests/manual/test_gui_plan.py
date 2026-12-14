from contextlib import redirect_stdout
import csv
from io import StringIO

from tests.support import BASE, ROW, SECOND
from vectorprobe.cli import main
from vectorprobe.configuration.schema import StudyError
from vectorprobe.manual.publication import import_observations
from vectorprobe.manual.tabular import MAX_ROWS, read_table
from vectorprobe.planning.planner import compile_plan
from .support import ManualCase


PLAN = """
[run]
repetitions = 2
[gui]
surfaces = ["z-web", "always.search", "reader"]
web_search = [false, true]
reasoning = [true, false]
[gui.surface_settings."always.search"]
web_search = [true]
[gui.surface_settings.reader]
web_search = []
reasoning = []
"""


class GuiPlanTests(ManualCase):
    def template(self, suffix, count):
        path = self.root / ("planned" + suffix)
        expected = "1 starter row" if count == 1 else f"{count} starter rows"
        self.assertIn(expected, self.cli("template", path))
        errors = []
        rows = [row for _, row in read_table(suffix, path.read_bytes(), errors)]
        self.assertEqual(errors, [])
        self.assertEqual(len(rows), count)
        return path, rows

    def test_surface_first_templates_and_untouched_import(self):
        self.write(BASE + ROW + SECOND + PLAN)
        expected = [
            (surface, query, str(rep), search, reasoning)
            for surface, arms in (
                ("z-web", [("off", "on"), ("off", "off"), ("on", "on"), ("on", "off")]),
                ("always.search", [("on", "on"), ("on", "off")]),
                ("reader", [("", "")]),
            )
            for query in ("q1", "q2") for rep in (1, 2) for search, reasoning in arms
        ]
        for suffix in (".csv", ".xlsx"):
            with self.subTest(suffix=suffix):
                path, rows = self.template(suffix, 28)
                fields = ("surface", "query_id", "repetition", "planned_search", "planned_reasoning")
                self.assertEqual([tuple(row[k] for k in fields) for row in rows], expected)
                self.assertTrue(all((row["model_label"], row["ui_search_shown"], row["ui_reasoning_shown"])
                                    == ("", "", "") for row in rows))
                self.assertEqual(rows[0]["instructions"].splitlines()[0], "28 planned rows.")
                self.assertIn("Record the display in ui_search_shown and ui_reasoning_shown", rows[0]["instructions"])
                self.assertIn("0 observations", self.cli("import", path))
                self.assertFalse(list(self.root.rglob("journal.sqlite")))

    def test_partially_filled_sheet_validates_only_observations_that_were_started(self):
        self.write(BASE + ROW + SECOND + PLAN)
        for suffix in (".csv", ".xlsx"):
            with self.subTest(suffix=suffix):
                _, rows = self.template(suffix, 28)
                rows[3].update(ui_search_shown="off")
                self.assertIn("row 5, verbatim_paste_attested", self.cli("import", self.save(rows, suffix), code=2))
                rows[3].update(model_label="Visible model", new_chat="on", verbatim_paste_attested="yes",
                               observed_at=self.row["observed_at"], observer="obs-A", observer_outcome="refusal")
                result = import_observations(self.path, self.save(rows, suffix))
                revision, = result.revisions
                self.assertEqual((revision.source_row, revision.record["model_label"]), (5, "Visible model"))
                self.assertEqual(result.plan_warnings, ())

        self.write(BASE + ROW)
        incomplete = dict(self.rows[0], surface="browser")
        self.assertIn("row 2, verbatim_paste_attested", self.cli("import", self.save([incomplete]), code=2))

    def test_gui_defaults_and_alias_are_independent_of_dispatch_conditions(self):
        config = BASE + ROW + '\n[run]\nrepetitions=3\nweb_search=[false,true]\nreasoning=[true]\n'
        original = compile_plan(self.study(config))
        gui = '\n[gui]\nmodels=["search page"]\n'
        with self.assertLogs("vectorprobe.configuration.gui", "WARNING") as warnings:
            plan = compile_plan(self.study(config + gui))
            _, rows = self.template(".csv", 3)
        self.assertIn("browser surfaces", warnings.output[0])
        self.assertEqual([c.admission.coordinate for c in plan.cells], [c.admission.coordinate for c in original.cells])
        self.assertTrue(all((r["surface"], r["model_label"], r["ui_search_shown"], r["ui_reasoning_shown"])
                            == ("search page", "", "", "") for r in rows))
        canonical = gui.replace("models", "surfaces")
        self.assertEqual(self.study(BASE + ROW + canonical).gui.repetitions, 1)
        self.assertEqual(self.study(config + canonical, runs=7).gui.repetitions, 3)
        self.assertEqual(self.study(config + canonical + "repetitions=2").gui.repetitions, 2)

    def test_invalid_gui_is_rejected_by_the_study_loader(self):
        valid = 'surfaces=["browser"]\n'
        cases = (
            ("", "gui.surfaces"),
            ('surfaces="browser"', "gui.surfaces"),
            ("surfaces=[]", "gui.surfaces"),
            ('surfaces=["  "]', "gui.surfaces"),
            ('surfaces=["browser","browser"]', "gui.surfaces"),
            ('surfaces=["browser "]', "gui.surfaces"),
            (valid + 'models=["browser"]', "only one"),
            (valid + "runs=2", "unknown key"),
            (valid + "repetitions=true", "gui.repetitions"),
            (valid + "repetitions=0", "gui.repetitions"),
            (valid + 'web_search=["on"]', "gui.web_search"),
            (valid + "reasoning=[true,true]", "gui.reasoning"),
            (valid + "reasoning=true", "gui.reasoning"),
            (valid + '[gui.surface_settings.other]\nreasoning=[]', "gui.surface_settings: unknown key"),
            (valid + '[gui.surface_settings.browser]\nsearch=[]', "gui.surface_settings.browser: unknown"),
            (valid + '[gui.surface_settings.browser]\nweb_search=[1]', "gui.surface_settings.browser.web_search"),
        )
        for options, message in cases:
            with self.subTest(options=options), self.assertRaises(StudyError) as failure:
                self.study(BASE + ROW + "\n[gui]\n" + options)
            self.assertIn(message, str(failure.exception))

    def test_hidden_controls_keep_all_instructed_arms_at_one_repetition(self):
        self.write(BASE + ROW + '\n[gui]\nsurfaces=["example-web"]\nweb_search=[false,true]\nreasoning=[true,false]\n')
        _, rows = self.template(".csv", 4)
        observations = [row | self.row | {"ui_search_shown": "unknown", "ui_reasoning_shown": ""} for row in rows]
        result = import_observations(self.path, self.save(observations))
        self.assertEqual(result.plan_warnings, ())
        self.assertEqual(len({rev.observation_id for rev in result.revisions}), 4)
        arms = {(r.record["planned_search"], r.record["planned_reasoning"]) for r in result.revisions}
        self.assertEqual(arms, {("off", "on"), ("off", "off"), ("on", "on"), ("on", "off")})
        self.assertTrue(all((r.record["repetition"], r.record["ui_search_shown"], r.record["ui_reasoning_shown"])
                            == (1, "unknown", "unknown") for r in result.revisions))
        self.assertTrue(import_observations(self.path, self.save(observations[::-1])).replay)

    def test_automatic_search_keeps_both_instructions_across_imports(self):
        self.write(BASE + ROW + '\n[gui]\nsurfaces=["example-web"]\nweb_search=[false,true]\n')
        _, rows = self.template(".xlsx", 2)
        results = [import_observations(self.path, self.save([row | self.row], ".xlsx")) for row in rows]
        self.assertNotEqual(results[0].directory, results[1].directory)
        for result, planned in zip(results, ("off", "on"), strict=True):
            self.assertFalse(result.replay)
            self.assertEqual(result.plan_warnings, ())
            record = result.revisions[0].record
            self.assertEqual((record["ui_search_shown"], record["repetition"]), ("on", 1))
            self.assertEqual(record.get("planned_search"), planned)

    def test_plan_deviations_warn_and_replay_against_current_input_rows(self):
        self.write(BASE + ROW + SECOND + PLAN)
        changed = dict(self.row, surface="always.search", repetition="3", planned_search="off",
                       ui_search_shown="unknown", ui_reasoning_shown="on")
        absent_control = dict(self.row, surface="reader", planned_search="on", ui_search_shown="off")
        extra = dict(self.row, surface="other")
        path = self.save([changed, absent_control, extra])
        out = StringIO()
        with redirect_stdout(out):
            self.assertEqual(main(["manual", "import", str(self.path), str(path)]), 0)
        for number, field in ((2, "repetition"), (2, "planned_search"), (2, "planned_reasoning"),
                              (3, "planned_search"), (4, "surface")):
            self.assertIn(f"row {number}, {field}:", out.getvalue())
        self.assertEqual(out.getvalue().count("not in [gui]"), 5)
        result = import_observations(self.path, self.save([extra, changed, absent_control]))
        self.assertTrue(result.replay)
        self.assertIn("row 2, surface: 'other' not in [gui]", result.plan_warnings)
        self.assertEqual(result.revisions[0].record["planned_search"], "off")
        self.assertEqual(result.revisions[0].record["ui_search_shown"], "unknown")
        self.assertEqual(result.revisions[0].record["repetition"], 3)

    def test_omitted_control_accepts_the_display_and_explicit_absence_accepts_unknown(self):
        self.write(BASE + ROW + '\n[gui]\nsurfaces=["example-web"]\nreasoning=[]\n')
        result = import_observations(self.path, self.save([self.row]))
        self.assertEqual(result.plan_warnings, ())
        self.assertEqual(result.revisions[0].record["ui_reasoning_shown"], "unknown")

    def test_invalid_instructions_are_diagnosed_independently_of_display(self):
        self.write(BASE + ROW + PLAN)
        row = dict(self.row, planned_search="unknown", planned_reasoning="true", ui_search_shown="unknown")
        error = self.cli("import", self.save([row]), code=2)
        for field in ("planned_search", "planned_reasoning"):
            self.assertIn(f"row 2, {field}: expected on, off or a blank instruction", error)

    def test_legacy_sheet_replays_without_inferring_instructions(self):
        self.write(BASE + ROW)
        path, [starter] = self.template(".csv", 1)
        self.assertNotIn("planned_search", starter)
        self.assertNotIn("planned_reasoning", starter)
        self.write(BASE + ROW + '\n[gui]\nsurfaces=["example-web"]\nweb_search=[false,true]\n')
        old_starter = dict(starter, surface="example-web", repetition="1", ui_search_shown="off")
        with path.open("w", encoding="utf-8", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=starter)
            writer.writeheader()
            writer.writerows([old_starter, self.row])
        result = import_observations(self.path, path)
        self.assertEqual(result.plan_warnings, ("row 3, planned_search: '' not in [gui]",))
        revision, = result.revisions
        self.assertEqual(revision.source_row, 3)
        self.assertEqual(revision.record["ui_search_shown"], "on")
        self.assertIsNone(revision.record.get("planned_search"))
        replay = import_observations(self.path, self.save([dict(self.row, planned_search="", planned_reasoning="")]))
        self.assertTrue(replay.replay)
        self.assertEqual(replay.revisions[0].revision_id, revision.revision_id)
        amended = dict(self.row, planned_search="off", supersedes=revision.revision_id)
        correction = import_observations(self.path, self.save([amended]))
        self.assertEqual(correction.plan_warnings, ())
        current, = correction.revisions
        self.assertEqual(current.observation_id, revision.observation_id)
        self.assertEqual((current.record["planned_search"], current.record["ui_search_shown"]), ("off", "on"))

    def test_stale_prompt_still_fails_and_large_plan_preserves_the_workbook(self):
        self.write(BASE + ROW + PLAN)
        path, _ = self.template(".csv", 14)
        self.write((BASE + ROW + PLAN).replace("emerge?", "emerge? "))
        self.assertIn("row 2, prompt_text: whitespace-only", self.cli("import", path, code=2))
        self.write(BASE + ROW + f'\n[gui]\nsurfaces=["browser"]\nrepetitions={MAX_ROWS}\n')
        target = self.root / "saved.xlsx"
        target.write_bytes(b"previous workbook")
        self.assertIn("use CSV", self.cli("template", target, code=2))
        self.assertEqual(target.read_bytes(), b"previous workbook")
