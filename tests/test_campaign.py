import hashlib
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import Mock, patch

from vectorprobe import planner
from vectorprobe.adapter import fake_transport
from vectorprobe.campaign import preview
from vectorprobe.journal import connect
from vectorprobe.planner import compile_plan
from vectorprobe.runner import publish, resume
from vectorprobe.schema import StudyError
from .support import BASE, ROW, SECOND, StudyCase


def silent(*args):
    pass


class Interrupted(RuntimeError):
    pass


def interrupt(at):
    def check(point):
        if point == at:
            raise Interrupted(at)
    return check


def records(directory, name="results.jsonl"):
    return [json.loads(line) for line in (directory / name).read_text("utf-8").splitlines()]


def image(directory):
    # A read-only WAL snapshot can create a shared-memory index and an empty log.
    # Compare the database, every nonempty WAL, and all published files byte for byte.
    files = {p.name: p.read_bytes() for p in directory.iterdir() if p.is_file() and p.name != "journal.sqlite-shm"}
    if files.get("journal.sqlite-wal") == b"":
        del files["journal.sqlite-wal"]
    return files


class CampaignTests(StudyCase):
    def test_omitted_pending_cells_use_saved_plan_policy_and_file_hashes(self):
        source = self.root / "inputs.txt"
        data = "  exact prompt  \r\n".encode("utf-8-sig")
        source.write_bytes(data)
        config = BASE + '[[queries.files]]\nid="source"\npath="inputs.txt"\nlanguage="en"\n'
        plan = compile_plan(self.study(config, runs=3))
        directory = plan.study.output / plan.run_id
        transport = Mock(side_effect=fake_transport)
        with self.assertRaises(Interrupted):
            publish(plan, transport, silent, fault=interrupt("after_admission"))
        source.unlink()
        addition = compile_plan(self.study(BASE + SECOND, runs=2))
        publish(addition, transport, silent)
        self.assertEqual(transport.call_count, 2)
        before = records(directory)
        self.assertEqual([r["status"] for r in before], ["pending"] * 3 + ["answered"] * 2)
        # A locator can omit source files, languages and targets, and change execution settings.
        self.write('[study]\nid="canopy"\n[output]\ndirectory="observations"\n[operations]\nmax_attempts=1\n')
        path, counts = resume(self.path, transport, silent)
        self.assertEqual((path.parent, counts), (directory, {"answered": 5}))
        self.assertEqual(transport.call_count, 5)
        self.assertEqual([c.args[0]["input"] for c in transport.call_args_list[2:]], ["  exact prompt  "] * 3)
        rows = records(directory)
        self.assertEqual([r["job_id"] for r in rows], [r["job_id"] for r in before])
        self.assertEqual([r["normal_attempts_remaining"] for r in rows], [2] * 5)
        self.assertEqual(resume(directory, transport, silent)[1], counts)
        self.assertEqual(transport.call_count, 5)
        with connect(directory, readonly=True) as db:
            manifest = json.loads(db.execute("SELECT manifest FROM revisions WHERE revision=1").fetchone()[0])
        self.assertEqual(manifest["input_hashes"]["query_files"]["source"], hashlib.sha256(data).hexdigest())
        self.assertEqual(manifest["policy"]["operations"]["max_attempts"], 3)

    def test_adhoc_and_omission_only_preserve_ids_and_order(self):
        plan = compile_plan(self.study(BASE + ROW + SECOND))
        directory = plan.study.output / plan.run_id
        transport = Mock(side_effect=fake_transport)
        publish(plan, transport, silent)
        adhoc = compile_plan(self.study(query=" separate ", language="en"))
        self.assertEqual(preview(adhoc).comparison.kept, 2)
        publish(adhoc, transport, silent)
        before = records(directory)
        self.assertEqual(len(before), 3)
        shorter = compile_plan(self.study())
        self.assertEqual(preview(shorter).comparison.kept, 2)
        publish(shorter, transport, silent)
        self.assertEqual(records(directory), before)
        self.assertEqual(transport.call_count, 3)

    def test_admission_transaction_and_conflict_have_no_partial_effect(self):
        first = compile_plan(self.study())
        directory = first.study.output / first.run_id
        transport = Mock(side_effect=fake_transport)
        publish(first, transport, silent)
        snapshots = image(directory)
        extended = compile_plan(self.study(BASE + ROW + SECOND))
        with self.assertRaises(Interrupted):
            publish(extended, transport, silent, fault=interrupt("before_admission_commit"))
        self.assertEqual(image(directory), snapshots)
        incompatible = compile_plan(self.study(BASE + SECOND + ROW.replace("leaves", "buds")))
        with self.assertRaisesRegex(StudyError, "overlapping"):
            publish(incompatible, transport, silent)
        self.assertEqual(image(directory), snapshots)
        self.assertEqual(transport.call_count, 1)
        publish(extended, transport, silent)
        self.assertEqual(transport.call_count, 2)

    def test_fault_boundaries_and_repeatable_projections(self):
        for point, calls_at_fault, expected in (
            ("after_admission", 0, "answered"), ("after_prepared", 0, "answered"),
            ("after_dispatch_marker", 0, "outcome_unknown"), ("before_receipt_commit", 1, "outcome_unknown"),
            ("after_receipt", 1, "answered"), ("before_projection_replace", 1, "answered"),
        ):
            with self.subTest(point=point):
                plan = compile_plan(self.study(BASE + ROW + f'[run]\nkey="{point}"\n'))
                directory = plan.study.output / plan.run_id
                transport = Mock(side_effect=fake_transport)
                with self.assertRaises(Interrupted):
                    publish(plan, transport, silent, fault=interrupt(point))
                self.assertEqual(transport.call_count, calls_at_fault)
                self.assertEqual(resume(directory, transport, silent)[1], {expected: 1})
                final_calls = max(calls_at_fault, int(expected == "answered"))
                self.assertEqual(transport.call_count, final_calls)
                record, = records(directory, "attempts.jsonl")
                self.assertEqual(record["ordinal"], 1)
                self.assertEqual(record["status"], expected)
                if expected == "outcome_unknown":
                    self.assertIsNone(record["received_at"])
                    self.assertEqual((record["exposure"], record["cost_kind"], record["cost_usd"]),
                                     ("uncharged", "fixture", "0"))
                projection = {p: (directory / p).read_bytes() for p in ("study.snapshot.json","attempts.jsonl","results.jsonl")}
                (directory / "study.snapshot.json").unlink()
                (directory / "results.jsonl").write_bytes(b"interrupted")
                resume(self.path, transport, silent)
                self.assertEqual({p: (directory / p).read_bytes() for p in projection}, projection)
                self.assertEqual(transport.call_count, final_calls)

    def test_hard_process_exit_after_receipt_releases_lock_and_recovers_answer(self):
        plan = compile_plan(self.study())
        script = (
            "import os,sys; from pathlib import Path; from vectorprobe.runner import publish; "
            "from vectorprobe.planner import compile_plan; from vectorprobe.study import load_study; "
            "from vectorprobe.adapter import fake_transport; "
            "publish(compile_plan(load_study(Path(sys.argv[1]))),fake_transport,lambda *_:None,"
            "fault=lambda p:os._exit(42) if p=='after_receipt' else None)"
        )
        child = subprocess.run([sys.executable, "-B", "-c", script, str(self.path)], cwd=self.root,
                               capture_output=True, env=os.environ.copy(), timeout=10)
        self.assertEqual(child.returncode, 42, child.stderr)
        transport = Mock(side_effect=AssertionError("duplicate transport"))
        self.assertEqual(resume(self.path, transport, silent)[1], {"answered": 1})
        transport.assert_not_called()
        self.assertEqual(records(plan.study.output / plan.run_id, "attempts.jsonl")[0]["ordinal"], 1)

    def test_concurrent_extension_and_resume_have_one_writer(self):
        first = compile_plan(self.study())
        extension = compile_plan(self.study(BASE + ROW + SECOND))
        directory = first.study.output / first.run_id
        with self.assertRaises(Interrupted):
            publish(first, fake_transport, silent, fault=interrupt("after_admission"))
        transport = Mock(side_effect=fake_transport)
        holding, release = Event(), Event()
        def hold(point):
            if point == "after_prepared":
                holding.set()
                if not release.wait(5):
                    raise AssertionError("release timed out")
        with ThreadPoolExecutor(max_workers=1) as pool:
            writer = pool.submit(resume, directory, transport, silent, fault=hold)
            try:
                self.assertTrue(holding.wait(5))
                with self.assertRaisesRegex(StudyError, "busy"):
                    publish(extension, transport, silent)
                with self.assertRaisesRegex(StudyError, "busy"):
                    resume(self.path, transport, silent, resend=True)
                self.assertEqual(len(preview(extension).additions), 1)
            finally:
                release.set()
            self.assertEqual(writer.result()[1], {"answered": 1})
        publish(extension, transport, silent)
        self.assertEqual((transport.call_count, len(records(directory, "attempts.jsonl"))), (2, 2))

    def test_returned_sibling_receipt_survives_worker_failure(self):
        study = self.study(BASE + ROW + SECOND + "[providers.openai.limits]\nmax_in_flight=2\n")
        plan = compile_plan(study)
        directory = study.output / plan.run_id
        returning = Event()
        def transport(wire):
            if wire["input"].startswith("Where"):
                if not returning.wait(3):
                    raise AssertionError("second worker did not start")
                raise RuntimeError("worker interrupted")
            returning.set()
            return fake_transport(wire)
        with self.assertRaisesRegex(RuntimeError, "worker interrupted"):
            publish(plan, transport, silent)
        self.assertEqual(resume(directory, Mock(side_effect=AssertionError), silent)[1],
                         {"answered": 1, "outcome_unknown": 1})
        first, second = records(directory, "attempts.jsonl")
        self.assertIsNone(first["received_at"])
        self.assertIsNotNone(second["transport_started_at"])
        self.assertIsNotNone(second["received_at"])

    def make_placeholder(self, key):
        study = self.study(BASE + ROW + f'[run]\nkey="{key}"\n')
        mapping = {"adapter": "unimplemented/1", "wire": None, "operation": None}
        with patch.object(planner, "offline_mapping", return_value=mapping):
            prior = compile_plan(study)
            publish(prior, Mock(side_effect=AssertionError), silent)
        return prior, compile_plan(study)

    def test_pre_adapter_upgrade_preserves_first_admission_and_dispatches_on_resume_once(self):
        prior, proposal = self.make_placeholder("activation")
        directory = prior.study.output / prior.run_id
        original = prior.cells[0].admission
        before = image(directory)
        view = preview(proposal)
        self.assertEqual((view.comparison.matched, view.comparison.kept, len(view.additions), len(view.upgrades)),
                         (0, 0, 0, 1))
        self.assertEqual(image(directory), before)
        transport = Mock(side_effect=fake_transport)
        publish(proposal, transport, silent)
        row, = records(directory)
        self.assertEqual((row["job_id"], row["request_digest"], row["plan_revision"], row["active_revision"]),
                         (original.job_id, original.request_digest, 1, 2))
        self.assertEqual(row["active_request_digest"], proposal.cells[0].admission.request_digest)
        self.assertEqual((row["admission_capability"], row["capability"], row["status"]), ("unverified", "supported", "pending"))
        publish(proposal, transport, silent)
        transport.assert_not_called()
        self.assertEqual(resume(self.path, transport, silent)[1], {"answered": 1})
        resume(directory, transport, silent)
        transport.assert_called_once()
        self.assertEqual(records(directory)[0]["job_id"], original.job_id)

    def test_attempt_exposure_or_changed_study_intent_blocks_activation(self):
        for evidence in ("attempt", "exposure", "prompt", "label", "generation"):
            with self.subTest(evidence=evidence):
                prior, proposal = self.make_placeholder(evidence)
                directory, job_id = prior.study.output / prior.run_id, prior.cells[0].admission.job_id
                with connect(directory) as db, db:
                    if evidence == "exposure":
                        db.execute("INSERT INTO exposures(job_id,state) VALUES (?,'reserved')", (job_id,))
                    elif evidence == "attempt":
                        db.execute("""INSERT INTO attempts(attempt_id,job_id,ordinal,reason,active_revision,adapter,
                                   wire,state,prepared_at) VALUES ('old',?,1,'initial',1,'unimplemented/1','null','prepared',0)""",
                                   (job_id,))
                if evidence in ("prompt", "label", "generation"):
                    different = {"prompt": ROW.replace("leaves", "buds"), "label": ROW + 'variant="changed"\n',
                                 "generation": ROW + "[defaults.generation]\nmax_output_tokens=30\n"}[evidence]
                    proposal = compile_plan(self.study(BASE + different + f'[run]\nkey="{evidence}"\n'))
                before = image(directory)
                with self.assertRaisesRegex(StudyError, "overlapping"):
                    publish(proposal, Mock(side_effect=AssertionError), silent)
                self.assertEqual(image(directory), before)

    def test_serializer_is_verified_and_adapter_label_is_attempt_provenance(self):
        original = compile_plan(self.study())
        directory = original.study.output / original.run_id
        with self.assertRaises(Interrupted):
            publish(original, fake_transport, silent, fault=interrupt("after_admission"))
        mapping = planner.offline_mapping(original.cells[0].request)
        with patch.object(planner, "offline_mapping", return_value=mapping | {"wire": mapping["wire"] | {"extra": 1}}):
            changed = compile_plan(original.study)
            self.assertNotEqual(changed.cells[0].admission.request_digest, original.cells[0].admission.request_digest)
            with self.assertRaisesRegex(StudyError, "overlapping"):
                publish(changed, Mock(side_effect=AssertionError), silent)
            with self.assertRaisesRegex(StudyError, "serialization"):
                resume(self.path, Mock(side_effect=AssertionError), silent)
        with patch.object(planner, "offline_mapping", return_value=mapping | {"adapter": "fixture/2"}):
            labeled = compile_plan(original.study)
            self.assertEqual(labeled.cells[0].admission, original.cells[0].admission)
            self.assertEqual(preview(labeled).comparison.matched, 1)
            resume(self.path, fake_transport, silent)
        self.assertEqual(records(directory, "attempts.jsonl")[0]["adapter"], "fixture/2")

    def test_tampered_journal_plan_is_rejected_before_transport_or_projection(self):
        plan = compile_plan(self.study())
        directory = plan.study.output / plan.run_id
        with self.assertRaises(Interrupted):
            publish(plan, fake_transport, silent, fault=interrupt("after_admission"))
        with connect(directory) as db, db:
            value = json.loads(db.execute("SELECT active FROM jobs").fetchone()[0])
            value["request"]["prompt"] = "altered"
            db.execute("UPDATE jobs SET active=?", (json.dumps(value),))
        before = image(directory)
        with self.assertRaisesRegex(StudyError, "digest"):
            resume(self.path, Mock(side_effect=AssertionError), silent)
        self.assertEqual(image(directory), before)

    def test_saved_operating_policy_is_fingerprinted(self):
        plan = compile_plan(self.study())
        directory = plan.study.output / plan.run_id
        with self.assertRaises(Interrupted):
            publish(plan, fake_transport, silent, fault=interrupt("after_admission"))
        with connect(directory) as db, db:
            saved = json.loads(db.execute("SELECT manifest FROM revisions").fetchone()[0])
            saved["policy"]["operations"]["max_attempts"] = 99
            db.execute("UPDATE revisions SET manifest=?", (json.dumps(saved),))
        with self.assertRaisesRegex(StudyError, "fingerprint"):
            resume(directory, Mock(side_effect=AssertionError), silent)
