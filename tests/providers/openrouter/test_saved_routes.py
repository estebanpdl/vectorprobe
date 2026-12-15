"""Repetitions of admitted OpenRouter requests when no listing survives."""

import json
from itertools import product
from unittest.mock import patch

from tests.support import ROW, SECOND, STUDY_HEADER, StudyCase
from tests.support.campaigns import silent
from tests.support.openrouter import MODEL, endpoint
from vectorprobe.configuration.schema import StudyError
from vectorprobe.execution.adapter import fake_transport
from vectorprobe.execution.campaign import preview, read_campaign
from vectorprobe.execution.journal import connect
from vectorprobe.execution.runner import publish
from vectorprobe.planning.planner import compile_plan
from vectorprobe.providers.openrouter.catalog import RouteError, sidecar


class SavedRouteTests(StudyCase):
    def plan(self, rows=ROW, *, route="other/", fallback=True, repetitions=1, search=(False,), skip=False):
        pin = f'route="{route}"\n' if route else ""
        exclusion = "skip=[{web_search=true}]\n" if skip else ""
        config = (STUDY_HEADER + rows + f'[providers.openrouter]\nmodels=["{MODEL}"]\n'
                  f'allow_fallbacks={str(fallback).lower()}\n'
                  f'[providers.openrouter.model_settings."{MODEL}"]\n{pin}{exclusion}'
                  f'[run]\nrepetitions={repetitions}\nweb_search={json.dumps(search)}\n')
        return compile_plan(self.study(config))

    def write_listing(self, alternate="example/earlier", day=1):
        listing = dict(input=["text"], output=["text"], source=f"https://example.test/listings/{day}",
                       endpoints=[endpoint("other/fast", "Example"), endpoint(alternate, "Alternate")])
        snapshot = dict(format=1, retrieved_at=f"2026-01-0{day}T00:00:00Z", models={MODEL: listing})
        path = sidecar(self.path)
        path.write_text(json.dumps(snapshot), encoding="utf-8")
        return path

    def admit(self, rows=ROW, *, route="other/", fallback=True, alternate="example/earlier", day=1,
              search=(False,), skip=False):
        path = self.write_listing(alternate, day)
        plan = self.plan(rows, route=route, fallback=fallback, search=search, skip=skip)
        for cell in plan.cells:
            self.assertEqual(cell.request.pop("gateway_catalog")["origin"], "sidecar")
            self.assertEqual(cell.request["route"], "other/fast" if route in (None, "other/") else route)
        with patch("vectorprobe.execution.campaign.EXPORT_SCHEMA_VERSION", 11):
            publish(plan, fake_transport, silent)
        path.unlink()
        return plan.cells[0]

    def saved(self, first):
        directory = self.path.parent / "observations" / first.admission.run_id
        with connect(directory, readonly=True) as db:
            return [job.cell for job in read_campaign(db).jobs.values()]

    def test_missing_listing_matrix(self):
        cases = product(("other/fast", "other/", None), (False, True), ("none", "admitted", "new"), (1, 2))
        for index, (pin, fallback, skip, queries) in enumerate(cases):
            with self.subTest(pin=pin, fallback=fallback, skip=skip, queries=queries):
                self.path = self.root / str(index) / "study.toml"
                self.path.parent.mkdir()
                initial = (False, True) if skip == "admitted" else (False,)
                first = self.admit(route=pin, fallback=fallback, alternate="spare/early",
                                   search=initial, skip=skip == "admitted")
                if queries == 2:
                    # Only the unrelated query saw the second matching tag.
                    self.admit(SECOND, route="other/fast" if fallback else "other/slow",
                               fallback=fallback, alternate="other/slow", day=2)
                self.assertFalse(sidecar(self.path).exists())
                original = self.saved(first)
                self.assertEqual(original[0], first)
                self.assertEqual(len(original), queries + (skip == "admitted"))
                self.assertEqual("gateway_pool" in first.request, fallback)
                if queries == 2:
                    other = original[-1].request
                    tags = [row["tag"] for row in other.get("gateway_pool", [other["gateway_endpoint"]])]
                    self.assertIn("other/slow", tags)
                searches = (False,) if skip == "none" else (False, True)
                plan = self.plan(route=pin, fallback=fallback, repetitions=2, search=searches, skip=skip != "none")
                self.check_extension(plan, original, searches, skip)

    def check_extension(self, plan, original, searches, skip):
        view = preview(plan)
        retained = 2 if skip == "admitted" else 1
        self.assertEqual(view.comparison.matched, retained)
        self.assertEqual(view.comparison.kept, len(original) - retained)
        self.assertEqual(list(plan.cells[:retained]), original[:retained])
        self.assertEqual(view.additions, list(plan.cells[retained:]))
        expected = [("q1", rep, search) for rep in (1, 2) for search in searches]
        coords = [cell.admission.coordinate for cell in plan.cells]
        self.assertEqual([(c.query_id, c.repetition_index, c.search_requested) for c in coords], expected)
        source = original[0].request
        for cell in plan.cells:
            request = cell.request
            if cell.admission.coordinate.search_requested:
                self.assertEqual(cell.admission.capability, "skipped")
                self.assertEqual(request["study_skip"], {"web_search": True})
                self.assertIsNone(request["wire"])
                if cell in view.additions:
                    self.assertIsNone(request["route"])
                    self.assertFalse({"gateway_endpoint", "gateway_pool", "gateway_candidates", "gateway_catalog"}
                                     & request.keys())
            else:
                self.assertTrue(cell.dispatchable)
                for field in ("route", "gateway_endpoint", "gateway_pool", "gateway_candidates", "wire"):
                    self.assertEqual(request.get(field), source.get(field), field)
                if cell in view.additions:
                    self.assertEqual(request["gateway_catalog"], {
                        "origin": "inherited", "retrieved_at": source["gateway_endpoint"]["retrieved_at"]})
        publish(plan, fake_transport, silent)
        self.assertEqual(self.saved(original[0]), original + view.additions)
        self.assertEqual(compile_plan(plan.study).cells, plan.cells)

    def test_skipped_only_admission_cannot_supply_a_dispatchable_route(self):
        first = self.admit(search=(True,), skip=True)
        self.assertEqual(first.admission.capability, "skipped")
        self.assertNotIn("gateway_pool", first.request)
        extended = self.plan(search=(True,), skip=True, repetitions=2)
        self.assertEqual(extended.cells[0], first)
        self.assertIsNone(extended.cells[1].request["route"])
        with self.assertRaisesRegex(RouteError, "refresh-models"):
            self.plan()
        with self.assertRaisesRegex(StudyError, "changed overlapping cell"):
            preview(self.plan(ROW.replace("leaves", "buds"), search=(True,), skip=True))
        publish(extended, fake_transport, silent)
        self.write_listing()
        self.assertEqual(compile_plan(extended.study).cells, extended.cells)

    def test_single_endpoint_needs_a_listing_only_for_unmatched_conditions(self):
        first = self.admit(route="other/fast", fallback=False)
        for pin in ("other/fast", "other/", None):
            with self.subTest(pin=pin), self.assertRaisesRegex(RouteError, "refresh-models"):
                self.plan(SECOND, route=pin, fallback=False)
        self.write_listing(day=2)
        extended = self.plan(ROW + SECOND, route="other/fast", fallback=False)
        self.assertEqual(extended.cells[0], first)
        added, = preview(extended).additions
        self.assertEqual(added.request["gateway_endpoint"]["retrieved_at"], "2026-01-02T00:00:00Z")

    def test_unlisted_skip_keeps_its_gateway_defaults_when_a_listing_appears(self):
        plan = self.plan(route=None, search=(True,), skip=True)
        self.assertTrue(plan.cells[0].request["gateway_unlisted"])
        publish(plan, fake_transport, silent)
        self.write_listing()
        self.assertEqual(compile_plan(plan.study).cells, plan.cells)

    def check_prefix(self, fallback):
        original = self.admit(fallback=fallback)
        extended = self.plan(fallback=fallback, repetitions=2)
        self.assertEqual(len(preview(extended).additions), 1)
        first, second = extended.cells
        self.assertEqual(first, original)
        self.assertEqual(second.request["route"], "other/fast")
        self.assertEqual(second.request["gateway_catalog"]["origin"], "inherited")
        self.assertEqual(second.request.get("gateway_pool"), original.request.get("gateway_pool"))
        with self.assertRaises(RouteError):
            self.plan(route="example/earlier", fallback=fallback, repetitions=2)

    def test_unique_prefix_reuses_single_route(self):
        self.check_prefix(False)

    def test_unique_prefix_reuses_pool(self):
        self.check_prefix(True)

    def test_saved_prefix_must_still_be_unambiguous(self):
        self.admit(route="other/fast", alternate="other/slow")
        with self.assertRaisesRegex(RouteError, "ambiguous"):
            self.plan(repetitions=2)
        self.assertEqual(len(preview(self.plan(route="other/fast", repetitions=2)).additions), 1)

    def test_same_query_keeps_distinct_pools_for_each_search_condition(self):
        original = {False: self.admit(), True: self.admit(search=(True,), alternate="example/later", day=2)}
        grown = self.plan(search=(False, True), repetitions=2)
        self.assertEqual(len(preview(grown).additions), 2)
        for cell in grown.cells:
            coordinate = cell.admission.coordinate
            reference = original[coordinate.search_requested]
            if coordinate.repetition_index == 1:
                self.assertEqual(cell, reference)
            self.assertEqual(cell.request["gateway_pool"], reference.request["gateway_pool"])
            self.assertEqual(cell.request["gateway_endpoint"], reference.request["gateway_endpoint"])

    def test_new_query_cannot_borrow_an_unrelated_pool(self):
        self.admit()
        with self.assertRaisesRegex(RouteError, "No saved route"):
            self.plan(SECOND)

    def test_disjoint_admissions_keep_their_own_pools_and_dates(self):
        first = self.admit(route="other/fast")
        second = self.admit(SECOND, route="other/fast", alternate="example/later", day=2)
        for rows, originals in ((SECOND, [second]), (ROW, [first]), (ROW + SECOND, [first, second])):
            with self.subTest(queries=[cell.admission.coordinate.query_id for cell in originals]):
                plan = self.plan(rows, route="other/fast", repetitions=2)
                view = preview(plan)
                self.assertEqual(len(view.additions), len(originals))
                self.assertEqual(list(plan.cells[::2]), originals)
                for original, repeated in zip(originals, plan.cells[1::2], strict=True):
                    self.assertEqual(repeated.request["gateway_catalog"]["origin"], "inherited")
                    self.assertEqual(repeated.request["gateway_endpoint"], original.request["gateway_endpoint"])
                    self.assertEqual(repeated.request["gateway_pool"], original.request["gateway_pool"])
                    self.assertEqual(repeated.request["wire"], original.request["wire"])
                self.assertEqual(self.saved(first), [first, second])
