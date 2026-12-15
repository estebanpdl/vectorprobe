"""Repetitions of admitted OpenRouter requests when no listing survives."""

import json
from unittest.mock import patch

from tests.support import ROW, SECOND, STUDY_HEADER, StudyCase
from tests.support.campaigns import silent
from tests.support.openrouter import MODEL, endpoint
from vectorprobe.execution.adapter import fake_transport
from vectorprobe.execution.campaign import preview, read_campaign
from vectorprobe.execution.journal import connect
from vectorprobe.execution.runner import publish
from vectorprobe.planning.planner import compile_plan
from vectorprobe.providers.openrouter.catalog import RouteError, sidecar


class SavedRouteTests(StudyCase):
    def plan(self, rows=ROW, *, route="other/", fallback=True, repetitions=1, search=(False,)):
        config = (STUDY_HEADER + rows + f'[providers.openrouter]\nmodels=["{MODEL}"]\n'
                  f'allow_fallbacks={str(fallback).lower()}\n'
                  f'[providers.openrouter.model_settings."{MODEL}"]\nroute="{route}"\n'
                  f'[run]\nrepetitions={repetitions}\nweb_search={json.dumps(search)}\n')
        return compile_plan(self.study(config))

    def admit(self, rows=ROW, *, route="other/", fallback=True, alternate="example/earlier", day=1, search=False):
        listing = dict(input=["text"], output=["text"], source=f"https://example.test/listings/{day}",
                       endpoints=[endpoint("other/fast", "Example"), endpoint(alternate, "Alternate")])
        snapshot = dict(format=1, retrieved_at=f"2026-01-0{day}T00:00:00Z", models={MODEL: listing})
        path = sidecar(self.path)
        path.write_text(json.dumps(snapshot), encoding="utf-8")
        plan = self.plan(rows, route=route, fallback=fallback, search=(search,))
        cell, = plan.cells
        self.assertEqual(cell.request.pop("gateway_catalog")["origin"], "sidecar")
        self.assertEqual(cell.request["route"], "other/fast")
        with patch("vectorprobe.execution.campaign.EXPORT_SCHEMA_VERSION", 11):
            publish(plan, fake_transport, silent)
        path.unlink()
        return cell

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
        original = {False: self.admit(), True: self.admit(search=True, alternate="example/later", day=2)}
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
        directory = self.root / "observations" / first.admission.run_id

        def saved():
            with connect(directory, readonly=True) as db:
                return [job.cell for job in read_campaign(db).jobs.values()]

        self.assertEqual(saved(), [first, second])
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
                self.assertEqual(saved(), [first, second])
