"""OpenRouter admissions across missing, matching and replacement listings."""

import json
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass, replace
from io import StringIO
from itertools import product
from unittest.mock import patch

from tests.support import ROW, SECOND, STUDY_HEADER, StudyCase
from tests.support.campaigns import silent
from tests.support.openrouter import MODEL, endpoint
from vectorprobe.cli import main
from vectorprobe.configuration.schema import StudyError
from vectorprobe.execution.adapter import fake_transport
from vectorprobe.execution.campaign import preview, read_campaign
from vectorprobe.execution.journal import connect
from vectorprobe.execution.runner import publish
from vectorprobe.knowledge import catalog as knowledge
from vectorprobe.planning.planner import compile_plan, job_identity, research_digest
from vectorprobe.providers.openrouter.catalog import RouteError, sidecar


@dataclass(frozen=True)
class RouteCase:
    pin: str | None
    alternate: str
    fallback: bool
    skip: str
    queries: int
    listing: str
    changed: bool

    @property
    def route(self):
        return self.alternate if self.changed else self.pin

    @property
    def searches(self):
        if self.skip == "only":
            return (True,)
        return (False,) if self.skip == "none" else (False, True)


def legacy_cell(cell, *, keep_catalog=False):
    """Older requests recorded the effective tag but lacked the requested skip settings."""
    request = dict(cell.request)
    if not keep_catalog:
        request.pop("gateway_catalog", None)
    request.pop("gateway_skip_settings", None)
    old = cell.admission
    digest = research_digest(request)
    admission = replace(old, request_digest=digest, job_id=job_identity(old.run_id, old.coordinate, digest))
    return replace(cell, admission=admission, request=request)


class SavedRouteTests(StudyCase):
    def plan(self, rows=ROW, *, route="other/", fallback=True, repetitions=1, search=(False,), skip=False):
        pin = f'route="{route}"\n' if route else ""
        exclusion = "skip=[{web_search=true}]\n" if skip else ""
        config = (STUDY_HEADER + rows + f'[providers.openrouter]\nmodels=["{MODEL}"]\n'
                  f'allow_fallbacks={str(fallback).lower()}\n'
                  f'[providers.openrouter.model_settings."{MODEL}"]\n{pin}{exclusion}'
                  f'[run]\nrepetitions={repetitions}\nweb_search={json.dumps(search)}\n')
        return compile_plan(self.study(config))

    def write_listing(self, alternate="example/earlier", day=1, *, retired=False, primary="other/fast"):
        endpoints = [endpoint(alternate, "Alternate")]
        if not retired:
            endpoints.insert(0, endpoint(primary, "Example"))
        listing = dict(input=["text"], output=["text"], source=f"https://example.test/listings/{day}",
                       endpoints=endpoints)
        snapshot = dict(format=1, retrieved_at=f"2026-01-0{day}T00:00:00Z", models={MODEL: listing})
        path = sidecar(self.path)
        path.write_text(json.dumps(snapshot), encoding="utf-8")
        return path

    def admit(self, rows=ROW, *, route="other/", fallback=True, alternate="example/earlier", day=1,
              search=(False,), skip=False):
        path = self.write_listing(alternate, day)
        plan = self.plan(rows, route=route, fallback=fallback, search=search, skip=skip)
        for cell in plan.cells:
            self.assertEqual(cell.request["gateway_catalog"]["origin"], "sidecar")
            self.assertEqual(cell.request["route"], "other/fast" if route in (None, "other/") else route)
        plan = replace(plan, cells=tuple(legacy_cell(cell) for cell in plan.cells))
        with patch("vectorprobe.execution.campaign.EXPORT_SCHEMA_VERSION", 11):
            publish(plan, fake_transport, silent)
        path.unlink()
        return plan.cells[0]

    def saved(self, first):
        directory = self.path.parent / "observations" / first.admission.run_id
        with connect(directory, readonly=True) as db:
            return [job.cell for job in read_campaign(db).jobs.values()]

    def route_cases(self, skips):
        pins = (("other/fast", "spare/early"), ("other/", "spare/early"),
                (None, "spare/early"), ("other/fast", "other"))
        cases = product(pins, (False, True), skips, (1, 2))
        for index, ((pin, alternate), fallback, skip, queries) in enumerate(cases):
            self.path = self.root / str(index) / "study.toml"
            self.path.parent.mkdir()
            initial = {"admitted": (False, True), "only": (True,)}.get(skip, (False,))
            first = self.admit(route=pin, fallback=fallback, alternate=alternate,
                               search=initial, skip=skip in ("admitted", "only"))
            if queries == 2:
                # Only the unrelated query saw the second matching tag.
                self.admit(SECOND, route="other/fast" if fallback else "other/slow",
                           fallback=fallback, alternate="other/slow", day=2)
            original = self.saved(first)
            self.assertEqual(original[0], first)
            self.assertEqual(len(original), queries + (skip == "admitted"))
            self.assertEqual("gateway_pool" in first.request, fallback and skip != "only")
            if queries == 2:
                other = original[-1].request
                tags = [row["tag"] for row in other.get("gateway_pool", [other["gateway_endpoint"]])]
                self.assertIn("other/slow", tags)
            for state in ("matching", "retired", "absent"):
                if state == "absent":
                    sidecar(self.path).unlink()
                else:
                    self.write_listing(alternate, day=1 if state == "matching" else 3, retired=state == "retired")
                for changed in (True, False):
                    yield RouteCase(pin, alternate, fallback, skip, queries, state, changed), original

    def propose(self, case):
        plan = self.plan(route=case.route, fallback=case.fallback,
                         repetitions=1 if case.skip == "only" else 2,
                         search=case.searches, skip=case.skip != "none")
        return plan, preview(plan)

    def test_listing_matrix(self):
        for case, original in self.route_cases(("none", "admitted", "new")):
            with self.subTest(**vars(case)):
                # A single retained endpoint can replay without consulting
                # the listing. Prefixes, pools and a different pin need it.
                pinned = not case.fallback and (case.pin is None or case.pin == original[-1].request["route"])
                # With no listing or fallback pool, only the longer tag was saved.
                unique_prefix = case.route == "other" and case.listing == "absent" and not case.fallback
                if case.changed and not unique_prefix:
                    with self.assertRaisesRegex(StudyError, "changed overlapping|differs from the saved|not found"):
                        self.propose(case)
                elif case.listing == "retired" and not pinned:
                    with self.assertRaisesRegex(RouteError, "not found"):
                        self.propose(case)
                else:
                    self.check_extension(case, original, *self.propose(case))
                    continue
                self.assertEqual(self.saved(original[0]), original)

    def test_skip_only_matrix(self):
        for case, original in self.route_cases(("only",)):
            with self.subTest(**vars(case)):
                # A legacy skip has no pool. An available listing must resolve
                # the prefix to its recorded tag, even after a tag retires.
                unique_prefix = case.route == "other" and case.listing == "absent"
                missing_prefix = case.route == "other/" and case.listing == "retired"
                if (case.changed and not unique_prefix) or missing_prefix:
                    with self.assertRaisesRegex(StudyError, "changed overlapping cell.*new run.key"):
                        self.propose(case)
                else:
                    plan, view = self.propose(case)
                    self.assertEqual(plan.cells, (original[0],))
                    self.assertEqual(view.cells, original)
                    self.assertFalse(view.additions)
                self.assertEqual(self.saved(original[0]), original)

    def check_extension(self, case, original, plan, view):
        retained = 2 if case.skip == "admitted" else 1
        self.assertEqual(view.comparison.matched, retained)
        self.assertEqual(view.comparison.kept, len(original) - retained)
        self.assertEqual(list(plan.cells[:retained]), original[:retained])
        self.assertEqual(view.additions, list(plan.cells[retained:]))
        expected = [("q1", rep, search) for rep in (1, 2) for search in case.searches]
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
                    self.assertEqual(request["gateway_skip_settings"],
                                     {"route": case.route, "allow_fallbacks": case.fallback})
                    self.assertNotIn("gateway_pool", request)
                    self.assertNotIn("gateway_candidates", request)
                    if "gateway_endpoint" in request:
                        self.assertEqual(case.listing, "matching")
                        self.assertEqual(request["gateway_endpoint"], source["gateway_endpoint"])
                        self.assertEqual(request["gateway_catalog"]["origin"], "sidecar")
                    else:
                        self.assertIsNone(request["route"])
                        self.assertNotIn("gateway_catalog", request)
            else:
                self.assertTrue(cell.dispatchable)
                for field in ("route", "gateway_endpoint", "gateway_pool", "gateway_candidates", "wire"):
                    self.assertEqual(request.get(field), source.get(field), field)
                if cell in view.additions:
                    if case.listing == "matching":
                        self.assertEqual(request["gateway_catalog"]["origin"], "sidecar")
                    else:
                        self.assertEqual(request["gateway_catalog"], {
                            "origin": "inherited", "retrieved_at": source["gateway_endpoint"]["retrieved_at"]})
        self.assertEqual(self.saved(original[0]), original)
        # Publish only the last proposal so all six previews use the same admissions.
        if case.listing == "absent" and not case.changed:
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

    def test_skip_replay_checks_study_settings_without_reading_a_listing(self):
        self.write_listing()
        plan = self.plan(route="other/", fallback=True, search=(True,), skip=True)
        publish(plan, fake_transport, silent)
        self.write_listing(retired=True, day=2)
        with (patch("vectorprobe.knowledge.catalog.current_snapshot", side_effect=AssertionError),
              patch("vectorprobe.knowledge.catalog.local_snapshot", side_effect=AssertionError)):
            self.assertEqual(compile_plan(plan.study).cells, plan.cells)
            self.assertEqual(self.plan(route="other/fast", search=(True,), skip=True).cells, plan.cells)
            target, = plan.study.targets
            for change in (dict(route="example/earlier"), dict(allow_fallbacks=False),
                           dict(skip=({},)), dict(skip=()), dict(route=None)):
                changed = replace(plan.study, targets=(replace(target, **change),))
                with self.subTest(change=change), self.assertRaisesRegex(StudyError, "new run.key"):
                    preview(compile_plan(changed))
        self.assertEqual(self.saved(plan.cells[0]), list(plan.cells))

    def test_new_route_free_skip_remembers_pin_and_fallbacks(self):
        path = self.write_listing()
        initial = self.plan(search=(True,), skip=True)
        publish(initial, fake_transport, silent)
        path.unlink()
        grown = self.plan(search=(True,), skip=True, repetitions=2)
        publish(grown, fake_transport, silent)
        new = grown.cells[1]
        self.assertIsNone(new.request["route"])
        self.assertEqual(new.request["gateway_skip_settings"], {"route": "other/", "allow_fallbacks": True})
        self.write_listing(day=3, retired=True)
        self.assertEqual(compile_plan(grown.study).cells, grown.cells)
        with self.assertRaisesRegex(StudyError, "new run.key"):
            self.plan(search=(True,), skip=True, repetitions=2, fallback=False)
        self.assertEqual(self.saved(grown.cells[0]), list(grown.cells))

    def test_later_skip_settings_cannot_prove_an_earlier_prefix(self):
        first = self.admit(search=(True,), skip=True)
        grown = self.plan(search=(True,), skip=True, repetitions=2)
        publish(grown, fake_transport, silent)
        self.assertNotIn("gateway_skip_settings", first.request)
        self.assertEqual(grown.cells[1].request["gateway_skip_settings"]["route"], "other/")
        self.write_listing(retired=True, day=3)
        with self.assertRaisesRegex(StudyError, "changed overlapping cell.*repetition_index=1.*new run.key"):
            compile_plan(grown.study)
        self.assertEqual(self.saved(first), list(grown.cells))

    def test_legacy_skip_without_a_tag_cannot_verify_an_explicit_pin(self):
        first = self.admit(route="other/fast", search=(True,), skip=True)
        grown = self.plan(route="other/fast", search=(True,), skip=True, repetitions=2)
        second = legacy_cell(grown.cells[1])
        self.assertIsNone(second.request["route"])
        with patch("vectorprobe.execution.campaign.EXPORT_SCHEMA_VERSION", 11):
            publish(replace(grown, cells=(first, second)), fake_transport, silent)
        with self.assertRaisesRegex(StudyError, "repetition_index=2.*new run.key"):
            compile_plan(grown.study)
        self.assertEqual(self.saved(first), [first, second])

    def test_skipped_extension_with_retired_exact_tag_needs_no_current_catalog(self):
        first = self.admit(route="other/fast", search=(True,), skip=True)
        self.write_listing(retired=True, day=3)
        with patch("vectorprobe.knowledge.catalog.local_snapshot", side_effect=AssertionError):
            grown = self.plan(route="other/fast", search=(True,), skip=True, repetitions=2)
        self.assertEqual(grown.cells[0], first)
        added, = preview(grown).additions
        self.assertIsNone(added.request["route"])
        self.assertIsNone(added.request["wire"])

    def test_schema_eleven_skip_refuses_a_shorter_exact_tag(self):
        listing = self.write_listing("example", primary="example/region")
        plan = self.plan(route="example/region", fallback=False, search=(True,), skip=True)
        original = legacy_cell(plan.cells[0], keep_catalog=True)
        with patch("vectorprobe.execution.campaign.EXPORT_SCHEMA_VERSION", 11):
            publish(replace(plan, cells=(original,)), fake_transport, silent)
        self.assertEqual(compile_plan(plan.study).cells, (original,))
        self.path.write_text(self.path.read_text("utf-8").replace('"example/region"', '"example"'), encoding="utf-8")
        with redirect_stdout(StringIO()), redirect_stderr(StringIO()) as errors:
            self.assertEqual(main(["validate", str(self.path), "--json"]), 2)
        self.assertRegex(errors.getvalue(), "changed overlapping cell.*new run.key")
        listing.unlink()
        self.assertEqual(compile_plan(plan.study).cells, (original,))
        self.assertEqual(self.saved(original), [original])

    def test_legacy_skip_checks_the_shared_listing_for_exact_and_ambiguous_pins(self):
        first = self.admit(route="other/fast", search=(True,), skip=True)
        for alternate, pin in (("other", "other"), ("other/slow", "other/"), ("other/slow", "other")):
            path = self.write_listing(alternate)
            knowledge.publish(json.loads(path.read_text("utf-8"))["models"], [], targeted=True)
            path.unlink()
            with self.subTest(alternate=alternate, pin=pin), self.assertRaisesRegex(StudyError, "new run.key"):
                self.plan(route=pin, search=(True,), skip=True)
            self.assertEqual(self.plan(route="other/f", search=(True,), skip=True).cells, (first,))
        # A sidecar for an unrelated model cannot hide a shared ambiguity.
        path = self.write_listing()
        path.write_text(path.read_text("utf-8").replace(MODEL, "example/unrelated"), encoding="utf-8")
        with self.assertRaisesRegex(StudyError, "new run.key"):
            self.plan(route="other/", search=(True,), skip=True)
        self.assertEqual(self.saved(first), [first])

    def test_malformed_legacy_listing_does_not_fall_back_to_the_saved_tag(self):
        first = self.admit(route="other/fast", search=(True,), skip=True)
        path = self.write_listing()
        data = json.loads(path.read_text("utf-8"))
        del data["models"][MODEL]["endpoints"][1]["tag"]
        path.write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaisesRegex(StudyError, "Invalid OpenRouter endpoint facts"):
            self.plan(route="other/", search=(True,), skip=True)
        self.assertEqual(self.plan(route="other/fast", search=(True,), skip=True).cells, (first,))
        self.assertEqual(self.saved(first), [first])

    def test_legacy_skip_without_a_listing_checks_its_own_candidate_tags(self):
        path = self.write_listing("other/slow")
        plan = self.plan(route="other/fast", search=(True,), skip=True)
        first = legacy_cell(plan.cells[0])
        first.request["gateway_candidates"] = [{"tag": "other/fast"}, {"tag": "other/slow"}]
        with patch("vectorprobe.execution.campaign.EXPORT_SCHEMA_VERSION", 11):
            publish(replace(plan, cells=(first,)), fake_transport, silent)
        path.unlink()
        with self.assertRaisesRegex(StudyError, "changed overlapping cell.*new run.key"):
            self.plan(route="other/", search=(True,), skip=True)
        self.assertEqual(self.plan(route="other/f", search=(True,), skip=True).cells, (first,))
        self.assertEqual(self.saved(first), [first])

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
