import json
from unittest import TestCase

import httpx2

from vectorprobe.accounting.usage import search_usage
from vectorprobe.providers.capabilities import ANTHROPIC_SEARCH, assess
from vectorprobe.evidence.evidence import successful
from vectorprobe.providers.requests import fixture_wire
from vectorprobe.evidence.search_evidence import reported_search_queries, search_evidence
from tests.support.providers import BODIES, exchange, request
from tests.support.search import MODELS, REDIRECT, URL, anthropic_response, gemini_response, openai_response


def xai_call(arguments, *, name="web_search", identity="call"):
    return {"id": identity, "type": "TOOL_CALL_TYPE_WEB_SEARCH_TOOL",
            "function": {"name": name, "arguments": arguments}}


class SearchQueryTests(TestCase):
    def test_reported_search_queries_by_provider(self):
        query = '  ¿Árboles, "東京" + café? \n'
        args = json.dumps({"query": query})
        action = {"type": "search", "query": query}
        cases = {
            "anthropic": ({"content": [None, {"type": "server_tool_use", "name": "web_search",
                                             "input": {"query": query}}]}, "$.content[1].input.query"),
            "openai": ({"output": [{"type": "web_search_call", "action": action}]},
                       "$.output[0].action.query"),
            "gemini": ({"candidates": [{}, {"groundingMetadata": {"webSearchQueries": [" ", query]}}]},
                       "$.candidates[1].groundingMetadata.webSearchQueries[1]"),
            "xai": ({"outputs": [{}, {"message": {"tool_calls": [None, xai_call(args)]}}]},
                    "$.outputs[1].message.tool_calls[1].function.arguments -> $.query"),
            "openrouter": ({"output": [{"type": "openrouter:web_search", "action": action}]},
                           "$.output[0].action.query"),
            "mistral": ({"outputs": [{}, {"type": "tool.execution", "name": "web_search", "arguments": args}]},
                        "$.outputs[1].arguments -> $.query"),
        }
        for provider, (body, path) in cases.items():
            with self.subTest(provider=provider):
                before = json.dumps(body)
                self.assertEqual(reported_search_queries(provider, body),
                                 [{"provider": provider, "query": query, "path": path}])
                self.assertEqual(json.dumps(body), before)

    def test_search_query_paths_and_duplicate_action_ids(self):
        def call(identity, **fields):
            return {"id": identity, "type": "web_search_call", "status": "completed",
                    "action": {"type": "search", **fields}}

        first = call("a", query="one", queries=["one", None, "two", "two"])
        body = {"status": "completed", "output": [
            call("a", type="open_page", query="page", url=URL), first, first,
            call("b", type="find_in_page", query="find"), call("b", query="one"),
            call("c", query="  "), call("c", query="three", queries=["four"]),
            call(None, query="one"), call(None, query="one"),
        ]}
        found = reported_search_queries("openai", body)
        self.assertEqual([(row["query"], row["path"]) for row in found], [
            ("one", "$.output[1].action.queries[0]"),
            ("two", "$.output[1].action.queries[2]"),
            ("two", "$.output[1].action.queries[3]"),
            ("one", "$.output[4].action.query"),
            ("three", "$.output[6].action.query"),
            ("four", "$.output[6].action.queries[0]"),
            ("one", "$.output[7].action.query"),
            ("one", "$.output[8].action.query"),
        ])
        self.assertEqual(reported_search_queries("openai", body), found)
        candidates = gemini_response()
        self.assertEqual([row["query"] for row in reported_search_queries("gemini", candidates)],
                         ["trees", "trees", "buds"])

    def test_replayed_calls_and_failed_searches_use_recorded_arguments(self):
        args = json.dumps({"query": "luz & água"})
        failed = xai_call(args) | {"status": "TOOL_CALL_STATUS_FAILED"}
        body = {"outputs": [
            {"message": {"tool_calls": [xai_call(args, name="open_page"), failed]}},
            {"message": {"tool_calls": [failed, xai_call(args, identity="next")]}}],
            "usage": {"server_side_tools_used": ["SERVER_SIDE_TOOL_WEB_SEARCH"]}}
        evidence = search_evidence("xai", body, False)
        self.assertEqual(evidence["observed"], "failed")
        self.assertEqual(reported_search_queries("xai", body), [
            {"provider": "xai", "query": "luz & água",
             "path": f"$.outputs[{i}].message.tool_calls[1].function.arguments -> $.query"}
            for i in (0, 1)])
        self.assertEqual(search_usage("xai", False, body, body["usage"], evidence, tool_sent=False), (1, None))
        entry = {"id": "run", "type": "tool.execution", "name": "web_search", "arguments": args,
                 "info": {"status": "failed"}}
        body = {"outputs": [entry, entry, entry | {"id": "other"}]}
        self.assertEqual([row["path"] for row in reported_search_queries("mistral", body)],
                         ["$.outputs[0].arguments -> $.query", "$.outputs[2].arguments -> $.query"])
        self.assertEqual(search_evidence("mistral", body, True)["observed"], "failed")

    def test_gateway_queries_and_engine_evidence_are_independent(self):
        call = {"type": "openrouter:web_search", "id": "s1", "status": "completed",
                "action": {"type": "search", "query": "día"}}
        output = [call, call, call | {"id": "s2", "status": "failed"}]
        for engines in (None, ["exa"]):
            with self.subTest(engines=engines):
                data = {"tools": ["openrouter:web_search"]}
                if engines:
                    data["executed_engines"] = {"openrouter:web_search": engines}
                body = {"output": output, "openrouter_metadata": {"pipeline": [{"type": "server_tools", "data": data}]}}
                found = reported_search_queries("openrouter", body)
                self.assertEqual(found, [
                    {"provider": "openrouter", "query": "día", "path": f"$.output[{i}].action.query"}
                    for i in (0, 2)])
                evidence = search_evidence("openrouter", body, True)
                self.assertEqual(evidence["observed"], "failed")
                execution = [s for s in evidence["signals"] if s["type"] == "executed_search_engine"]
                self.assertEqual([s["raw"] for s in execution], engines or [])
                if engines:
                    path = '$.openrouter_metadata.pipeline[0].data.executed_engines["openrouter:web_search"][0]'
                    self.assertEqual(execution[0]["path"], path)
                self.assertEqual(search_usage("openrouter", True, body, {}, evidence, tool_sent=True),
                                 (None, "missing billed search counter"))

    def test_missing_search_queries_remain_null(self):
        args = json.dumps({"query": "client query"})
        action = {"type": "search", "query": "another route"}
        cases = {
            "openai": {"output": [openai_response()["output"][1], {"type": "function_call", "name": "web_search",
                        "arguments": args}, {"type": "openrouter:web_search", "action": action},
                        {"type": "web_search_call", "action": {"type": "search", "query": 12, "queries": "no",
                         "sources": [{"url": URL, "query": "source"}]}}]},
            "anthropic": {"content": [{"type": "tool_use", "name": "web_search", "input": {"query": "client"}},
                          {"type": "server_tool_use", "name": "web_fetch", "input": {"query": "fetch"}},
                          {"type": "server_tool_use", "name": "web_search", "input": {"encrypted_content": "opaque"}}],
                          "usage": {"server_tool_use": {"web_search_requests": 3}}},
            "gemini": {"candidates": [{"groundingMetadata": {"imageSearchQueries": ["image"],
                        "webSearchQueries": [None, " ", "[REDACTED]", {"query": "nested"}],
                        "groundingChunks": [{"web": {"uri": URL}}]}}]},
            "xai": {"citations": [URL], "outputs": [{"message": {"tool_calls": [
                    xai_call(args, name="open_page"), xai_call(args) | {"type": "TOOL_CALL_TYPE_CLIENT_SIDE_TOOL"}]}}]},
            "openrouter": {"output": [{"type": "web_search_call", "action": action},
                           {"type": "openrouter:web_search", "action": {"type": "open_page", "query": "open"}},
                           {"type": "openrouter:web_search", "action": {"type": "search", "queries": ["other"]}}],
                           "usage": {"server_tool_use_details": {"web_search_requests": 1}}},
            "mistral": {"outputs": [{"type": "function.call", "name": "web_search", "arguments": args},
                        {"type": "tool.execution", "name": "other", "arguments": args},
                        {"type": "message.output", "content": [{"type": "tool_reference", "tool": "web_search",
                                                                "query": "citation", "url": URL}]}]},
        }
        for provider, data in cases.items():
            for body in (data, None, {}, "uncaptured", {"search_evidence": {"queries": ["stale"]}}):
                with self.subTest(provider=provider, body=body):
                    self.assertIsNone(reported_search_queries(provider, body))

    def test_malformed_json_arguments_do_not_mask_a_later_valid_action(self):
        good = '{"query":"café"}'
        for bad in (None, {"query": "unencoded"}, "bad", "[]", '{"query":2}', '{"query":"  "}',
                    '{"query":"a","query":"b"}', '{"query":"a","extra":NaN}', '{"other":{"query":"nested"}}'):
            with self.subTest(arguments=bad):
                for data, provider in (({"message": {"tool_calls": [xai_call(bad)]}}, "xai"),
                                       ({"type": "tool.execution", "id": "call", "name": "web_search",
                                         "arguments": bad}, "mistral")):
                    self.assertIsNone(reported_search_queries(provider, {"outputs": [data]}))
                body = {"outputs": [{"message": {"tool_calls": [xai_call(bad), xai_call(good)]}}]}
                row, = reported_search_queries("xai", body)
                self.assertEqual(row["query"], "café")
                self.assertEqual(row["path"], "$.outputs[0].message.tool_calls[1].function.arguments -> $.query")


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
