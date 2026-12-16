"""Control recovery checks the request identity and the original transport receipt."""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from unittest.mock import Mock, patch

from tests.support import StudyCase, forbid_provider_key_reads
from tests.support.campaigns import Interrupted, image, silent
from tests.support.reasoning import study_text
from tests.execution.test_rejection_messages import ERROR
from vectorprobe.auth.store import CredentialStore
from vectorprobe.cli import main
from vectorprobe.execution.adapter import fake_transport
from vectorprobe.execution.journal import connect
from vectorprobe.execution.runner import publish, resume
from vectorprobe.knowledge import ledger
from vectorprobe.knowledge.evidence import rebuild
from vectorprobe.planning.planner import compile_plan


PILOT = study_text("anthropic", "claude-opus-5-5", [False], 'transport="direct"\n')


def failure(error=ERROR, status=400):
    return dict(transport_mode="direct", receipt="received_error", http_status=status,
                raw_response={"type": "error", "error": error})


def legacy(row):
    return row | {"outcome": "rejected", "control": None}


class ControlRecoveryTests(StudyCase):
    def setUp(self):
        super().setUp()
        self.enterContext(forbid_provider_key_reads())
        self.enterContext(patch("vectorprobe.providers.direct.subprocess.run", side_effect=AssertionError))

    def invoke(self, *args, code=0, **kwargs):
        with redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
            result = main([*map(str, args), "--json"], **kwargs)
        self.assertEqual(result, code, err.getvalue())
        if code == 2:
            return err.getvalue()
        self.assertEqual(err.getvalue(), "")
        return json.loads(out.getvalue())

    def campaign(self, receipt, config=PILOT):
        plan = compile_plan(self.study(config))
        with patch.object(CredentialStore, "read", return_value={"anthropic": "test-only-key"}):
            report = self.invoke("run", self.path, dispatch=Mock(return_value=receipt), code=1)
        return plan.study.output / plan.run_id, report

    def test_recover_controls_is_offline_idempotent_and_preserves_imports_and_campaign(self):
        directory, report = self.campaign(failure(), PILOT + "web_search=[false,true]\n")
        expected = ledger.read()
        self.assertEqual(len(expected), 2)
        ledger.forget(None, None)
        provenance = {"sha256": "1" * 64, "imported_at": "2026-01-01T00:00:00Z"}
        ledger.append([legacy(row) for row in expected], provenance=provenance)
        self.assertTrue(all(g["latest"] is None for g in rebuild(ledger.read()).values()))
        snapshot = image(directory)
        with patch.object(CredentialStore, "read", side_effect=AssertionError):
            for locator, count in ((self.path, 2), (directory, 0)):
                result = self.invoke("knowledge", "recover-controls", locator)
                self.assertEqual(result["campaign"], report["run_id"])
                self.assertEqual((result["verified"], result["recovered"]), (2, count))
        self.assertEqual(ledger.read(), [row | {"imports": [provenance]} for row in expected])
        self.assertEqual(image(directory), snapshot)
        ledger.forget(None, None)
        self.assertEqual(self.invoke("knowledge", "recover-controls", directory)["recovered"], 0)
        self.assertEqual(ledger.read(), [])

    def test_recheck_declines_transient_and_conflicting_receipts(self):
        for i, (error, status) in enumerate(((ERROR, 429), (ERROR, 503), (ERROR | {"param": "unknown"}, 400),
                                            (ERROR | {"param": "max_tokens"}, 400))):
            with self.subTest(status=status, field=error.get("param")):
                directory, _ = self.campaign(failure(error, status), PILOT + f'key="case-{i}"\n')
                rows = [legacy(row) for row in ledger.read()]
                self.assertTrue(rows)
                ledger.forget(None, None)
                ledger.append(rows)
                result = self.invoke("knowledge", "recover-controls", directory)
                self.assertEqual((result["verified"], result["recovered"]), (0, 0))
                self.assertEqual(ledger.read(), rows)
                ledger.forget(None, None)

    def test_mismatched_request_and_conflicting_observations_fail_before_any_repair(self):
        directory, _ = self.campaign(failure(), PILOT + "web_search=[false,true]\n")
        first, second = map(legacy, ledger.read())
        ledger.forget(None, None)
        rows = [first, second | {"model": "different-model"}]
        ledger.append(rows)
        self.assertIn("Conflicting knowledge", self.invoke("knowledge", "recover-controls", directory, code=2))
        self.assertEqual(ledger.read(), rows)
        with connect(directory) as db, db:
            db.execute("UPDATE attempts SET wire='{}'")
        self.assertIn("differs from the saved request", self.invoke("knowledge", "recover-controls", directory, code=2))
        self.assertEqual(ledger.read(), rows)

    def test_fixture_journal_cannot_restore_a_direct_rejection(self):
        plan = compile_plan(self.study(PILOT.replace('transport="direct"', 'transport="fake"')))
        publish(plan, fake_transport, silent)
        self.assertIn("direct campaign", self.invoke("knowledge", "recover-controls", self.path, code=2))
        self.assertEqual(ledger.read(), [])

    def test_saved_classification_alone_cannot_replace_missing_or_contradictory_receipt_fields(self):
        directory, _ = self.campaign(failure(), PILOT + "web_search=[false,true]\n")
        rows = list(map(legacy, ledger.read()))
        ledger.forget(None, None)
        ledger.append(rows)
        with connect(directory) as db, db:
            db.execute("UPDATE attempts SET observation=json_remove(observation, '$.http_status') WHERE attempt_id=?",
                       (rows[0]["receipt"],))
            db.execute("""UPDATE attempts SET observation=json_set(observation, '$.body.error.message', 'Bad request.')
                          WHERE attempt_id=?""", (rows[1]["receipt"],))
        result = self.invoke("knowledge", "recover-controls", directory)
        self.assertEqual((result["verified"], result["recovered"]), (0, 0))
        self.assertEqual(ledger.read(), rows)

    def test_resume_of_an_older_generic_error_is_a_quiet_duplicate(self):
        plan = compile_plan(self.study(PILOT))
        send = Mock(return_value=failure({"type": "invalid_request_error", "message": "Bad request."}))
        with patch.object(CredentialStore, "read", return_value={"anthropic": "test-only-key"}), \
                patch("vectorprobe.execution.attempts.rate_limits.record_route", side_effect=Interrupted), \
                self.assertRaises(Interrupted):
            publish(plan, fake_transport, silent, dispatch=send)
        row, = ledger.read()
        self.assertEqual(row["outcome"], "received_error")
        ledger.forget(None, None)
        ledger.append([legacy(row)])
        with redirect_stderr(StringIO()) as err:
            resume(self.path, fake_transport, silent, dispatch=send)
        self.assertEqual(err.getvalue(), "")
        self.assertEqual(ledger.read(), [legacy(row)])
        self.assertIsNone(next(iter(rebuild(ledger.read()).values()))["latest"])
        send.assert_called_once()

    def test_current_rejection_uses_a_control_diagnostic_in_run_json(self):
        message = ERROR["message"] + " Reference parcel-703."
        directory, report = self.campaign(failure(ERROR | {"message": message}))
        self.assertNotIn("parcel-703", json.dumps(report))
        self.assertNotIn("provider_message", json.dumps(report))
        self.assertEqual(report["results"]["issues"][0]["reason"], "Provider rejected thinking.type=disabled")
        self.assertEqual(ledger.read()[0]["error"]["message"], message)
        self.assertIn("parcel-703", (directory / "results.jsonl").read_text("utf-8"))
