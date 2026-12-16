"""Counts and offline diagnostics in skipped-cell summaries."""

from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import re
from unittest import TestCase

from vectorprobe.preflight import groups_by_cause
from vectorprobe.study_commands import CampaignReport, _condition_rows, _plan_summary, _result_summary, _retained_skips


def skip(model, count, *, status="unsupported", reason="No mapping", **cause):
    return dict(provider="example", model=model, status=status, count=count, reason=reason,
                condition={"search": "off", "language": "en", **cause}, cause_axis=list(cause))


class SkipGroupTests(TestCase):
    def test_printed_groups_and_remainders_add_up_to_coverage(self):
        unavailable = [skip("small", 20, reasoning="off", search="on")]
        for index in range(8):
            unavailable.append(skip(f"model-{index}", 40, reasoning="off"))
            unavailable.append(skip(f"other-{index}", 80, status="unverified"))
        for value in ("on", "off"):
            unavailable.append(skip("pending", 40, status="unverified", reasoning=value))
        data = dict(command="validate", study_id="sample", transport="fake", eligible_calls=700, warnings=[],
                    matrix=dict(cells=1760, queries=10, models=22), comparison=dict(new=1760, matched=0, kept=0, upgrades=0),
                    capabilities=dict(supported=700, unsupported=340, unverified=720),
                    groups_by_cause=groups_by_cause(unavailable))
        with redirect_stdout(StringIO()) as out:
            _plan_summary(data, Path("sample.summary.json"))
        text = out.getvalue()
        self.assertIn("  Skipped    340 unsupported cells in 9 groups (largest 5 shown)\n", text)
        self.assertIn("  More       140 unsupported cells in 4 more groups\n", text)
        self.assertIn("  Skipped    720 unverified cells in 10 groups (largest 5 shown)\n", text)
        self.assertTrue(text.endswith("  More       320 unverified cells in 5 more groups\n\n"
                                      "  Details    all groups: sample.summary.json\n"))
        coverage = next(line for line in text.splitlines() if line.strip().startswith("Coverage"))
        for status in ("unsupported", "unverified"):
            expected = int(re.search(rf"(\d+) {status}", coverage)[1])
            block = text.split(f"{status} cells in ", 1)[1].split("  More ", 1)
            shown = re.findall(r"^  Skipped +(\d+) cells? ", block[0], re.MULTILINE)
            self.assertEqual(len(shown), 5)
            remainder = int(block[1].split()[0])
            self.assertEqual(sum(map(int, shown)) + remainder, expected)

    def test_unknown_cause_does_not_imply_any_requested_setting(self):
        items = [skip("a", 1), skip("a", 2, reason="Missing endpoint")]
        self.assertEqual(_condition_rows(groups_by_cause(items)), [
            ("Skipped", "3 unsupported cells in 2 groups (all shown)"),
            ("Skipped", "2 cells   example/a   not supported: Missing endpoint"),
            ("Skipped", "1 cell   example/a   not supported: No mapping"),
        ])

    def test_only_empty_diagnostics_need_the_unidentified_fallback(self):
        for reason in ("", "  ", None):
            with self.subTest(reason=reason):
                rows = _condition_rows(groups_by_cause([skip("a", 1, reason=reason)]))
                self.assertEqual(rows[-1], ("Skipped", "1 cell   example/a   not supported (condition not identified)"))

    def test_merge_preserves_each_distinct_message_and_separates_status_and_value(self):
        items = [skip("a", 2, reason='Keep "this"  spacing.', language="es"),
                 skip("a", 1, reason="Otra razón.", language="es"),
                 skip("a", 1, reason="Otra razón.", language="es"),
                 skip("a", 1, reason="No mapping", language="en"),
                 skip("a", 1, status="unverified", language="es")]
        groups = groups_by_cause(items)
        self.assertEqual(groups[0]["reasons"], ['Keep "this"  spacing.', "Otra razón."])
        self.assertEqual(_condition_rows(groups), [
            ("Skipped", "5 unsupported cells in 2 groups (all shown)"),
            ("Skipped", "4 cells   example/a   language es is not supported"),
            ("Skipped", "1 cell   example/a   language en is not supported"),
            ("Skipped", "1 unverified cell in 1 group (all shown)"),
            ("Skipped", "1 cell   example/a   language es is not yet verified"),
        ])

    def test_retained_cells_exclude_the_proposed_share_of_the_same_condition(self):
        proposed = [skip("a", 2, reasoning="off")]
        campaign = [skip("a", 5, reasoning="off"), skip("b", 1, reasoning="on")]
        retained = _retained_skips(proposed, campaign)
        self.assertEqual([(g["model"], g["count"]) for g in retained], [("a", 3), ("b", 1)])
        self.assertEqual(campaign[0]["count"], 5)

    def render_rejections(self, status, rows):
        request = dict(provider="openai", model="example", web_search=False)
        report = CampaignReport(as_json=False)
        report.data = dict(command="resume", study_id="sample", transport="fake", groups_by_cause=[])
        for row in rows:
            report.record(dict(effective_request=request, language="en", status=status, error_class="terminal", **row))
        issues = list(report.issues.values())
        report.data["results"] = dict(counts={status: len(rows)}, calls=0, stops=[], issues=issues)
        report.directory, report.detail, report.warning = Path("campaign"), None, None
        with redirect_stdout(StringIO()) as out:
            report.show()
        return out.getvalue(), issues

    def test_local_fallback_is_never_quoted_as_a_response(self):
        for status, diagnostic in (("received_error", "Provider returned an error"),
                                   ("refused", "Provider refused the request"),
                                   ("filtered", "Provider filtered the response")):
            with self.subTest(status=status):
                text, issues = self.render_rejections(status, [dict(raw_response={}, raw_issue="Local diagnostic")])
                self.assertIn("example", text)
                self.assertNotIn("provider said:", text)
                self.assertNotIn("Local diagnostic", text)
                self.assertEqual(issues[0]["reason"], diagnostic)

    def test_legacy_responses_with_identical_short_summaries_keep_both_quotes(self):
        messages = ["Unsupported language. " * 6 + tag for tag in ("es", "en")]
        rows = [dict(raw_response={"error": {"message": msg}}, error_message=msg) for msg in messages]
        text, issues = self.render_rejections("received_error", rows)
        self.assertEqual([issue["count"] for issue in issues], [2])
        for message in messages:
            self.assertIn(f'1 cell   openai/example   language = en   (provider said: {json.dumps(message)})', text)

    def test_a_local_filter_label_does_not_become_a_provider_quote(self):
        row = dict(raw_response={"finish_reason": "SAFETY"}, reason="Local filter")
        text, _ = self.render_rejections("filtered", [row])
        self.assertNotIn("provider said:", text)
        text, _ = self.render_rejections("filtered", [dict(row, reason="SAFETY")])
        self.assertIn('provider said: "SAFETY"', text)

    def test_failed_report_write_leaves_no_hidden_groups_or_broken_link(self):
        items = [skip(f"model-{i}", 1, reasoning="on") for i in range(7)]
        for command in ("run", "resume"):
            with self.subTest(command=command):
                data = dict(command=command, study_id="sample", transport="fake", unavailable=items,
                            groups_by_cause=groups_by_cause(items),
                            results=dict(counts={"unsupported": 7}, calls=0, stops=[], issues=items))
                with redirect_stdout(StringIO()) as out:
                    _result_summary(data, Path("campaign"), None, "Results saved. Write failed.")
                text = out.getvalue()
                self.assertNotIn("all groups:", text)
                self.assertIn("Write failed.", text)
                # Run preflight printed five. Resume has no earlier skip summary.
                self.assertEqual(text.count("reasoning on is not supported"), 2 if command == "run" else 7)
                self.assertIn("example/model-6", text)
