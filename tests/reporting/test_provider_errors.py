from contextlib import redirect_stdout
import io
import json
from unittest.mock import Mock, patch

import pyarrow.parquet as pq

from tests.support import BASE, ROW, StudyCase, forbid_provider_key_reads
from tests.support.campaigns import image, records, silent, unpack_campaign
from tests.support.exports import csv_rows, xlsx_rows
from vectorprobe.cli import main
from vectorprobe.evidence.evidence import received_error
from vectorprobe.evidence.location_evidence import location_record
from vectorprobe.evidence.provider_errors import ERROR_FIELDS, reported_error_fields
from vectorprobe.execution.adapter import TransportReceipt
from vectorprobe.execution.runner import publish, resume
from vectorprobe.planning.planner import compile_plan
from vectorprobe.reporting.export_schema import EXPORT_SCHEMA_VERSION
from vectorprobe.reporting.exports import CSV_NULL, export_campaign


MESSAGE = "Output data may contain inappropriate content."
PLAIN = {"error": {"code": 403, "message": MESSAGE, "metadata": {"provider_name": None}}}
UPSTREAM = {"error": {"code": 403, "message": "Upstream error from Alibaba: " + MESSAGE,
                      "metadata": {"provider_name": "Alibaba", "provider_error_code": "data_inspection_failed"}}}
EMBEDDED = {"error": {"code": "image_content_policy_violation", "message": MESSAGE},
            "status": "failed", "error_type": "content_policy_violation"}
FORBIDDEN = {"sdk_error": {"type": "ForbiddenResponseError", "message": "SDK diagnostic"}}


class ProviderErrorTests(StudyCase):
    def test_gateway_shapes_keep_native_values_paths_and_retry_disposition(self):
        for http, body, sdk in ((403, PLAIN, FORBIDDEN), (403, UPSTREAM, FORBIDDEN), (200, EMBEDDED, {})):
            with self.subTest(body=body):
                fields = reported_error_fields("openrouter", body, sdk)
                metadata = body["error"].get("metadata", {})
                self.assertEqual(fields["provider_error_code"], body["error"]["code"])
                self.assertEqual(fields["provider_error_message"], body["error"]["message"])
                self.assertEqual(fields["provider_error_type"], body.get("error_type"))
                self.assertEqual(fields["upstream_provider"], metadata.get("provider_name"))
                self.assertEqual(fields["upstream_error_code"], metadata.get("provider_error_code"))
                self.assertEqual(fields["sdk_error_type"], (sdk.get("sdk_error") or {}).get("type"))
                paths = {key: item["path"] for key, item in fields["provider_error_evidence"].items()}
                self.assertEqual(paths["provider_error_code"], "$.error.code")
                self.assertEqual(paths["provider_error_message"], "$.error.message")
                if http == 200:
                    self.assertEqual(paths["provider_error_type"], "$.error_type")
                    self.assertNotIn("sdk_error_type", paths)
                else:
                    self.assertEqual(paths["upstream_provider"], "$.error.metadata.provider_name")
                    self.assertEqual(paths["sdk_error_type"], "sdk_receipt.sdk_error.type")
                if body is UPSTREAM:
                    self.assertEqual(paths["upstream_error_code"], "$.error.metadata.provider_error_code")
                outcome = received_error("openrouter", http, body)
                self.assertEqual((outcome["status"], outcome["error_class"], outcome["safe_to_retry"]),
                                 ("received_error", "terminal", False))
        ordinary = {"error": {"code": "other", "message": "content_policy_violation"}}
        self.assertEqual(received_error("openrouter", 200, ordinary)["error_class"], "unclassified")
        self.assertEqual(reported_error_fields("openrouter", {}, {"sdk_error": {"message": MESSAGE}}),
                         dict.fromkeys(ERROR_FIELDS))

    def test_direct_providers_use_their_own_error_envelope(self):
        for provider, body, expected in (
            ("openai", {"error": {"type": "invalid_request_error", "code": "007", "message": "  Text  "}},
             ("007", "invalid_request_error", "  Text  ", "$.error.code", "$.error.type")),
            ("anthropic", {"type": "error", "error": {"type": "permission_error", "message": "Denied"}},
             (None, "permission_error", "Denied", None, "$.error.type")),
            ("gemini", {"error": {"code": 403, "message": "Denied", "status": "PERMISSION_DENIED"}},
             (403, "PERMISSION_DENIED", "Denied", "$.error.code", "$.error.status")),
            ("mistral", {"object": "error", "code": 0, "type": "invalid_request", "message": ""},
             (0, "invalid_request", "", "$.code", "$.type")),
            ("xai", {"code": 7, "message": "Denied"}, (7, None, "Denied", "$.code", None)),
        ):
            with self.subTest(provider=provider):
                fields = reported_error_fields(provider, body, {})
                evidence = fields["provider_error_evidence"]
                self.assertEqual((fields["provider_error_code"], fields["provider_error_type"],
                                  fields["provider_error_message"], evidence.get("provider_error_code", {}).get("path"),
                                  evidence.get("provider_error_type", {}).get("path")), expected)
                self.assertIsNone(fields["upstream_provider"])
                self.assertIsNone(fields["sdk_error_type"])

    def test_saved_embedded_error_reprojects_without_modifying_the_journal(self):
        plan = compile_plan(self.study(BASE + ROW))
        directory = plan.study.output / plan.run_id
        with patch("vectorprobe.execution.campaign.EXPORT_SCHEMA_VERSION", 6), \
                patch("vectorprobe.evidence.evidence.embedded_policy_rejection", return_value=False):
            publish(plan, Mock(return_value=TransportReceipt(EMBEDDED, 200)), silent)
        before = image(directory)
        self.assertEqual(records(directory)[0]["error_class"], "unclassified")
        with forbid_provider_key_reads(), redirect_stdout(io.StringIO()):
            self.assertEqual(main(["reproject", str(directory)]), 0)
            projected = image(directory)
            for name, value in before.items():
                if name not in ("results.jsonl", "attempts.jsonl"):
                    self.assertEqual(projected[name], value, name)
            self.assertEqual(main(["reproject", str(directory)]), 0)
            self.assertEqual(image(directory), projected)
            for name in ("attempts.jsonl", "results.jsonl"):
                record, = records(directory, name)
                self.assertEqual(record["provider_error_code"], "image_content_policy_violation")
                self.assertEqual(record["provider_error_type"], "content_policy_violation")
                self.assertIsNone(record["sdk_error_type"])
                self.assertEqual(record.get("outcome", record)["error_class"], "terminal")
                self.assertEqual((record["status"], record["http_status"]), ("received_error", 200))
            old = self.root / "old.parquet"
            export_campaign(directory, old)
            self.assertNotIn("provider_error_code", pq.read_table(old).column_names)
            for ext, reader in (("csv", csv_rows), ("xlsx", xlsx_rows), ("parquet", lambda p: pq.read_table(p).to_pylist())):
                dest = self.root / ("cells." + ext)
                self.assertEqual(main(["export", "--latest-schema", str(directory), str(dest)]), 0)
                row, = reader(dest)
                self.assertEqual(int(row["schema_version"]), EXPORT_SCHEMA_VERSION)
                self.assertEqual((row["provider_error_code"], row["error_class"]), ("image_content_policy_violation", "terminal"))
                self.assertIn(row["upstream_error_code"], (None, CSV_NULL))
                history = json.loads(row["attempts"]) if ext != "parquet" else row["attempts"]
                self.assertEqual(history[0]["provider_error_evidence"], row["provider_error_evidence"])
            self.assertEqual(image(directory), projected)
        never = Mock(side_effect=AssertionError("unexpected dispatch"))
        resume(directory, never, silent, resend=True)
        never.assert_not_called()

    def test_later_answer_keeps_earlier_received_error_only_in_its_attempt(self):
        _, directory = unpack_campaign("gateway-ledger", self.root / "ledger")
        path = self.root / "ledger.parquet"
        export_campaign(directory, path, latest_schema=True)
        row, = (r for r in pq.read_table(path).to_pylist() if r["attempt_count"] == 2)
        first, last = row["attempts"]
        self.assertEqual((first["status"], first["http_status"]), ("received_error", 429))
        self.assertEqual(json.loads(first["provider_error_evidence"])["provider_error_code"],
                         {"path": "$.error.code", "value": 429})
        self.assertTrue(all(row[name] is None and last[name] is None for name in ERROR_FIELDS))

    def test_latest_projection_preserves_an_unverified_historical_search_location(self):
        request = {"web_search": True, "provider": "openai"}
        search = {"scope": "direct", "observed": "not_applicable"}
        fields = location_record(request, None, None, None, search, legacy_campaign=True)
        self.assertEqual(fields["search_location_evidence"]["disposition"], "historical_unverified")
        self.assertIsNone(fields["search_location_profile"])
