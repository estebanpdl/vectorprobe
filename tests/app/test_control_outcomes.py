"""Follow offline control outcomes through dispatch, exports and both reader views."""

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
from vectorprobe.reporting.export_schema import EXPORT_SCHEMA_VERSION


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

    def thinking_campaign(self):
        self.write(study_text("anthropic", "example-model", [False, True], """
web_search = [true]
[defaults.generation]
max_output_tokens = 4096
[providers.anthropic.model_settings."example-model".rules]
off_search = "between_tools"
on = "adaptive"
"""))

        def reply(wire):
            text = "Checking another result." if wire["thinking"]["type"] == "between_tools" else "Summary."
            body = fake_transport(wire)
            body["content"].insert(0, {"type": "thinking", "thinking": text, "signature": "private-signature"})
            return body

        report = self.command("run", self.path, transport=reply)
        self.assertEqual(report["results"]["counts"], {"answered": 2})
        (self.root / "exports").mkdir()
        return self.export("parquet")

    def test_between_tools_blocks_stay_on_the_off_row_and_out_of_the_answer(self):
        rows = pq.read_table(self.thinking_campaign()).to_pylist()
        off, = [row for row in rows if not row["reasoning_requested"]]
        self.assertEqual(off["reasoning_condition"], "off")
        self.assertEqual(json.loads(off["reasoning_controls_sent"]), {"thinking.type": "between_tools"})
        self.assertEqual(off["answer"], "Offline fixture response.")
        self.assertTrue(off["reasoning_off_condition_evidence"])
        self.assertEqual(off["reasoning_kind"], "between_tools")
        self.assertEqual(off["reasoning_text"], "Checking another result.")
        self.assertEqual(off["reasoning_blocks"], [
            dict(path="$.content[0].thinking", kind="between_tools", text=off["reasoning_text"]),
            dict(path="$.content[0].signature", kind="encrypted-redacted", text=None),
        ])
        self.assertEqual(off["attempts"][0]["reasoning_blocks"], off["reasoning_blocks"])
        on, = [row for row in rows if row["reasoning_requested"]]
        self.assertEqual((on["reasoning_kind"], on["reasoning_text"]), ("summary", "Summary."))

    @skipUnless(find_spec("streamlit"), "requires the app extra")
    def test_reader_keeps_tool_updates_under_reasoning_off(self):
        from streamlit.testing.v1 import AppTest

        self.thinking_campaign()
        app = AppTest.from_file(str(APP / "reader.py"), default_timeout=10)
        app.query_params.update({"axis": "reasoning", "reasoning": "off"})
        with sitecustomize.loopback_tcp(), patch.object(sys, "argv", [str(APP / "reader.py"), str(self.root)]):
            app.run()
        self.assertFalse(app.exception)
        text = [item.value for item in app.markdown]
        split = text.index("### Reasoning on")
        self.assertIn("### Reasoning off", text[:split])
        self.assertIn("Checking another result.", text[:split])
        self.assertNotIn("Checking another result.", text[split:])
        self.assertIn("Summary.", text[split:])
        labels = [item.label for item in app.expander]
        self.assertEqual(sum(label.startswith("Updates between tool calls") for label in labels), 1)
        self.assertEqual(sum(label.startswith("Provider reasoning") for label in labels), 1)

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
                if label != "projection":
                    self.assertEqual(int(held["schema_version"]), EXPORT_SCHEMA_VERSION)
                self.assertEqual(error["rejected_control"], CONTROL)
                self.assertIsNone(error["held_by_attempt_id"])
                self.assertEqual(held["held_by_attempt_id"], error["attempt_id"])
                self.assertEqual(held["held_control"], CONTROL)
                self.assertIsNone(held["rejected_control"])
                self.assertEqual(held["capability_reason"], f"{CONTROL} unsupported in campaign attempt {error['attempt_id']}")
                for row in rows:
                    for key in ("code", "type", "message"):
                        self.assertEqual(row[f"provider_error_{key}"], ERROR[key] if row is error else None)

    @skipUnless(find_spec("streamlit"), "requires the app extra")
    def test_coverage_and_read_link_the_hold_to_the_error_by_condition_and_attempt(self):
        from streamlit.testing.v1 import AppTest
        from vectorprobe.app.presentation import OUTCOMES
        from vectorprobe.app.views.coverage import _style_for, _themes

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
        grid = coverage.dataframe[0]
        row = grid.value.iloc[0]
        self.assertEqual(row["EN −/−"], "RH")
        self.assertEqual(row["EN −/+"], "●●")
        legend = next(item.value for item in coverage.markdown if "Provider default" in item.value)
        self.assertIn(":green[●] Answer returned", legend)
        self.assertIn(":red[R] Rejected", legend)
        self.assertIn(":orange[H] Held in campaign", legend)
        for mode in ("light", "dark"):
            palette = _themes()[mode]
            with self.subTest(mode=mode):
                self.assertEqual(_style_for(OUTCOMES["answered"], palette), f"color: {palette['greenTextColor']}")
                self.assertEqual(
                    _style_for(OUTCOMES["rejected"], palette),
                    f"color: {palette['redTextColor']}; background-color: {palette['redBackgroundColor']}",
                )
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
            self.assertIn(":small[:gray[:green[●] Answer returned]]", labels)
            if rep == "1":
                self.assertIn("**:red[R] Rejected**", labels)
                self.assertIn("HTTP 400 · invalid_request_error · unsupported_parameter", texts)
                self.assertIn("Attempts · 1", texts)
            else:
                self.assertIn("**:orange[H] Held in campaign**", labels)
                self.assertIn("Attempts · 0", texts)
                self.assertIn(f"Held by attempt · {error['attempt_id']}", texts)
                self.assertFalse(any("HTTP 400" in value for value in texts))

    @skipUnless(find_spec("streamlit"), "requires the app extra")
    def test_lone_errors_use_the_runner_decision_including_message_and_sent_parameters(self):
        from vectorprobe.app.data import load_study
        from vectorprobe.app.presentation import OUTCOMES, outcome_key

        for index, (body, control) in enumerate((
            ({"message": "Unsupported reasoning_effort."}, "reasoning_effort"),
            ({"code": "unsupported_reasoning_effort", "message": "Invalid."}, "reasoning_effort"),
            ({"code": "reasoning_effort_unsupported", "message": "Invalid."}, "reasoning_effort"),
            ({"code": "unsupported_value", "param": "temperature", "message": "Invalid."}, None),
        )):
            with self.subTest(error=body):
                self.write(study_text("mistral", "example-reasoner", [False], f'key="case-{index}"\n'))
                report = self.command("run", self.path, code=1, transport=lambda wire: TransportReceipt(body, 400))
                self.assertEqual(report["results"]["counts"], {"received_error": 1})
                root = self.root / str(index)
                (root / "exports").mkdir(parents=True)
                self.command("export", self.path, root / "exports" / "one.parquet")
                (take,), = load_study(root).takes.values()
                self.assertEqual(take.cell["rejected_control"], control)
                self.assertEqual(OUTCOMES[outcome_key(take.cell)].glyph, "R" if control else "✕")

    @skipUnless(find_spec("streamlit"), "requires the app extra")
    def test_old_export_read_and_latest_schema_rebuild_use_the_same_hold(self):
        from vectorprobe.app.data import load_study
        from vectorprobe.app.presentation import outcome_key

        with patch("vectorprobe.execution.campaign.EXPORT_SCHEMA_VERSION", 11):
            self.campaign()
        path = self.export("parquet")
        self.assertNotIn("held_by_attempt_id", pq.read_schema(path).names)
        self.assertEqual({outcome_key(t[0].cell) for t in load_study(self.root).takes.values()},
                         {"answered", "rejected", "held"})
        latest = self.root / "latest"
        (latest / "exports").mkdir(parents=True)
        output = latest / "exports" / "cells.parquet"
        self.command("export", self.path, output, "--latest-schema")
        table = pq.read_table(output)
        self.assertEqual(table["schema_version"].to_pylist(), [EXPORT_SCHEMA_VERSION] * 4)
        # Changing the display text cannot create or remove a structured hold.
        for name in ("reason", "capability_reason"):
            table = table.set_column(table.schema.get_field_index(name), name, [["different"] * 4])
        pq.write_table(table, output)
        rows = {outcome_key(t[0].cell): t[0].cell for t in load_study(latest).takes.values()}
        self.assertEqual(rows["held"]["held_by_attempt_id"], rows["rejected"]["attempt_id"])
        self.assertEqual(rows["held"]["held_control"], CONTROL)

    @skipUnless(find_spec("streamlit"), "requires the app extra")
    def test_legacy_gaps_and_unrelated_errors_remain_distinct(self):
        from vectorprobe.app.data import _link_legacy_holds
        from vectorprobe.app.presentation import outcome_key

        attempt = "0" * 64
        plain = dict(status="unsupported", run_id="old", attempt_id=None, capability_reason="Historical exclusion")
        held = dict(plain, capability_reason=f"{CONTROL} unsupported in campaign attempt {attempt}")
        unrelated = dict(status="received_error", run_id="other", attempt_id=attempt,
                         error_class="terminal", provider_error_code="bad_request")
        _link_legacy_holds([plain, held, unrelated])
        self.assertEqual(outcome_key(plain), "unsupported")
        self.assertEqual(outcome_key(held), "held")
        self.assertEqual(outcome_key(unrelated), "received_error")
        self.assertEqual(outcome_key(dict(unrelated, provider_error_code="unsupported_parameter")), "received_error")
        self.assertEqual(outcome_key(dict(unrelated, error_class="retryable", provider_error_code="unsupported_value")),
                         "received_error")
