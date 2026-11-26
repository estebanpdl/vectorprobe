import json
from unittest import TestCase

import httpx2

from vectorprobe.providers.capabilities import ANTHROPIC_SEARCH, assess
from vectorprobe.providers.evidence import successful
from vectorprobe.providers.requests import fixture_wire
from vectorprobe.providers.search_evidence import search_evidence
from .test_providers import BODIES, exchange, request


URL = "https://example.org/a?q=%2F&v=2#fragment"
REDIRECT = "https://vertexaisearch.cloud.google.com/grounding-api-redirect/Ab%2Fc?x=1"
MODELS = {"openai": "gpt-6-luna", "anthropic": "claude-haiku-4-5-20251001", "gemini": "gemini-3.5-flash-lite"}


def openai_response():
    cite = {"type": "url_citation", "url": URL, "title": "Tree study", "start_index": 0, "end_index": 5}
    return {"status": "completed", "output": [
        {"type": "web_search_call", "status": "completed", "action": {"type": "search", "query": "trees",
         "sources": [{"url": URL, "type": "url"}, {"url": URL, "title": "second result"}]}},
        {"type": "message", "content": [
            {"type": "output_text", "text": f"See ({URL}).", "annotations": [cite, cite]},
            {"type": "output_text", "text": f" Also {URL}", "annotations": [cite]}]},
        {"type": "web_search_call", "status": "completed", "action": {"type": "open_page", "url": URL}},
    ]}


def anthropic_response():
    cite = {"type": "web_search_result_location", "url": URL, "title": "Tree study", "cited_text": "Daylight",
            "encrypted_index": "fixture-index"}
    return {"id": "message-id", "model": MODELS["anthropic"], "type": "message", "stop_reason": "end_turn",
            "usage": {"server_tool_use": {"web_search_requests": 2}}, "content": [
                {"type": "server_tool_use", "id": "s1", "name": "web_search", "input": {"query": "trees"}},
                {"type": "web_search_tool_result", "tool_use_id": "s1", "content": [
                    {"type": "web_search_result", "url": URL, "title": "Archive"}]},
                {"type": "text", "text": f"See {URL}", "citations": [cite, cite]},
                {"type": "server_tool_use", "id": "s2", "name": "web_search", "input": {"query": "buds"}},
                {"type": "web_search_tool_result", "tool_use_id": "s2", "citations": [cite], "content": {
                    "type": "web_search_tool_result_error", "error_code": "max_uses_exceeded"}},
            ]}


def gemini_response():
    return {"modelVersion": "fixture-revision", "responseId": "fixture-answer", "candidates": [
        {"finishReason": "STOP", "content": {"parts": [{"text": f"Read {URL}"}]}, "groundingMetadata": {
            "webSearchQueries": ["trees", "trees"], "groundingChunks": [
                {"web": {"uri": REDIRECT, "title": "Trees"}}, {"web": {"uri": REDIRECT, "title": "Buds"}}],
            "groundingSupports": [{"segment": {"startIndex": 1, "endIndex": 5, "text": "Read"},
                                   "groundingChunkIndices": [1, 0, 1, 9]}]}},
        {"content": {"parts": [{"text": f"Also {URL}"}]}, "citationMetadata": {
            "citationSources": [{"uri": REDIRECT, "startIndex": 0, "endIndex": 2}]},
         "groundingMetadata": {"webSearchQueries": ["buds"], "groundingChunks": [{"web": {"uri": REDIRECT}}]}},
    ], "usageMetadata": {"totalTokenCount": 21}}


class SearchEvidenceTests(TestCase):
    def test_sdk_pairs_match_saved_http_bodies_and_differ_only_in_search_fields(self):
        cases = {
            "openai": ({"search_context_size": "low"}, {"reasoning_effort": "low"},
                       {"tools": [{"type": "web_search", "search_context_size": "low"}], "tool_choice": "auto",
                        "include": ["web_search_call.action.sources"]}),
            "anthropic": ({"max_uses": 2, "tool_version": ANTHROPIC_SEARCH}, {"temperature": 0.4},
                          {"tools": [{"type": ANTHROPIC_SEARCH, "name": "web_search", "max_uses": 2}],
                           "tool_choice": {"type": "auto"}}),
            "gemini": ({}, {"top_p": 0.5}, {"tools": [{"googleSearch": {}}]}),
        }
        for provider, (options, controls, tool_fields) in cases.items():
            with self.subTest(provider=provider):
                pair = []
                for on in (False, True):
                    changes = {"model": MODELS[provider], "web_search": on, "search_options": options if on else {},
                               "generation": {"max_output_tokens": 43, **controls}}
                    req = request(provider, **changes)
                    self.assertEqual(assess(req)[0], "supported")
                    receipt, calls = exchange(provider, lambda _: httpx2.Response(200, json=BODIES[provider]), **changes)
                    self.assertEqual(len(calls), 1)
                    body = json.loads(calls[0].content)
                    self.assertEqual(body, fixture_wire(req))
                    self.assertEqual(receipt["raw_request"], body)
                    self.assertEqual(receipt["search_requested"], on)
                    self.assertEqual((receipt["transport_mode"], receipt["search"]["scope"]), ("fake", "offline"))
                    self.assertEqual(receipt["search"]["sent"], on)
                    self.assertEqual(receipt["status"], "answered")
                    pair.append((str(calls[0].url), body))
                (off_endpoint, off), (on_endpoint, enabled) = pair
                self.assertFalse(tool_fields.keys() & off.keys())
                self.assertEqual((on_endpoint, enabled), (off_endpoint, off | tool_fields))

    def test_openai_order_spans_duplicates_and_off_condition_call(self):
        body = openai_response()
        outcome = successful("openai", body, False)
        search = outcome["search_evidence"]
        self.assertEqual((outcome["status"], search["observed"], search["off_condition_evidence"]),
                         ("answered", "used", True))
        occurrences = search["occurrences"]
        self.assertEqual([x["kind"] for x in occurrences],
                         ["source", "source", "text_url", "citation", "citation", "text_url", "citation", "source"])
        self.assertEqual([x["url"] for x in occurrences], [URL] * 8)
        self.assertEqual(occurrences[3]["span"], {"start_index": 0, "end_index": 5})
        self.assertEqual(occurrences[3]["raw"], occurrences[4]["raw"])
        self.assertNotEqual(occurrences[3]["path"], occurrences[4]["path"])
        self.assertEqual(search["signals"][0]["raw"]["action"]["query"], "trees")

    def test_gemini_omitted_generation_matches_the_sdk_and_explicit_tool_error_survives(self):
        body = {"candidates": [{"finishReason": "STOP", "content": {"parts": [
            {"text": "Partial"}, {"toolResponse": {"toolType": "GOOGLE_SEARCH_WEB", "response": {
                "error": {"code": "offline_failure"}, "uri": REDIRECT}}}]}}]}
        for enabled in (False, True):
            changes = dict(model=MODELS["gemini"], web_search=enabled, generation={}, system_prompt=None)
            receipt, _ = exchange("gemini", lambda _: httpx2.Response(200, json=body), **changes)
            self.assertEqual(fixture_wire(request("gemini", **changes)), receipt["raw_request"])
            self.assertEqual(receipt["raw_request"]["generationConfig"], {})
            self.assertEqual((receipt["answer"], receipt["search"]["observed"]), ("Partial", "failed"))
            self.assertEqual(receipt["search"]["occurrences"][0]["url"], REDIRECT)

    def test_attribution_without_a_call_is_visible_without_claiming_execution(self):
        body = openai_response()
        body["output"] = [body["output"][1]]
        search = search_evidence("openai", body, False)
        self.assertEqual(search["observed"], "unknown")
        self.assertTrue(search["off_condition_evidence"])

    def test_anthropic_keeps_answer_error_citations_on_every_block_and_zero_usage(self):
        body = anthropic_response()
        outcome = successful("anthropic", body, False)
        search = outcome["search_evidence"]
        self.assertEqual((outcome["status"], outcome["answer"], search["observed"], search["off_condition_evidence"]),
                         ("answered", f"See {URL}", "failed", True))
        self.assertEqual([x["kind"] for x in search["occurrences"]],
                         ["source", "text_url", "citation", "citation", "citation"])
        failure, = [s for s in search["signals"] if s["state"] == "failed"]
        self.assertEqual(failure["raw"]["content"]["error_code"], "max_uses_exceeded")
        no_answer = body | {"content": [body["content"][-1]]}
        self.assertEqual(successful("anthropic", no_answer, True)["status"], "tool_error")
        zero = BODIES["anthropic"] | {"usage": {"server_tool_use": {"web_search_requests": 0}}}
        self.assertEqual(search_evidence("anthropic", zero, True)["observed"], "not_used")

    def test_gemini_preserves_candidates_redirects_query_repetitions_and_support_indices(self):
        outcome = successful("gemini", gemini_response(), False)
        search = outcome["search_evidence"]
        self.assertEqual((outcome["answer"], search["observed"], search["off_condition_evidence"]),
                         (f"Read {URL}", "used", True))
        cites = [x for x in search["occurrences"] if x["kind"] == "citation"]
        self.assertEqual([x["url"] for x in cites], [REDIRECT, REDIRECT, REDIRECT, None, REDIRECT])
        self.assertEqual([x["source_index"] for x in cites[:4]], [1, 0, 1, 9])
        self.assertEqual(cites[0]["span"], {"startIndex": 1, "endIndex": 5, "text": "Read"})
        self.assertEqual(cites[0]["title"], "Buds")
        self.assertIn("candidates[1]", cites[-1]["path"])
        self.assertEqual([s["raw"] for s in search["signals"] if s["type"] == "webSearchQuery"],
                         ["trees", "trees", "buds"])
        self.assertEqual([x["url"] for x in search["occurrences"] if x["kind"] == "source"], [REDIRECT] * 3)

    def test_links_and_missing_grounding_do_not_establish_use(self):
        bodies = {"openai": {"status": "completed", "output": [{"type": "message", "content": [
                  {"type": "output_text", "text": URL}]}]},
                  "anthropic": {"content": [{"type": "text", "text": URL}]},
                  "gemini": {"candidates": [{"content": {"parts": [{"text": URL}]}, "groundingMetadata": {
                      "webSearchQueries": [], "groundingChunks": [{"retrievedContext": {"uri": URL}}]}}]}}
        for provider, body in bodies.items():
            with self.subTest(provider=provider):
                search = search_evidence(provider, body, True)
                self.assertEqual(search["observed"], "not_used" if provider == "openai" else "unknown")
                self.assertEqual(search["occurrences"][0]["kind"], "text_url")
        self.assertEqual(search_evidence("gemini", BODIES["gemini"], False)["observed"], "unknown")
        partial = {"status": "completed", "output": [{"type": "message", "content": "missing parts"}]}
        self.assertEqual(search_evidence("openai", partial, False)["observed"], "unknown")
        empty_entry = {"candidates": [{"groundingMetadata": {"searchEntryPoint": {"renderedContent": ""}}}]}
        self.assertEqual(search_evidence("gemini", empty_entry, True)["observed"], "unknown")

    def test_partial_malformed_content_keeps_search_and_uncharged_rules_stay_scoped(self):
        body = openai_response()
        body["output"].append({"type": "message", "content": None})
        receipt, _ = exchange("openai", lambda _: httpx2.Response(200, json=body), model=MODELS["openai"], web_search=True)
        self.assertEqual((receipt["status"], receipt["search"]["observed"]), ("parse_error", "used"))
        self.assertEqual(receipt["raw_response"], body)
        error = {"error": {"code": 500, "status": "INTERNAL"}}
        receipt, _ = exchange("gemini", lambda _: httpx2.Response(500, json=error), model=MODELS["gemini"], web_search=True)
        self.assertEqual(receipt["status"], "received_error")
        self.assertFalse(receipt["safe_to_retry"])
        self.assertIsNone(receipt["billing_evidence"])
