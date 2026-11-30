"""Compatibility checks against campaigns written by released journal formats."""

from dataclasses import asdict
from hashlib import sha256
import json
from pathlib import Path
from unittest.mock import Mock, patch
from zipfile import ZipFile

import pyarrow.parquet as pq

from vectorprobe import planner
from vectorprobe.adapter import fake_transport
from vectorprobe.auth.store import CredentialStore
from vectorprobe.campaign import locate, preview, read_campaign
from vectorprobe.reporting.exports import export_campaign
from vectorprobe.journal import FORMAT, connect, upgrade, writer_lock
from vectorprobe.results import project
from vectorprobe.runner import publish, resume
from vectorprobe.schema import StudyError
from vectorprobe.study import load_study
from .support import StudyCase
from .test_campaign import image, records, silent
from .test_recovery_policy import TestClock


FIXTURES = Path(__file__).parent / "fixtures" / "campaigns"
FORMATS = {"activation": 1, "interrupted": 2, "legacy-grok": 3, "legacy-gateway": 3,
           "gateway-ledger": 4, "openai-pair": 4, "paused-route": 4}


def unpack_campaign(name, root):
    with ZipFile(FIXTURES / (name + ".zip")) as archive:
        study = Path(archive.extract("study.toml", root))
        directory, _ = locate(study)
        if name == "pre-journal":
            archive.extractall(root)
        else:
            # The ZIP has no filesystem ACLs. Create the campaign as the CLI does.
            with writer_lock(directory):
                archive.extractall(root)
    return study, directory


class SavedCampaignTests(StudyCase):
    def restore(self, name):
        return unpack_campaign(name, self.root / name)

    def test_saved_projections_and_read_only_exports_are_byte_identical(self):
        for name, version in FORMATS.items():
            with self.subTest(campaign=name):
                study, directory = self.restore(name)
                expected = study.parent / "expected"
                output = study.parent / "actual"
                output.mkdir()
                original = image(directory)
                with connect(directory, readonly=True) as db:
                    self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], version)
                    campaign = read_campaign(db, directory.name)
                    for row in db.execute("SELECT * FROM jobs ORDER BY position"):
                        job = campaign.jobs[row["job_id"]]
                        self.assertEqual(asdict(job.cell.admission.coordinate), json.loads(row["coordinate"]))
                        self.assertEqual(job.original.request, json.loads(row["admitted"])["request"])
                        self.assertEqual(job.cell.request, json.loads(row["active"])["request"])
                    for row in db.execute("SELECT * FROM revisions"):
                        self.assertEqual(planner.digest("manifest", json.loads(row["manifest"])), row["manifest_digest"])

                for ext, locator in (("csv", study), ("xlsx", directory), ("parquet", directory)):
                    self.assertEqual(export_campaign(locator, output / ("cells." + ext)), len(campaign.jobs))
                self.assertEqual(image(directory), original)

                with connect(directory) as db:
                    upgrade(db, campaign.manifest["transport_mode"])
                    restored = read_campaign(db, directory.name)
                    self.assertEqual(restored, campaign)
                    project(db, output, restored, silent)
                actual_files = {p.name for p in output.iterdir() if p.name != ".vectorprobe-export.lock"}
                self.assertEqual(actual_files, {p.name for p in expected.iterdir()})
                for file in sorted(expected.iterdir()):
                    self.assertEqual(sha256((output / file.name).read_bytes()).hexdigest(),
                                     sha256(file.read_bytes()).hexdigest(), f"{name}/{file.name}")

    def test_pre_journal_outputs_are_preserved(self):
        study, directory = self.restore("pre-journal")
        before = image(directory)
        never = Mock(side_effect=AssertionError("unexpected dispatch"))
        for locator in (study, directory):
            with self.assertRaisesRegex(StudyError, "Pre-journal fixture preserved"):
                resume(locator, never, silent)
            with self.assertRaisesRegex(StudyError, "Pre-journal fixture preserved"):
                export_campaign(locator, self.root / "cells.csv")
        with self.assertRaisesRegex(StudyError, "Pre-journal fixture preserved"):
            publish(planner.compile_plan(load_study(study)), never, silent)
        self.assertEqual(image(directory), before)
        never.assert_not_called()

    def test_pre_adapter_job_activates_once_with_its_admitted_id(self):
        study, directory = self.restore("activation")
        expected = records(study.parent / "expected")
        old_ids = [row["job_id"] for row in expected]
        plan = planner.compile_plan(load_study(study))
        self.assertEqual([c.admission.job_id for c in preview(plan).upgrades], old_ids[1:])
        send = Mock(side_effect=fake_transport)
        publish(plan, send, silent)
        self.assertEqual(preview(planner.compile_plan(load_study(study))).upgrades, [])
        send.assert_not_called()
        self.assertEqual(resume(directory, send, silent)[1], {"answered": 2})
        self.assertEqual(resume(study, send, silent)[1], {"answered": 2})
        send.assert_called_once()
        rows = records(directory)
        self.assertEqual([r["job_id"] for r in rows], old_ids)
        self.assertEqual(rows[0]["attempt_id"], expected[0]["attempt_id"])
        self.assertEqual(rows[1]["plan_revision"], 1)
        self.assertGreater(rows[1]["active_revision"], 1)
        with connect(directory, readonly=True) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], FORMAT)
            job = read_campaign(db).jobs[old_ids[1]]
            self.assertEqual(job.original.request["adapter"], "unimplemented/1")
            self.assertEqual(job.cell.admission.capability, "supported")

    def test_interrupted_attempt_requires_resend_and_growth_preserves_history(self):
        study, directory = self.restore("interrupted")
        before = records(study.parent / "expected")
        done, unknown, pending = before
        send = Mock(side_effect=fake_transport)
        self.assertEqual(resume(study, send, silent)[1], {"answered": 2, "outcome_unknown": 1})
        self.assertEqual(resume(directory, send, silent)[1], {"answered": 2, "outcome_unknown": 1})
        send.assert_called_once()
        rows = records(directory)
        self.assertEqual([r["job_id"] for r in rows], [r["job_id"] for r in before])
        self.assertEqual([r["attempt_id"] for r in rows[:2]], [done["attempt_id"], unknown["attempt_id"]])
        self.assertIsNotNone(rows[2]["attempt_id"])
        self.assertIsNone(pending["attempt_id"])
        self.assertEqual(resume(directory, send, silent, resend=True)[1], {"answered": 3})
        self.assertEqual(send.call_count, 2)
        attempts = records(directory, "attempts.jsonl")
        replacement, = [a for a in attempts if a["ordinal"] == 2]
        self.assertEqual((replacement["job_id"], replacement["resend_of_attempt_id"]),
                         (unknown["job_id"], unknown["attempt_id"]))
        with connect(directory, readonly=True) as db:
            revisions = list(map(tuple, db.execute("SELECT * FROM revisions ORDER BY revision")))
        added = planner.compile_plan(load_study(study, runs=2))
        self.assertEqual(publish(added, send, silent), {"answered": 6})
        self.assertEqual(send.call_count, 5)
        self.assertEqual(records(directory, "attempts.jsonl")[:len(attempts)], attempts)
        with connect(directory, readonly=True) as db:
            after = list(map(tuple, db.execute("SELECT * FROM revisions ORDER BY revision")))
        self.assertEqual(after[:-1], revisions)

    def test_legacy_pending_wires_remain_readable_and_refuse_dispatch(self):
        never = Mock(side_effect=AssertionError("unexpected dispatch"))
        for name in ("legacy-grok", "legacy-gateway"):
            with self.subTest(campaign=name):
                study, directory = self.restore(name)
                plan = planner.compile_plan(load_study(study))
                self.assertEqual(preview(plan).comparison.matched, len(plan.cells))
                wire = plan.cells[-1].request["wire"]
                self.assertNotIn("reasoning_requested", asdict(plan.cells[-1].admission.coordinate))
                if name == "legacy-grok":
                    self.assertEqual(wire["reasoning_effort"], "EFFORT_NONE")
                    with self.assertRaisesRegex(StudyError, "legacy EFFORT_NONE.*new run key"):
                        publish(planner.compile_plan(load_study(study, runs=2)), never, silent)
                else:
                    self.assertEqual(wire["tools"][0]["parameters"],
                                     {"engine": "exa", "mode": "fast", "max_uses": 1, "max_results": 1})
                    self.assertEqual(wire["max_tool_calls"], 1)
                for locator in (study, directory):
                    with self.assertRaisesRegex(StudyError, "Saved wire serialization changed.*new run key"):
                        resume(locator, never, silent)
                with connect(directory, readonly=True) as db:
                    self.assertEqual(db.execute("SELECT count(*) FROM attempts").fetchone()[0], 0)
        never.assert_not_called()

    def test_openai_search_pair_refuses_growth_under_changed_serializer(self):
        study, directory = self.restore("openai-pair")
        rows = records(study.parent / "expected")
        self.assertEqual({(r["search"]["requested"], r["reasoning"]["requested"]) for r in rows},
                         {(s, mode) for s in (False, True) for mode in ("on", "off")})
        for row in rows:
            if row["search"]["requested"]:
                self.assertEqual(row["raw_request"]["tools"], [{"type": "web_search"}])
        original = planner.offline_mapping

        def with_empty_location(request):
            mapping = original(request)
            if request["provider"] == "openai" and request["web_search"]:
                tool, = mapping["wire"]["tools"]
                wire = mapping["wire"] | {"tools": [tool | {"user_location": {"type": "approximate"}}]}
                return mapping | {"wire": wire}
            return mapping

        before = image(directory)
        never = Mock(side_effect=AssertionError("unexpected dispatch"))
        with patch.object(planner, "offline_mapping", side_effect=with_empty_location):
            with self.assertRaisesRegex(StudyError, r"changed overlapping cell.*new run\.key"):
                publish(planner.compile_plan(load_study(study, runs=2)), never, silent)
        self.assertEqual(image(directory), before)
        never.assert_not_called()

    def test_paused_route_keeps_exposure_and_resumes_at_saved_time(self):
        study, directory = self.restore("paused-route")
        ledger, _ = self.restore("gateway-ledger")
        answered = next(r for r in records(ledger.parent / "expected")
                        if not r["search"]["requested"])
        dispatch = Mock(return_value={"receipt": "received", "transport_mode": "direct",
                                      "http_status": 200, "raw_response": answered["raw_response"]})
        with connect(directory, readonly=True) as db:
            route, = db.execute("SELECT * FROM route_limits")
            self.assertEqual(route["consecutive"], 3)
            clock = TestClock()
            clock.t = route["paused_until"] - 1
        original = records(study.parent / "expected", "attempts.jsonl")
        with patch.object(CredentialStore, "read", return_value={"openrouter": "fixture"}):
            self.assertEqual(resume(directory, fake_transport, silent, dispatch=dispatch, clock=clock)[1],
                             {"received_error": 3, "pending": 1})
            dispatch.assert_not_called()
            self.assertEqual(records(directory, "attempts.jsonl"), original)
            clock.t = route["paused_until"]
            self.assertEqual(resume(study, fake_transport, silent, dispatch=dispatch, clock=clock)[1],
                             {"answered": 4})
        self.assertEqual(dispatch.call_count, 4)
        rows = records(directory)
        self.assertEqual([r["job_id"] for r in rows], [r["job_id"] for r in records(study.parent / "expected")])
        for row in rows[:3]:
            self.assertEqual(row["outstanding_exposure"][0]["upper_usd"], "0.1179648")

    def test_completed_gateway_receipts_keep_selected_attempts_and_sources(self):
        study, directory = self.restore("gateway-ledger")
        never = Mock(side_effect=AssertionError("unexpected dispatch"))
        self.assertEqual(resume(study, never, silent, dispatch=never)[1], {"answered": 2})
        never.assert_not_called()
        for file in ("attempts.jsonl", "results.jsonl", "study.snapshot.json"):
            self.assertEqual((directory / file).read_bytes(), (study.parent / "expected" / file).read_bytes())
        attempts = records(directory, "attempts.jsonl")
        self.assertEqual([(a["ordinal"], a["dispatch_order"], a["http_status"]) for a in attempts],
                         [(1, 1, 429), (2, 3, 200), (1, 2, 200)])
        for attempt in attempts:
            route = attempt["raw_request"]["provider"]
            self.assertEqual((route["only"], route["allow_fallbacks"]), (["featherless/fp8"], False))
        self.assertNotIn("tools", attempts[1]["raw_request"])
        self.assertEqual(attempts[2]["raw_request"]["tools"], [{"type": "openrouter:web_search"}])

        output = self.root / "cells.parquet"
        export_campaign(directory, output)
        off, on = pq.read_table(output).to_pylist()
        self.assertEqual((off["schema_version"], on["schema_version"]), (4, 4))
        self.assertEqual([off["attempt_id"], on["attempt_id"]], [a["attempt_id"] for a in attempts[1:]])
        self.assertEqual((off["reasoning_tokens"], off["cached_input_tokens"]), (None, 0))
        self.assertEqual((off["open_attempt_count"], on["cost_usd"]), (1, "0.0070050000000001234"))
        sources = pq.read_table(self.root / "cells.sources.parquet").to_pylist()
        self.assertEqual([(r["rank"], r["kind"]) for r in sources], [(1, "cited"), (2, "search_result")])
        for source in sources:
            for key in ("run_id", "job_id", "attempt_id"):
                self.assertEqual(source[key], on[key])
