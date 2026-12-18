from copy import deepcopy
import json
from unittest import TestCase

from tests.support.search import URL, anthropic_response, gemini_response, openai_response
from vectorprobe.evidence.redaction import MASK
from vectorprobe.evidence.response_steps import response_steps


class ResponseStepTests(TestCase):
    def groups(self, provider, body, ordered, unknown=()):
        before = deepcopy(body)
        data = response_steps(provider, body)
        self.assertEqual(body, before)
        for key, kinds, order in (("steps", ordered, "ordered"), ("unordered_steps", unknown, "unknown")):
            group = data[key]
            self.assertEqual([s["kind"] for s in group], list(kinds))
            self.assertEqual([s["index"] for s in group], list(range(len(group))))
            for step in group:
                self.assertEqual(step["order"], order)
                self.assertTrue(step["path"].startswith("$."))
                text = step["text"]
                self.assertEqual(step["text_length"], len(text) if text is not None else None)
                if step["kind"] in ("reasoning", "text"):
                    self.assertIsNone(step["summary"])
        return data["steps"], data["unordered_steps"]

    def test_responses_actions_segments_and_opaque_reasoning(self):
        body = openai_response()
        search, message, opened = body["output"]
        search["action"].update(queries=["trees", "buds", "trees"])
        reasoning = {"type": "reasoning", "summary": [{"type": "summary_text", "text": "Look up"},
                                                     {"type": "summary_text", "text": "More"}],
                     "encrypted_content": "opaque-payload"}
        find = {"type": "web_search_call", "action": {"type": "find_in_page", "url": URL, "pattern": "seed"}}
        body["output"] = [reasoning, search, opened, find, {"type": "reasoning"}, message]
        steps, _ = self.groups("openai", body, ["reasoning", "search", "open_page", "find_in_page",
                                                "reasoning", "text", "text"])
        self.assertEqual(steps[0]["text"], "Look up\nMore")
        self.assertFalse(steps[0]["opaque"])
        self.assertFalse(steps[4]["opaque"])
        self.assertIsNone(steps[1]["opaque"])
        self.assertEqual((steps[1]["result_count"], steps[1]["provider_type"]), (2, "web_search_call"))
        self.assertIsNone(steps[4]["text"])
        self.assertNotIn("opaque-payload", str(steps))
        self.assertEqual(steps[1]["queries"], ["trees", "buds", "trees"])
        self.assertEqual(steps[1]["links"][1]["path"], "$.output[1].action.sources[1]")
        self.assertEqual(steps[2]["summary"], URL)
        self.assertEqual((steps[3]["url"], steps[3]["summary"]), (URL, "seed"))
        self.assertEqual(steps[5]["path"], "$.output[5].content[0]")
        cite, second = steps[5]["links"]
        self.assertEqual((cite["url"], cite["start_index"], cite["end_index"]), (URL, 0, 5))
        self.assertEqual(second["path"], "$.output[5].content[0].annotations[1]")
        self.assertEqual("".join(s["text"] for s in steps[5:]), f"See ({URL}). Also {URL}")
        self.assertTrue(all(s["created_at"] is None for s in steps))

    def test_anthropic_call_ids_and_citations_survive_parallel_results(self):
        body = anthropic_response()
        first, result, text, second, failure = body["content"]
        body["content"] = [{"type": "thinking", "thinking": "Plan", "signature": "private-signature"},
                           first, second, failure, result, text, {"type": "text", "text": " 🌳"}]
        steps, _ = self.groups("anthropic", body, ["reasoning", "search", "search", "search_results",
                                                   "search_results", "text", "text"])
        self.assertEqual(steps[3]["summary"], "max_uses_exceeded")
        self.assertEqual(steps[3]["links"][0]["target_path"], steps[2]["path"])
        self.assertIsNone(steps[4]["summary"])
        self.assertEqual(steps[4]["result_count"], 1)
        self.assertIsNone(steps[3]["result_count"])
        ref, source = steps[4]["links"]
        self.assertEqual((ref["kind"], ref["target_path"]), ("result_of", steps[1]["path"]))
        self.assertEqual((source["kind"], source["url"]), ("source", URL))
        self.assertEqual([c["url"] for c in steps[5]["links"]], [URL, URL])
        self.assertEqual(steps[6]["text"], " 🌳")
        for value in ("private-signature", "Daylight", "fixture-index"):
            self.assertNotIn(value, str(steps))

    def test_gemini_grounding_is_separate_and_scoped_to_the_answer(self):
        body = gemini_response()
        candidate = body["candidates"][0]
        candidate["content"]["parts"].insert(0, {"text": "Plan", "thought": True})
        metadata = candidate["groundingMetadata"]
        metadata["searchEntryPoint"] = {"renderedContent": '<a class="chip" href="https://test.org">trees</a>'}
        support, = metadata["groundingSupports"]
        support["segment"] = {"endIndex": len("Read " + URL), "text": "Read " + URL}
        support["groundingChunkIndices"].extend([True, "0", -1])
        steps, unknown = self.groups("gemini", body, ["reasoning", "text"],
                                     ["search", "search", "search_results", "search_results"])
        self.assertEqual(unknown[0]["url"], "https://test.org")
        self.assertIsNone(unknown[1]["url"])
        self.assertTrue(all(not s["links"] for s in unknown[:2]))
        self.assertEqual([l["target_path"] for l in steps[1]["links"]], [unknown[i]["path"] for i in (3, 2, 3)])
        self.assertEqual([l["title"] for l in steps[1]["links"]], ["Buds", "Trees", "Buds"])
        self.assertTrue(all((l["start_index"], l["end_index"]) == (0, len("Read " + URL))
                            for l in steps[1]["links"]))
        self.assertEqual(str(steps + unknown).count("Read " + URL), 1)
        self.assertNotIn("Also ", str(steps + unknown))
        self.assertNotIn("renderedContent", str(unknown))

    def test_grounding_offsets_use_verified_utf8_boundaries(self):
        body = gemini_response()
        candidate = body["candidates"][0]
        candidate["content"]["parts"][0]["text"] = "🌳éabc"
        support, = candidate["groundingMetadata"]["groundingSupports"]
        support["groundingChunkIndices"] = [0]
        for segment, expected in (
            ({"startIndex": 4, "endIndex": 7, "text": "éa"}, (1, 3)),
            ({"endIndex": 4, "text": "🌳"}, (0, 1)),
            ({"startIndex": 4, "endIndex": 7, "text": "ab"}, (None, None)),
            ({"startIndex": 2, "endIndex": 7}, (None, None)),
            ({"startIndex": 4, "endIndex": 5}, (None, None)),
            ({"startIndex": True, "endIndex": 7}, (None, None)),
            ({"startIndex": 4, "endIndex": 30}, (None, None)),
            ({"startIndex": 6}, (None, None)),
        ):
            with self.subTest(segment=segment):
                support["segment"] = segment
                text, = response_steps("gemini", body)["steps"]
                cite, = text["links"]
                self.assertEqual((cite["start_index"], cite["end_index"]), expected)
                self.assertTrue(cite["target_path"])

    def test_encrypted_reasoning_and_redacted_thinking_are_explicit(self):
        body = {"output": [{"type": "reasoning", "summary": [], "encrypted_content": "secret"}]}
        for provider in ("openai", "openrouter"):
            steps, _ = self.groups(provider, body, ["reasoning"])
            self.assertIs(steps[0]["opaque"], True)
            self.assertNotIn("secret", str(steps))
        steps, _ = self.groups("anthropic", {"content": [{"type": "redacted_thinking", "data": "secret"}]},
                               ["reasoning"])
        self.assertIs(steps[0]["opaque"], True)
        self.assertNotIn("secret", str(steps))

    def test_multipart_grounding_requires_explicit_part_index(self):
        body = gemini_response()
        candidate = body["candidates"][0]
        candidate["content"]["parts"].append({"text": "Second"})
        support, = candidate["groundingMetadata"]["groundingSupports"]
        support["groundingChunkIndices"] = [0]
        extra = ["search", "search", "search_results", "search_results"]
        steps, unknown = self.groups("gemini", body, ["text", "text"], [*extra, "citation"])
        self.assertTrue(all(not s["links"] for s in steps))
        self.assertEqual(unknown[-1]["links"][0]["target_path"], unknown[2]["path"])
        support["segment"]["partIndex"] = 1
        steps, _ = self.groups("gemini", body, ["text", "text"], extra)
        self.assertFalse(steps[0]["links"])
        self.assertEqual(len(steps[1]["links"]), 1)

    def test_mistral_preserves_entry_times_and_reference_positions(self):
        stamp = "2025-01-02T00:00:00.121Z"
        body = {"outputs": [
            {"type": "message.output", "content": [{"type": "thinking", "thinking": [
                {"type": "text", "text": "Plan"}]}]},
            {"type": "tool.execution", "name": "web_search", "arguments": '{"query":"trees"}',
             "info": {"result": json.dumps({"a.b": {"url": URL, "title": "Tree", "snippets": ["omit"]}})},
             "created_at": stamp, "completed_at": "2025-01-02T00:00:01Z"},
            {"type": "message.output", "created_at": stamp, "content": [
                {"type": "text", "text": "First"}, {"type": "tool_reference", "url": URL},
                {"type": "text", "text": "Second"}]},
            {"type": "message.output", "content": "Last"}]}
        steps, _ = self.groups("mistral", body, ["reasoning", "search", "text", "citation", "text", "text"])
        self.assertEqual(steps[1]["created_at"], stamp)
        self.assertEqual(steps[1]["completed_at"], "2025-01-02T00:00:01Z")
        self.assertEqual(steps[1]["links"][0]["path"], '$.outputs[1].info.result -> $["a.b"]')
        self.assertEqual(steps[1]["summary"], "trees")
        self.assertNotIn("omit", str(steps))
        self.assertEqual(steps[3]["links"][0]["url"], URL)
        for step in steps[2:5]:
            self.assertEqual((step["entry_path"], step["created_at"], step["completed_at"]),
                             ("$.outputs[2]", stamp, None))
        self.assertIsNone(steps[5]["created_at"])

    def test_xai_repeated_tool_calls_are_result_references(self):
        search = {"type": "TOOL_CALL_TYPE_WEB_SEARCH_TOOL", "id": "a",
                  "function": {"name": "web_search", "arguments": '{"query":"buds"}'}}
        opened = search | {"id": "b", "function": {"name": "open_page", "arguments": json.dumps({"url": URL})}}
        messages = [
            {"role": "ROLE_ASSISTANT", "tool_calls": [search, opened], "reasoning_content": "Plan"},
            {"role": "ROLE_TOOL", "tool_calls": [opened]},
            {"role": "ROLE_TOOL", "tool_calls": [search], "citations": [{"web_citation": {"url": URL}}]},
            {"role": "ROLE_ASSISTANT", "content": "Answer"}]
        body = {"outputs": [{"message": m} for m in messages], "citations": [URL]}
        steps, unknown = self.groups("xai", body, ["search", "open_page", "tool_result", "search_results", "text"],
                                     ["reasoning", "citation"])
        self.assertEqual((steps[0]["summary"], steps[1]["url"]), ("buds", URL))
        self.assertEqual(steps[2]["links"][0]["target_path"], steps[1]["path"])
        self.assertEqual(steps[3]["links"][0]["target_path"], steps[0]["path"])
        self.assertEqual(steps[3]["links"][1]["url"], URL)
        self.assertFalse(steps[-1]["links"])
        self.assertEqual(unknown[0]["entry_path"], "$.outputs[0].message")
        self.assertEqual((unknown[1]["result_count"], unknown[1]["summary"]), (1, None))

    def test_xai_encrypted_reasoning_with_calls_excludes_tool_messages(self):
        call = {"type": "calculator", "id": "a"}
        body = {"outputs": [
            {"message": {"role": "ROLE_ASSISTANT", "tool_calls": [call], "encrypted_content": "private-plan"}},
            {"message": {"role": "ROLE_TOOL", "tool_calls": [call], "encrypted_content": "private-result"}}]}
        steps, (reason,) = self.groups("xai", body, ["tool_call", "tool_result"], ["reasoning"])
        self.assertEqual(steps[1]["links"][0]["target_path"], steps[0]["path"])
        self.assertEqual(reason["entry_path"], "$.outputs[0].message")
        self.assertEqual(reason["path"], "$.outputs[0].message.encrypted_content")
        self.assertIs(reason["opaque"], True)
        self.assertIsNone(reason["text"])
        self.assertNotIn("private-", str((steps, reason)))

    def test_xai_encrypted_reasoning_with_answer_has_unknown_order(self):
        message = {"role": "ROLE_ASSISTANT", "content": "Answer", "encrypted_content": "private-plan"}
        for extra in ({}, {"reasoning_content": "  "}, {"reasoning_content": MASK}):
            with self.subTest(extra=extra):
                body = {"outputs": [{"message": message | extra}]}
                (answer,), (reason,) = self.groups("xai", body, ["text"], ["reasoning"])
                self.assertEqual(answer["text"], "Answer")
                self.assertEqual(reason["path"], answer["entry_path"] + ".encrypted_content")
                self.assertIs(reason["opaque"], True)
                self.assertIsNone(reason["text"])
                self.assertNotIn("private-plan", str((answer, reason)))

    def test_xai_encrypted_reasoning_alone_keeps_message_order(self):
        messages = [{"role": "ROLE_ASSISTANT", "encrypted_content": value}
                    for value in (None, "  ", "private-plan")]
        body = {"outputs": [{"message": message} for message in messages]}
        (reason,), _ = self.groups("xai", body, ["reasoning"])
        self.assertEqual(reason["path"], "$.outputs[2].message.encrypted_content")
        self.assertIs(reason["opaque"], True)
        self.assertIsNone(reason["text"])
        self.assertNotIn("private-plan", str(reason))

    def test_xai_readable_reasoning_takes_precedence_over_encrypted_content(self):
        message = {"role": "ROLE_ASSISTANT", "reasoning_content": "Plan", "encrypted_content": "private-plan"}
        (reason,), _ = self.groups("xai", {"outputs": [{"message": message}]}, ["reasoning"])
        self.assertEqual(reason["path"], "$.outputs[0].message.reasoning_content")
        self.assertEqual(reason["text"], "Plan")
        self.assertIs(reason["opaque"], False)
        self.assertNotIn("private-plan", str(reason))

    def test_missing_masked_mismatched_or_duplicate_ids_do_not_join(self):
        call = {"id": "a", "type": "TOOL_CALL_TYPE_WEB_SEARCH_TOOL",
                "function": {"name": "web_search", "arguments": '{"query":"buds"}'}}
        for calls, refs in (([call, call], [call]), ([call], [call, call]), ([call], [{"id": "other"}]),
                            ([call], [{"id": "a", "type": "calculator"}]), ([call], []),
                            ([call | {"id": MASK}], [{"id": MASK}])):
            with self.subTest(calls=calls, refs=refs):
                body = {"outputs": [{"message": {"role": "ROLE_ASSISTANT", "tool_calls": calls}},
                                    {"message": {"role": "ROLE_TOOL", "tool_calls": refs}}]}
                result = response_steps("xai", body)["steps"][-1]
                self.assertEqual((result["kind"], result["links"]), ("tool_result", []))

    def test_result_type_must_agree_with_the_referenced_call(self):
        body = {"content": [{"type": "tool_use", "name": "lookup", "id": "a"},
                            {"type": "web_search_tool_result", "tool_use_id": "a", "content": []}]}
        steps, _ = self.groups("anthropic", body, ["tool_call", "search_results"])
        self.assertFalse(steps[1]["links"])
        body = {"output": [{"type": "function_call", "call_id": "a"},
                           {"type": "computer_call_output", "call_id": "a"}]}
        steps, _ = self.groups("openai", body, ["tool_call", "tool_result"])
        self.assertFalse(steps[1]["links"])

    def test_gateway_annotation_and_call_output(self):
        body = {"output": [
            {"type": "reasoning", "content": [{"type": "reasoning_text", "text": "Plan"}]},
            {"type": "openrouter:web_search", "action": {"type": "search", "query": "trees"}},
            {"type": "function_call", "call_id": "c", "name": "lookup"},
            {"type": "function_call_output", "call_id": "c", "output": "seen"},
            {"type": "message", "content": [{"type": "output_text", "text": "Answer", "annotations": [
                {"type": "url_citation", "uncited": True, "url": URL, "content": "Answer", "end_index": 0}]}]}]}
        steps, _ = self.groups("openrouter", body, ["reasoning", "search", "tool_call", "tool_result", "text"])
        self.assertEqual(steps[1]["queries"], ["trees"])
        self.assertEqual(steps[3]["links"][0]["target_path"], steps[2]["path"])
        ref, = steps[4]["links"]
        self.assertEqual((ref["kind"], ref["end_index"]), ("uncited", None))
        self.assertEqual(str(steps).count("Answer"), 1)

    def test_gateway_chat_alternatives_are_not_consecutive_steps(self):
        body = {"choices": [{"message": {"role": "assistant", "content": "Answer", "reasoning": "Summary",
                                        "annotations": [{"type": "url_citation", "url_citation": {"url": URL}}]}},
                            {"message": {"content": "Other"}}]}
        steps, unknown = self.groups("openrouter", body, ["text"], ["reasoning"])
        self.assertEqual(steps[0]["links"][0]["url"], URL)
        self.assertEqual(unknown[0]["text"], "Summary")
        body["choices"][0]["message"]["reasoning_details"] = [
            {"type": "reasoning.summary", "summary": "Plan"},
            {"type": "reasoning.encrypted", "text": "opaque"}]
        steps, unknown = self.groups("openrouter", body, ["text"], ["reasoning", "reasoning"])
        self.assertEqual([s["text"] for s in unknown], ["Plan", None])
        self.assertTrue(unknown[1]["opaque"])

    def test_no_readable_structure(self):
        for provider in ("anthropic", "openai", "mistral", "xai", "gemini", "openrouter"):
            for raw in (None, "bad", {"error": {"message": "denied"}}, {"output": [None], "outputs": "bad"}):
                self.assertEqual(response_steps(provider, raw), {"steps": None, "unordered_steps": None})
