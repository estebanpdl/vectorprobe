import json
from unittest import TestCase

from google.protobuf.json_format import MessageToDict
from xai_sdk.proto import chat_pb2

from vectorprobe.evidence.redaction import MASK
from vectorprobe.evidence.search_audit import reported_search_raw
from vectorprobe.evidence.search_evidence import reported_search_queries
from tests.support.search import anthropic_response, gemini_response, openai_response


def _xai_receipt(calls, *results):
    outputs = [{"message": {"role": "ROLE_ASSISTANT", "tool_calls": calls}}]
    for refs, content in results:
        outputs.append({"message": {"role": "ROLE_TOOL", "tool_calls": refs, "content": content}})
    receipt = chat_pb2.GetChatCompletionResponse(outputs=outputs)
    return MessageToDict(receipt, preserving_proto_field_name=True)


class SearchAuditTests(TestCase):
    def test_chip_matching_is_exact_and_scoped_to_one_candidate(self):
        html = """
            <a class="chip" href="https://search.test/unmatched">other</a>
            <a class="other" href="https://search.test/no">unlinked</a>
            <a class="chip" href="https://search.test/first">same</a>
            <a href="https://search.test/encoded?a=1&amp;b=2" class="entry chip">
                ignored whitespace</a>
            <a class="entry chip" href="https://search.test/q?a=1&amp;b=2">A &amp; <b>&quot;B&quot;</b></a>
            <a class="chip" href="https://search.test/second">same</a>
            <a class="chip" href="javascript:alert(1)">unsafe</a>
            <a class="chip" href="https://search.test/no-close">incomplete
        """
        queries = ['A & "B"', "same", "unlinked", "same", "same", "unsafe", "incomplete"]
        metadata = {"webSearchQueries": queries, "searchEntryPoint": {"renderedContent": html}}
        body = {"candidates": [{"groundingMetadata": metadata},
                               {"groundingMetadata": {"webSearchQueries": ["other"]}}]}
        records = reported_search_queries("gemini", body, include_urls=True)
        self.assertEqual([r["query"] for r in records], queries + ["other"])
        self.assertEqual([r["url"] for r in records], [
            "https://search.test/q?a=1&b=2", "https://search.test/first", None,
            "https://search.test/second", None, None, None, None])
        self.assertEqual(records[-1]["path"], "$.candidates[1].groundingMetadata.webSearchQueries[0]")
        self.assertEqual(reported_search_raw("gemini", body)["$.candidates[0].groundingMetadata"], metadata)
        self.assertIsNone(reported_search_queries("gemini", {"candidates": [
            {"groundingMetadata": {"searchEntryPoint": metadata["searchEntryPoint"]}}]}, include_urls=True))

    def test_grounding_preserves_html_offsets_and_sources_without_answer_segments(self):
        body = gemini_response()
        meta = body["candidates"][0]["groundingMetadata"]
        html = '<script>unsafe()</script><a class="chip" href="https://search.test">trees</a>'
        meta["searchEntryPoint"] = {"renderedContent": html}
        body["candidates"][0]["content"]["parts"].append({"thought": True, "text": "private"})
        before = json.dumps(body)
        raw = reported_search_raw("gemini", body)
        self.assertEqual(json.dumps(body), before)
        self.assertEqual(len(raw), 2)
        self.assertNotIn("Read", json.dumps(raw))
        self.assertNotIn("private", json.dumps(raw))
        data = raw["$.candidates[0].groundingMetadata"]
        self.assertEqual(data["searchEntryPoint"]["renderedContent"], html)
        self.assertEqual(data["groundingSupports"], [
            {"segment": {"startIndex": 1, "endIndex": 5}, "groundingChunkIndices": [1, 0, 1, 9]}])
        self.assertEqual(data["groundingChunks"], meta["groundingChunks"])

    def test_malformed_chip_does_not_drop_queries_or_raw_metadata(self):
        html = '<a class="chip" href="https://search.test">&#' + "9" * 6000 + ";</a>"
        meta = {"webSearchQueries": ["trees"], "searchEntryPoint": {"renderedContent": html}}
        body = {"candidates": [{"groundingMetadata": meta}]}
        record, = reported_search_queries("gemini", body, include_urls=True)
        self.assertEqual((record["query"], record["url"]), ("trees", None))
        self.assertEqual(reported_search_raw("gemini", body)["$.candidates[0].groundingMetadata"], meta)

    def test_tool_results_citations_and_counters_exclude_messages_and_reasoning(self):
        body = anthropic_response()
        body["content"].append({"type": "thinking", "thinking": "private"})
        body["usage"]["server_tool_use"]["web_fetch_requests"] = 0
        blocks = body["content"]
        self.assertEqual(reported_search_raw("anthropic", body), {
            "$.content[0]": blocks[0], "$.content[1]": blocks[1],
            "$.content[2].citations[0]": blocks[2]["citations"][0],
            "$.content[2].citations[1]": blocks[2]["citations"][1],
            "$.content[3]": blocks[3], "$.content[4]": blocks[4],
            "$.usage.server_tool_use": {"web_search_requests": 2, "web_fetch_requests": 0},
        })
        body = openai_response()
        body["tools"] = [{"type": "other"}, {"type": "web_search", "user_location": {"country": "CO"}}]
        output = body["output"]
        output.append({"type": "reasoning", "content": output[1]["content"]})
        self.assertEqual(reported_search_raw("openai", body), {
            "$.tools[1]": body["tools"][1], "$.output[0]": output[0], "$.output[2]": output[2],
            **{f"$.output[1].content[{i}].annotations[{j}]": cite
               for i, part in enumerate(output[1]["content"]) for j, cite in enumerate(part["annotations"])},
        })

    def test_xai_only_includes_content_linked_to_web_search(self):
        search = {"id": "orchard", "type": "TOOL_CALL_TYPE_WEB_SEARCH_TOOL", "function": {"name": "web_search"}}
        calculator = {"id": "sum", "type": "TOOL_CALL_TYPE_CLIENT_SIDE_TOOL", "function": {"name": "calculator"}}
        body = _xai_receipt([search, calculator], ([calculator], "four"), ([], "unlinked"), ([search], "tree data"))
        self.assertEqual(reported_search_raw("xai", body), {
            "$.outputs[0].message.tool_calls[0]": search,
            "$.outputs[3].message.tool_calls[0]": search,
            "$.outputs[3].message.content": "tree data",
        })
        by_id = _xai_receipt([search, calculator], ([{"id": "orchard"}], "tree data"))
        self.assertEqual(reported_search_raw("xai", by_id)["$.outputs[1].message.content"], "tree data")

    def test_xai_calculator_only_has_no_search_data(self):
        calculator = {"id": "sum", "type": "TOOL_CALL_TYPE_CLIENT_SIDE_TOOL", "function": {"name": "calculator"}}
        self.assertIsNone(reported_search_raw("xai", _xai_receipt([calculator], ([calculator], "four"))))

    def test_xai_omits_unresolved_and_ambiguous_tool_content(self):
        search = {"id": "orchard", "type": "TOOL_CALL_TYPE_WEB_SEARCH_TOOL"}
        other = {"id": "sum", "type": "TOOL_CALL_TYPE_CLIENT_SIDE_TOOL"}
        for calls, refs in (
            ([search], [search | {"id": "unknown"}]),
            ([search], [other | {"id": "orchard"}]),
            ([search, other], [search, other]),
            ([search, other | {"id": "orchard"}], [search]),
            ([search | {"id": ""}], [search | {"id": ""}]),
            ([search | {"id": MASK}], [search | {"id": MASK}]),
        ):
            with self.subTest(calls=calls, refs=refs):
                raw = reported_search_raw("xai", _xai_receipt(calls, (refs, "ambiguous")))
                self.assertNotIn("$.outputs[1].message.content", raw)

    def test_route_specific_search_evidence_is_path_scoped(self):
        call = {"type": "TOOL_CALL_TYPE_WEB_SEARCH_TOOL", "function": {"arguments": '{"query":"trees"}'}}
        citation = {"web_citation": {"url": "https://search.test"}}
        used = ["OTHER_TOOL", "SERVER_SIDE_TOOL_WEB_SEARCH"]
        body = {"outputs": [{"message": {"role": "ROLE_ASSISTANT", "content": "answer", "reasoning_content": "private",
                                         "tool_calls": [{}, call], "citations": [citation]}}],
                "usage": {"server_side_tools_used": used}, "citations": ["https://result.test"]}
        self.assertEqual(reported_search_raw("xai", body), {
            "$.usage.server_side_tools_used[1]": used[1], "$.citations": body["citations"],
            "$.outputs[0].message.tool_calls[1]": call, "$.outputs[0].message.citations": [citation],
        })
        entry = {"type": "tool.execution", "name": "web_search", "info": {"result": "source"}}
        reference = {"type": "tool_reference", "tool": "web_search", "url": "https://result.test"}
        body = {"outputs": [entry, {"type": "message.output", "content": [
            {"type": "thinking", "text": "private"}, {"type": "text", "text": "answer"}, reference]}],
            "usage": {"connectors": {"web_search": 1, "other": 5}}}
        self.assertEqual(reported_search_raw("mistral", body), {
            "$.outputs[0]": entry, "$.outputs[1].content[2]": reference, "$.usage.connectors.web_search": 1})
        tool = "openrouter:web_search"
        search = {"type": tool, "action": {"type": "search", "query": "trees", "sources": [citation]}}
        annotation = {"type": "url_citation", "url": "https://result.test", "content": "snippet"}
        pipeline = [{"type": "server_tools", "data": {"tools": [tool], "executed_engines": {tool: ["native"]}}}]
        body = {"output": [search, {"type": "message", "content": [{"text": "answer", "annotations": [annotation]}]}],
                "openrouter_metadata": {"pipeline": pipeline},
                "error": {"metadata": {"usage": {"server_tool_use_details": {"web_search_requests": 1}}}}}
        self.assertEqual(reported_search_raw("openrouter", body), {
            "$.output[0]": search, "$.output[1].content[0].annotations[0]": annotation,
            "$.openrouter_metadata.pipeline[0].data.tools[0]": tool,
            '$.openrouter_metadata.pipeline[0].data.executed_engines["openrouter:web_search"][0]': "native",
            "$.error.metadata.usage.server_tool_use_details.web_search_requests": 1})

    def test_absent_search_fields_stay_null(self):
        for provider in ("anthropic", "openai", "gemini", "mistral", "xai", "openrouter"):
            for body in (None, {}, {"output": [{"type": "message", "content": [{"text": "answer"}]}],
                                    "outputs": [None], "candidates": [None], "usage": "invalid"}):
                with self.subTest(provider=provider, body=body):
                    self.assertIsNone(reported_search_raw(provider, body))
