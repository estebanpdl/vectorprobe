from dataclasses import replace

from vectorprobe.planning.planner import compare_cells, compile_plan, digest, research_digest
from vectorprobe.configuration.schema import StudyError
from tests.support import BASE, EXAMPLE, ROW, SECOND, StudyCase


def admissions(plan):
    return tuple(c.admission for c in plan.cells)


class PlannerTests(StudyCase):
    def test_implementation_label_is_provenance(self):
        cell = compile_plan(self.study()).cells[0]
        original = cell.admission.request_digest
        self.assertEqual(research_digest(cell.request | {"adapter": "new-implementation"}), original)
        self.assertNotEqual(research_digest(cell.request | {"prompt": "New request"}), original)

    def test_example_growth_preserves_old_ids(self):
        sample = EXAMPLE.read_text("utf-8")
        two = compile_plan(self.study(sample))
        three = compile_plan(self.study(sample, runs=3))
        self.assertEqual((len(two.cells), len(three.cells)), (16, 24))
        self.assertEqual(two.run_id, three.run_id)
        prior = admissions(two)
        view = compare_cells(prior, admissions(three))
        self.assertEqual((view.matched, view.kept, len(view.added)), (16, 0, 8))
        self.assertEqual(view.union[:16], prior)
        self.assertTrue(all(a.coordinate.repetition_index == 3 for a in view.added))
        self.assertEqual(len({a.job_id for a in view.union}), 24)
        self.assertTrue(all(len(a.job_id) == 64 for a in view.union))

    def test_shorter_proposal_plus_new_query_keeps_third_repetition(self):
        old = admissions(compile_plan(self.study(runs=3)))
        new = admissions(compile_plan(self.study(BASE + ROW + SECOND, runs=2)))
        compared = compare_cells(old, new)
        self.assertEqual((compared.matched, compared.kept, len(compared.added)), (2, 1, 2))
        self.assertEqual(compared.union, old + new[2:])
        self.assertEqual(compared.union[2].coordinate.repetition_index, 3)

    def test_omission_adhoc_and_model_additions(self):
        original = admissions(compile_plan(self.study(BASE + ROW + SECOND, runs=2)))
        adhoc = admissions(compile_plan(self.study(query=" extra ", language="es")))
        comparison = compare_cells(original, adhoc)
        self.assertEqual((comparison.matched, comparison.kept, comparison.added), (0, 4, adhoc))
        self.assertEqual(compare_cells(original, []).union, original)
        models = BASE.replace('["gpt-6-luna"]', '["gpt-6-luna","model-b"]') + ROW + SECOND
        comparison = compare_cells(original, admissions(compile_plan(self.study(models, runs=2))))
        self.assertEqual((comparison.matched, comparison.kept, len(comparison.added)), (4, 0, 4))
        self.assertTrue(all(a.coordinate.requested_model == "model-b" for a in comparison.added))

    def test_conflicts_refuse_whole_proposal(self):
        old = admissions(compile_plan(self.study()))
        for config in (BASE + ROW + 'narrative="new"\n', BASE + ROW + 'variant="changed"\n',
                       BASE + ROW + 'tags=["new"]\n', BASE + ROW.replace('= "en"', '= "es"'),
                       BASE + ROW.replace("leaves", "buds"), BASE + ROW + "[defaults.generation]\nmax_output_tokens=45",
                       BASE.replace("languages =", 'system_prompt="Guide"\nlanguages =') + ROW):
            new = admissions(compile_plan(self.study(config + SECOND)))
            with self.subTest(config=config), self.assertRaisesRegex(StudyError, "overlapping"):
                compare_cells(old, reversed(new))
        different_disposition = replace(old[0], capability="unverified")
        with self.assertRaisesRegex(StudyError, "overlapping"):
            compare_cells((different_disposition,), old)
        self.assertEqual(len(old), 1)

    def test_non_executable_cells_also_compare(self):
        config = BASE + '[providers.openai.model_settings."gpt-6-luna"]\nskip=true\n' + ROW
        old = admissions(compile_plan(self.study(config)))
        self.assertEqual(old[0].capability, "skipped")
        with self.assertRaisesRegex(StudyError, "overlapping"):
            compare_cells(old, admissions(compile_plan(self.study(config.replace("leaves", "buds")))))

    def test_key_and_unrelated_policy(self):
        old = compile_plan(self.study())
        other = compile_plan(self.study(BASE + ROW + '[run]\nkey="independent"'))
        self.assertNotEqual(old.run_id, other.run_id)
        self.assertNotEqual(old.cells[0].admission.job_id, other.cells[0].admission.job_id)
        altered = (BASE.replace("observations", "elsewhere") + ROW
                   + '[operations]\nmax_in_flight=1\n[budget]\nmax_usd="10"\n[providers.openai.limits]\nrequests_per_minute=2')
        self.assertEqual(admissions(old), admissions(compile_plan(self.study(altered))))
        with self.assertRaisesRegex(StudyError, "different campaigns"):
            compare_cells(admissions(old), admissions(other))

    def test_search_options_only_change_on_coordinate(self):
        paired = BASE + ROW + "[run]\nweb_search=[false,true]\n"
        old = admissions(compile_plan(self.study(paired)))
        new = admissions(compile_plan(self.study(paired + '[providers.openai.search]\nsearch_context_size="low"')))
        self.assertEqual(old[0], new[0])
        self.assertNotEqual(old[1].request_digest, new[1].request_digest)

    def test_identity_encoding_and_request_selectors(self):
        self.assertEqual(digest("test", {"a": 4, "b": 2}), digest("test", {"b": 2, "a": 4}))
        self.assertNotEqual(digest("test", "café"), digest("test", "cafe\u0301"))
        self.assertNotEqual(digest("test", ["a", "b"]), digest("test", ["b", "a"]))
        with self.assertRaises(ValueError):
            digest("test", float("nan"))
        base = self.study()
        original = compile_plan(base).cells[0].admission
        target = base.targets[0]
        for patch in ({"endpoint": "https://api.openai.com/v2/responses"}, {"api_version": "v2"},
                      {"region": "example-region"}, {"route": "upstream-a"}):
            adjusted = replace(base, targets=(replace(target, **patch),))
            with self.assertRaisesRegex(StudyError, "direct mapping"):
                compile_plan(adjusted)
            skipped = replace(adjusted, targets=(replace(adjusted.targets[0], skip=({},)),))
            self.assertNotEqual(original.request_digest, compile_plan(skipped).cells[0].admission.request_digest)
