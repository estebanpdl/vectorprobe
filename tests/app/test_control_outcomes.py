"""Follow one offline rejection through dispatch, exports and both reader views."""

from contextlib import redirect_stderr, redirect_stdout
from importlib.util import find_spec
from io import StringIO
import json
from pathlib import Path
import sys
from unittest import skipUnless
from unittest.mock import patch

import pyarrow.parquet as pq

from tests.network_guard import sitecustomize
from tests.support import StudyCase, forbid_provider_key_reads
from tests.support.exports import csv_rows, xlsx_rows
from tests.support.reader import APP
from tests.support.reasoning import study_text
from vectorprobe.cli import main
from vectorprobe.execution.adapter import TransportReceipt, fake_transport


CONTROL = "completion_args.reasoning_effort"
ERROR = dict(param=CONTROL, code="unsupported_parameter", type="invalid_request_error",
             message='  Unsupported value "none".\nDétail — try the default.  ')


class ControlOutcomeTests(StudyCase):
    def command(self, *args, code=0, transport=fake_transport):
        with redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err, forbid_provider_key_reads():
            rc = main([*map(str, args), "--json"], transport=transport)
        self.assertEqual(rc, code, err.getvalue())
        return json.loads(out.getvalue())

    def campaign(self):
        self.write(study_text("mistral", "example-reasoner", [False, True], "repetitions=2\n"))
        sent = []

        def reply(wire):
            effort = wire["completion_args"]["reasoning_effort"]
            sent.append(effort)
            return TransportReceipt(ERROR, 400) if effort == "none" else fake_transport(wire)

        report = self.command("run", self.path, code=1, transport=reply)
        self.assertEqual(sent, ["none", "high", "high"])
        self.assertEqual(report["results"]["counts"], {"answered": 2, "received_error": 1, "unsupported": 1})
        self.assertEqual(self.command("knowledge", "show")["observations"], 0)
        (self.root / "exports").mkdir()
        return Path(report["results"]["files"]["results.jsonl"])

    def export(self, suffix):
        path = self.root / "exports" / f"pilot.{suffix}"
        self.command("export", self.path, path)
        return path

    def test_all_cells_settle_and_only_the_rejected_row_has_the_provider_error(self):
        path = self.campaign()
        report = self.command("resume", self.path, code=1, transport=lambda _: self.fail("unexpected retry"))
        self.assertEqual(report["results"]["calls"], 0)
        formats = {
            "projection": [json.loads(line) for line in path.read_text("utf-8").splitlines()],
            "csv": [{k: None if v == r"\N" else v for k, v in row.items()} for row in csv_rows(self.export("csv"))],
            "xlsx": xlsx_rows(self.export("xlsx")),
            "parquet": pq.read_table(self.export("parquet")).to_pylist(),
        }
        for label, rows in formats.items():
            with self.subTest(format=label):
                self.assertEqual(len(rows), 4)
                error, = [row for row in rows if row["status"] == "received_error"]
                held, = [row for row in rows if row["status"] == "unsupported"]
                self.assertEqual(int(error["http_status"]), 400)
                self.assertEqual(int(held["attempt_count"]), 0)
                self.assertIsNone(held["attempt_id"])
                self.assertEqual(held["capability_reason"], f"{CONTROL} unsupported in campaign attempt {error['attempt_id']}")
                for row in rows:
                    for key in ("code", "type", "message"):
                        self.assertEqual(row[f"provider_error_{key}"], ERROR[key] if row is error else None)

    @skipUnless(find_spec("streamlit"), "requires the app extra")
    def test_coverage_and_read_link_the_hold_to_the_error_by_condition_and_attempt(self):
        from streamlit.testing.v1 import AppTest

        self.campaign()
        rows = pq.read_table(self.export("parquet")).to_pylist()
        error, = [row for row in rows if row["status"] == "received_error"]
        reference = f"Rejected attempt · {error['attempt_id'][:12]}"
        coverage = AppTest.from_string(f"""
from pathlib import Path
from vectorprobe.app.data import load_study
from vectorprobe.app.views.coverage import show
show(load_study(Path({str(self.root)!r})), lambda link: None, True)
""", default_timeout=10)
        with sitecustomize.loopback_tcp():
            coverage.run()
        self.assertFalse(coverage.exception)
        row = coverage.dataframe[0].value.iloc[0]
        self.assertEqual(row["EN −/−"], "RH")
        self.assertEqual(row["EN −/+"], "●●")
        for rep in ("1", "2"):
            app = AppTest.from_file(str(APP / "reader.py"), default_timeout=10)
            app.query_params.update({"rep": rep})
            with sitecustomize.loopback_tcp(), patch.object(sys, "argv", [str(APP / "reader.py"), str(self.root)]):
                app.run()
            self.assertFalse(app.exception)
            texts = [item.value for item in app.text]
            labels = [item.value for item in app.markdown]
            self.assertIn(reference, texts)
            self.assertIn(f"Control · {CONTROL}", texts)
            self.assertTrue(any("Supported (answered)" in value for value in labels))
            if rep == "1":
                self.assertIn("**R Rejected**", labels)
                self.assertIn("HTTP 400 · invalid_request_error · unsupported_parameter", texts)
                self.assertIn("Attempts · 1", texts)
            else:
                self.assertIn("**H Held in campaign**", labels)
                self.assertIn("Attempts · 0", texts)
                self.assertIn(f"Held by attempt · {error['attempt_id']}", texts)
                self.assertFalse(any("HTTP 400" in value for value in texts))

    @skipUnless(find_spec("streamlit"), "requires the app extra")
    def test_legacy_gaps_and_unrelated_errors_remain_distinct(self):
        from vectorprobe.app.data import _link_holds
        from vectorprobe.app.presentation import outcome_key

        attempt = "0" * 64
        plain = dict(status="unsupported", run_id="old", attempt_id=None, capability_reason="Historical exclusion")
        held = dict(plain, capability_reason=f"{CONTROL} unsupported in campaign attempt {attempt}")
        unrelated = dict(status="received_error", run_id="other", attempt_id=attempt,
                         error_class="terminal", provider_error_code="bad_request")
        _link_holds([plain, held, unrelated])
        self.assertEqual(outcome_key(plain), "unsupported")
        self.assertEqual(outcome_key(held), "held")
        self.assertEqual(outcome_key(unrelated), "received_error")
        self.assertEqual(outcome_key(dict(unrelated, provider_error_code="unsupported_parameter")), "rejected")
        self.assertEqual(outcome_key(dict(unrelated, error_class="retryable", provider_error_code="unsupported_value")),
                         "received_error")
