import csv
import json
import os
from unittest import TestCase
from unittest.mock import patch
from zipfile import ZipFile

import pyarrow.parquet as pq

from vectorprobe.execution.adapter import fake_transport
from vectorprobe.reporting.export_schema import SOURCE_COLUMNS
from vectorprobe.reporting.export_sources import source_projection
from vectorprobe.reporting.exports import CSV_NULL, export_campaign, sources_path
from vectorprobe.planning.planner import compile_plan
from vectorprobe.providers.search_evidence import search_evidence
from vectorprobe.execution.runner import publish
from tests.support import StudyCase, forbid_provider_key_reads
from tests.support.campaigns import image, records, silent
from tests.support.exports import csv_rows, xlsx_cells, xlsx_rows
from tests.support.search import openai_response


def from_body(provider, body):
    return source_projection({"provider": provider, "search": search_evidence(provider, body, True),
                              "raw_response": body, "reasoning": {"requested": "on"}})


class SourceClassificationTests(TestCase):
    def test_gemini_grounding_supports_are_candidate_local_and_keep_redirects(self):
        link = "https://vertexaisearch.cloud.google.com/redirect/123?x=1"
        alternate = "https://www.google.com/url?x=other"
        body = {"candidates": [
            {"groundingMetadata": {"groundingChunks": [{"web": {"uri": alternate, "title": "First article"}}]}},
            {"groundingMetadata": {"groundingChunks": [{"web": {"uri": link, "title": "WWW.News.Example"}},
                                                       {"web": {"uri": alternate, "domain": "www.other.example",
                                                                "title": "Other article"}}],
                                   "groundingSupports": [{"groundingChunkIndices": [0, 0], "segment": {"text": "A"}}],
                                   "searchEntryPoint": {"renderedContent": "https://www.google.com/search?q=widget"}}}
        ]}
        fields, rows = from_body("gemini", body)
        self.assertEqual([(r["url"], r["kind"], r["domain"]) for r in rows],
                         [(alternate, "search_result", "other.example"), (link, "cited", "news.example")])
        self.assertEqual(rows[1]["title"], "WWW.News.Example")
        self.assertEqual(fields["source_domains"], "other.example\nnews.example")
        self.assertEqual(rows[1]["path"], "$.candidates[1].groundingMetadata.groundingSupports[0].groundingChunkIndices[0]")
        self.assertEqual([r["rank"] for r in rows], [1, 2])
        self.assertEqual(fields["source_count"], 2)
        self.assertEqual(fields["source_urls"], alternate + "\n" + link)
        self.assertEqual(len(fields["search_occurrences"]), 6)
        self.assertEqual(fields["search_occurrences"][1]["source_kind"], "unknown")

    def test_provider_annotations_require_answer_evidence(self):
        article, other = "https://www.news.example/a", "https://news.example/b"
        for provider in ("openrouter", "openai"):
            annotations = [{"type": "url_citation", "url": article, "start_index": 1, "end_index": 3}]
            if provider == "openrouter":
                annotations.append({"type": "url_citation", "url": other, "uncited": True,
                                    "start_index": 0, "end_index": 0})
            body = {"output": [{"type": "web_search_call", "action": {"sources": [{"url": article}, {"url": other}]}},
                               {"type": "message", "content": [{"type": "output_text", "annotations": annotations}]}]}
            fields, rows = from_body(provider, body)
            self.assertEqual([r["kind"] for r in rows], ["cited", "search_result"])
            self.assertIn("annotations", rows[0]["path"])
            self.assertEqual(fields["source_domains"], "news.example")
            self.assertEqual(fields["source_urls"].splitlines(), [article, other])
            self.assertEqual(fields["source_kinds"].splitlines(), ["cited", "search_result"])
            self.assertEqual((fields["source_count"], fields["cited_count"], fields["media_count"]), (2, 1, 0))
        body = {"content": [{"type": "web_search_tool_result", "content": [{"type": "web_search_result", "url": article}]},
                            {"type": "text", "text": "Result", "citations": [{"type": "web_search_result_location",
                                                                             "url": article, "title": "Article"}]}]}
        _, rows = from_body("anthropic", body)
        self.assertEqual([(r["kind"], r["title"]) for r in rows], [("cited", "Article")])

    def test_xai_distinguishes_tool_and_answer_roles_and_spans(self):
        all_urls = ["https://news.example/" + str(i) for i in range(3)]
        body = {"citations": all_urls[:2], "outputs": [
            {"message": {"role": "ROLE_TOOL", "citations": [{"web_citation": {"url": all_urls[0]}}]}},
            {"message": {"role": "ROLE_ASSISTANT", "citations": [
                {"start_index": 0, "end_index": 4, "web_citation": {"url": all_urls[1]}},
                {"web_citation": {"url": all_urls[2]}}]}}]}
        fields, rows = from_body("xai", body)
        self.assertEqual([r["kind"] for r in rows], ["search_result", "cited", "unknown"])
        self.assertEqual(fields["search_occurrences"][2]["source_kind"], "search_result")

    def test_mistral_serialized_tool_output_recovers_titles_and_media(self):
        article = "https://publisher.example/a"
        image = "https://cdn.example/image-without-extension"
        thumbnail = "https://imgs.search.brave.com/thumb"
        result = json.dumps({"a": {"url": article, "title": "Article",
                                   "metadata": {"favicon": image}, "thumbnail": thumbnail}},
                            separators=(",", ":"))
        body = {"outputs": [{"type": "tool.execution", "name": "web_search", "info": {"result": result}},
                            {"type": "message.output", "content": [{"type": "tool_reference", "url": article}]}]}
        fields, rows = from_body("mistral", body)
        self.assertEqual([(r["url"], r["kind"], r["title"]) for r in rows],
                         [(article, "cited", "Article"), (image, "media", None), (thumbnail, "media", "Article")])
        self.assertEqual((fields["source_count"], fields["cited_count"], fields["media_count"]), (3, 1, 2))
        self.assertEqual(fields["source_kinds"].splitlines(), ["cited", "media", "media"])
        self.assertEqual(fields["source_domains"].splitlines(), ["publisher.example", "cdn.example", "imgs.search.brave.com"])

    def test_missing_and_empty_evidence_and_unknown_fields(self):
        result = {"provider": "openrouter", "search": {}}
        fields, rows = source_projection(result)
        counts = ("source_count", "cited_count", "media_count")
        self.assertEqual([fields[key] for key in counts], [None, None, None])
        self.assertIsNone(fields["source_kinds"])
        self.assertEqual(rows, [])
        result["search"]["occurrences"] = []
        fields, rows = source_projection(result)
        self.assertEqual([fields[key] for key in counts], [0, 0, 0])
        self.assertIsNone(fields["source_kinds"])
        result["search"]["occurrences"] = [{"kind": "source", "path": "$.future", "url": "https://new.example/a"},
                                             {"kind": "source", "path": "$.broken", "url": "https://[broken"}]
        fields, rows = source_projection(result)
        self.assertEqual(len(fields["search_occurrences"]), 2)
        self.assertEqual([(r["kind"], r["domain"]) for r in rows], [("unknown", "new.example")])
        self.assertEqual(fields["source_kinds"], "unknown")


class SourceFileTests(StudyCase):
    def test_empty_source_files_have_all_columns(self):
        plan = compile_plan(self.study())
        publish(plan, fake_transport, silent)
        headers = [c.name for c in SOURCE_COLUMNS]
        for ext in ("csv", "xlsx", "parquet"):
            main = self.root / ("empty." + ext)
            export_campaign(self.path, main)
            companion = sources_path(main)
            if ext == "parquet":
                table = pq.read_table(companion)
                self.assertEqual(table.column_names, headers)
                self.assertEqual(table.num_rows, 0)
            elif ext == "xlsx":
                with ZipFile(companion) as book:
                    names, = xlsx_cells(book)
                self.assertEqual(list(names.values()), headers)
            else:
                with companion.open(encoding="utf-8", newline="") as file:
                    names, = csv.reader(file)
                self.assertEqual(names, headers)

    def test_companions_repeat_deterministically_and_match_main(self):
        plan = compile_plan(self.study())
        directory = plan.study.output / plan.run_id
        publish(plan, lambda wire: openai_response(), silent)
        journal, = records(directory)
        before = image(directory)
        expected = source_projection(journal)[1]
        self.assertTrue(expected)
        text_keys = [c.name for c in SOURCE_COLUMNS]
        with forbid_provider_key_reads():
            for ext, read in (("csv", csv_rows), ("xlsx", xlsx_rows), ("parquet", lambda p: pq.read_table(p).to_pylist())):
                main = self.root / ("study.with.dots." + ext)
                companion = self.root / ("study.with.dots.sources." + ext)
                self.assertEqual(sources_path(main), companion)
                self.assertEqual(export_campaign(self.path, main), 1)
                first = (main.read_bytes(), companion.read_bytes())
                self.assertEqual(export_campaign(directory, main), 1)
                self.assertEqual(first, (main.read_bytes(), companion.read_bytes()))
                summary, = read(main)
                rows = read(companion)
                self.assertEqual(int(summary["source_count"]), len(rows))
                self.assertEqual(summary["source_urls"].splitlines(), [r["url"] for r in rows])
                kinds = [r["kind"] for r in rows]
                self.assertEqual(summary["source_kinds"].splitlines(), kinds)
                self.assertEqual(int(summary["cited_count"]), kinds.count("cited"))
                self.assertEqual(int(summary["media_count"]), kinds.count("media"))
                for actual, source in zip(rows, expected, strict=True):
                    self.assertEqual(list(actual), text_keys)
                    for field in SOURCE_COLUMNS:
                        value = actual[field.name]
                        if value == CSV_NULL:
                            value = None
                        elif value is not None and field.kind == "int":
                            value = int(value)
                        elif value is not None and field.kind == "bool" and isinstance(value, str):
                            value = value == "true"
                        self.assertEqual(value, source[field.name], field.name)
                    self.assertEqual([actual[k] for k in ("run_id", "job_id", "attempt_id")],
                                     [summary[k] for k in ("run_id", "job_id", "attempt_id")])
        self.assertEqual(image(directory), before)

    def test_failure_publishing_main_restores_previous_companion(self):
        plan = compile_plan(self.study())
        publish(plan, lambda wire: openai_response(), silent)
        main = self.root / "saved.csv"
        companion = sources_path(main)
        main.write_bytes(b"previous cells")
        companion.write_bytes(b"previous sources")
        replace = os.replace
        def interrupt(src, dst):
            if dst == main:
                raise PermissionError("Workbook is open")
            replace(src, dst)
        with patch("vectorprobe.exports.os.replace", side_effect=interrupt), self.assertRaises(PermissionError):
            export_campaign(self.path, main)
        self.assertEqual(main.read_bytes(), b"previous cells")
        self.assertEqual(companion.read_bytes(), b"previous sources")
