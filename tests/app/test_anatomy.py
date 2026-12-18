from importlib.util import find_spec
from unittest import TestCase, skipUnless

from tests.network_guard import sitecustomize
from vectorprobe.app.anatomy import build_trace, marked_markdown, trace_markdown


def step(index, kind, *, path=None, order="ordered", **fields):
    return {
        "index": index, "kind": kind, "path": path or f"$.{order}[{index}]", "order": order, **fields,
    }


def link(kind, name, **fields):
    return {"kind": kind, "url": f"https://example.test/{name}", **fields}


def trace(*steps, provider="openai", unordered=()):
    return build_trace({"provider": provider, "steps": list(steps), "unordered_steps": list(unordered)})


@skipUnless(find_spec("streamlit"), "requires the app extra")
class AnatomyRecoveryTests(TestCase):
    def test_schema_fourteen_points_to_the_study_exports_directory(self):
        from streamlit.testing.v1 import AppTest

        app = AppTest.from_string("""
from vectorprobe.app.views.anatomy import _missing_steps

_missing_steps({"schema_version": 14}, "answered", lambda link: None, {})
""")
        with sitecustomize.loopback_tcp():
            app.run()
        self.assertTrue(any("exports/cells.parquet" in item.value for item in app.markdown))


@skipUnless(find_spec("streamlit"), "requires the app extra")
class AnatomyViewTests(TestCase):
    def test_status_and_search_lists_keep_the_recorded_lines(self):
        from streamlit.testing.v1 import AppTest

        ordered = [step(0, "search", queries=["  first  "])]
        unordered = [step(0, "search", order="unknown", queries=["second\r\n  line", "third\rfourth"])]
        app = AppTest.from_string(f"""
from tests.support.reader import cell
from vectorprobe.app.data import Coordinate, StudyData, Take
from vectorprobe.app.views.anatomy import show

row = cell(schema_version=15, steps={ordered!r}, unordered_steps={unordered!r})
coordinate = Coordinate("question", "en", "openrouter", "sample/model", "sample/fp8", True, "on", 1, None)
study = StudyData("sample", ("sample-first",), {{coordinate: (Take("sample-first", row),)}}, {{}})
show(study, lambda link: None)
""")
        with sitecustomize.loopback_tcp():
            app.run()
        self.assertFalse(app.exception)
        markdown = [item.value for item in app.markdown]
        self.assertIn(
            ":small[:gray[openrouter / sample/fp8 · Search on · Reasoning on · Repetition 1 · "
            ":green[●] Answer returned]]", markdown,
        )
        self.assertIn("- `   first   `", markdown)
        self.assertIn("- ` second `\\\n  &#8203;`   line `\n- ` third `\\\n  &#8203;` fourth `", markdown)


class AnatomyModelTests(TestCase):
    def test_shared_character_range_has_one_passage_and_exact_result_matches(self):
        first = link("citation", "first", start_index=0, end_index=5)
        second = link("citation", "second", start_index=0, end_index=5)
        model = trace(
            step(0, "search", queries=["a", "b"], links=[
                link("source", "unrelated"), link("source", "first"), link("source", "first"),
            ]),
            step(1, "text", text="Árbol grows.", links=[first, second]),
        )
        run = model.rows[-1].text_run
        passage, = run.passages
        self.assertEqual((passage.number, passage.start, passage.position), (1, 0, 5))
        match, missing = passage.sources
        self.assertEqual(match.evidence, (
            "Same URL as result 2 of step 1 (search)", "Same URL as result 3 of step 1 (search)",
        ))
        self.assertEqual(missing.evidence, ("Not among the results listed in the steps.",))
        self.assertEqual(model.cited_by[first["url"]], (1,))
        self.assertEqual(model.counts, "2 steps in order · 1 search · 2 queries · 1 cited passage")
        self.assertEqual(marked_markdown(run), ("Árbol :blue-badge[1] grows.", True))

    def test_whole_segments_and_interim_runs_reconstruct_the_answer(self):
        model = trace(
            step(0, "text", text="Alpha ", links=[link("citation", "first")]),
            step(1, "text", text="βeta.", links=[link("citation", "second")]),
            step(2, "reasoning", text="Check one detail."),
            step(3, "text", text="\nFinal.", links=[link("citation", "third")]),
            provider="anthropic",
        )
        rows = [row for row in model.rows if row.text_run is not None]
        self.assertEqual([row.final for row in rows], [False, True])
        runs = [row.text_run for row in rows]
        self.assertEqual("".join(run.text for run in runs), "Alpha βeta.\nFinal.")
        self.assertEqual(
            [(p.number, p.start, p.position) for run in runs for p in run.passages],
            [(1, 0, 6), (2, 6, 11), (3, 0, 7)],
        )
        self.assertEqual(model.order, ("Text ×2", "Reasoning", "Text"))

    def test_mistral_references_are_placed_between_segments(self):
        model = trace(
            step(0, "text", text="First."),
            step(1, "citation", links=[link("citation", "one")]),
            step(2, "citation", links=[link("citation", "two")]),
            step(3, "text", text=" Second."),
            provider="mistral",
        )
        row, = model.rows
        self.assertEqual(row.text_run.text, "First. Second.")
        self.assertEqual([(p.start, p.position) for p in row.text_run.passages], [(None, 6), (None, 6)])
        self.assertEqual(marked_markdown(row.text_run), ("First. :blue-badge[1] :blue-badge[2] Second.", True))

    def test_gemini_chunk_reference_uses_the_chunk_index_in_the_rail(self):
        path = "$.candidates[0].groundingMetadata.groundingChunks[6]"
        search = step(0, "search", order="unknown", queries=["trees"])
        result = step(1, "search_results", order="unknown", path=path, links=[link("source", "tree")])
        model = trace(
            step(0, "text", text="Tree", links=[link("citation", "tree", start_index=0, end_index=4, target_path=path)]),
            provider="gemini", unordered=[search, result],
        )
        source, = model.rows[0].text_run.passages[0].sources
        self.assertEqual(source.evidence, ("The provider links this passage to source 7 without a position",))
        self.assertEqual(model.cited_by[source.link["url"]], (1,))
        self.assertEqual(model.unordered, (search, result))
        self.assertEqual(model.order, ("Text",))
        self.assertTrue(model.searched)

    def test_missing_result_url_preserves_the_slot_and_match_number(self):
        missing = {"kind": "source", "url": None}
        named = link("source", "known")
        citation = link("citation", "known", start_index=0, end_index=5)
        search = step(0, "search", links=[missing, named, {"kind": "source", "title": "Title alone"}])
        model = trace(search, step(1, "text", text="Claim.", links=[citation]))

        self.assertEqual(model.listed[search["path"]], tuple(search["links"]))
        source, = model.rows[-1].text_run.passages[0].sources
        self.assertEqual(source.evidence, ("Same URL as result 2 of step 1 (search)",))
        self.assertEqual(model.result_citations(search["path"], named), (1,))
        self.assertEqual(model.result_citations(search["path"], missing), ())

    def test_missing_citation_url_uses_only_the_explicit_target(self):
        path = "$.candidates[0].groundingMetadata.groundingChunks[0]"
        result = step(0, "search_results", order="unknown", path=path, links=[
            {"kind": "source", "url": None, "title": "Named source"},
        ])
        other = step(1, "search_results", order="unknown", links=[{"kind": "source", "url": "   "}])
        cited = {"kind": "citation", "title": "Named source", "target_path": path, "start_index": 0, "end_index": 5}
        unlinked = {"kind": "citation", "url": "   ", "title": "Unlinked citation", "start_index": 0, "end_index": 5}
        model = trace(step(0, "text", text="Claim.", links=[cited, unlinked]),
                      provider="gemini", unordered=[result, other])

        passage, = model.rows[0].text_run.passages
        self.assertEqual([source.link for source in passage.sources], [cited, unlinked])
        self.assertEqual(passage.sources[0].evidence, ("The provider links this passage to source 1 without a position",))
        self.assertEqual(passage.sources[1].evidence, ("Citation URL unavailable.",))
        self.assertFalse(model.cited_by)
        self.assertEqual(model.result_citations(path, result["links"][0]), (1,))
        self.assertEqual(model.result_citations(other["path"], other["links"][0]), ())

    def test_opaque_reasoning_groups_without_merging_readable_reasoning(self):
        model = trace(
            step(0, "reasoning", opaque=True), step(1, "reasoning", opaque=True),
            step(2, "reasoning", text="Check this."), step(3, "text", text="Hello."),
        )
        self.assertEqual([row.kind for row in model.rows], ["encrypted", "reasoning", "text"])
        self.assertEqual(len(model.rows[0].steps), 2)
        self.assertEqual(model.order, ("Encrypted reasoning ×2", "Reasoning", "Text"))

    def test_unordered_encrypted_reasoning_groups_only_adjacent_items(self):
        unordered = [
            *(step(index, "reasoning", order="unknown", opaque=True) for index in range(5)),
            step(5, "reasoning", order="unknown", text="Readable reasoning."),
            step(6, "reasoning", order="unknown", opaque=True),
            step(7, "reasoning", order="unknown", opaque=True),
        ]
        model = trace(step(0, "text", text="Answer."), provider="xai", unordered=unordered)

        self.assertEqual([row.kind for row in model.unordered_rows], ["encrypted", "reasoning", "encrypted"])
        self.assertEqual([row.steps for row in model.unordered_rows],
                         [tuple(unordered[:5]), (unordered[5],), tuple(unordered[6:])])
        self.assertIn("8 without a position", model.counts)
        self.assertEqual(model.order, ("Text",))

    def test_uncited_links_do_not_create_passages(self):
        uncited = link("uncited", "one")
        model = trace(step(0, "text", text="Hello.", links=[uncited]), provider="openrouter")
        run = model.rows[0].text_run
        self.assertEqual(run.uncited, (uncited,))
        self.assertFalse(run.passages)
        self.assertIn("no cited passages · 1 link marked uncited", model.counts)
        self.assertEqual(marked_markdown(run), ("Hello.", True))

    def test_xai_response_references_are_separate_from_passages(self):
        shared = "same"
        wide = step(0, "citation", order="unknown", path="$.citations", links=[link("source", shared)])
        model = trace(
            step(0, "search", queries=["query"], links=[link("source", shared)]),
            step(1, "text", text="Hello."),
            provider="xai", unordered=[wide],
        )
        self.assertEqual(model.references, (link("source", shared),))
        self.assertFalse(model.rows[-1].text_run.passages)
        self.assertFalse(model.cited_by)
        self.assertIn("1 reference for the whole response", model.counts)

    def test_unordered_xai_text_keeps_its_citations_separate_from_receipt_references(self):
        local = link("citation", "message", title="Message citation")
        wide = link("source", "whole", title="Whole-response reference")
        model = trace(
            step(0, "search", queries=["query"], links=[link("source", "message"), link("source", "whole")]),
            provider="xai",
            unordered=[
                step(0, "text", order="unknown", text="Concurrent text.", links=[local]),
                step(1, "citation", order="unknown", path="$.citations", links=[wide]),
            ],
        )

        self.assertTrue(model.has_text)
        self.assertIsNone(model.rows[0].text_run)
        self.assertEqual(model.order, ("Search",))
        run = model.unordered_rows[0].text_run
        self.assertEqual(marked_markdown(run), ("Concurrent text.", True))
        passage, = run.passages
        self.assertEqual((passage.number, passage.start, passage.position), (1, None, None))
        self.assertEqual(passage.sources[0].link, local)
        self.assertEqual(model.cited_by, {local["url"]: (1,)})
        self.assertEqual(model.references, (wide,))
        self.assertIn("1 cited passage · 1 reference for the whole response", model.counts)

    def test_unordered_text_runs_keep_separate_passage_numbers(self):
        model = trace(
            step(0, "text", text="Ordered.", links=[link("citation", "first", start_index=0, end_index=7)]),
            provider="xai",
            unordered=[
                step(0, "text", order="unknown", text="First unpositioned.", links=[link("citation", "second")]),
                step(1, "text", order="unknown", text="Second unpositioned.", links=[link("citation", "third")]),
            ],
        )
        self.assertEqual([row.text_run.text for row in model.unordered_rows],
                         ["First unpositioned.", "Second unpositioned."])
        self.assertEqual([row.text_run.passages[0].number for row in model.unordered_rows], [2, 3])
        self.assertEqual(model.order, ("Text",))

    def test_unusable_offsets_leave_the_passage_position_unshown(self):
        model = trace(step(0, "text", text="Answer.", links=[link("citation", "unplaced")]))
        passage, = model.rows[0].text_run.passages
        self.assertIsNone(passage.position)
        self.assertEqual(marked_markdown(model.rows[0].text_run), ("Answer.", True))

    def test_markers_snap_past_words_and_multi_backtick_spans(self):
        text = "See \x60\x60example with spaces\x60\x60 and **bold claim**."
        model = trace(step(0, "text", text=text, links=[
            link("citation", "code", start_index=4, end_index=10),
            link("citation", "bold", start_index=34, end_index=38),
        ]))
        markdown, positioned = marked_markdown(model.rows[0].text_run)
        self.assertTrue(positioned)
        self.assertIn("\x60\x60example with spaces\x60\x60 :blue-badge[1]", markdown)
        self.assertIn("**bold claim**. :blue-badge[2]", markdown)

    def test_citation_of_a_bare_url_puts_the_badge_after_the_generated_code_span(self):
        url = "https://example.test/leaf"
        text = f"See {url}."
        citation = link("citation", "leaf", start_index=4, end_index=len(text) - 1)
        model = trace(step(0, "text", text=text, links=[citation]))

        self.assertEqual(marked_markdown(model.rows[0].text_run), (f"See \x60{url}\x60. :blue-badge[1]", True))

    def test_marker_on_a_closing_fence_uses_the_hidden_marker_fallback(self):
        text = "\x60\x60\x60\nClaim.\n\x60\x60\x60"
        citation = link("citation", "page", start_index=4, end_index=10)
        model = trace(step(0, "text", text=text, links=[citation]))

        self.assertEqual(marked_markdown(model.rows[0].text_run), (text, False))

    def test_a_sentinel_lost_in_a_link_omits_markers_and_keeps_passages(self):
        text = '[label](<https://example.test/page> "link title") survives.'
        end = text.index(" title")
        model = trace(step(0, "text", text=text, links=[link("citation", "page", start_index=0, end_index=end)]))
        run = model.rows[0].text_run
        self.assertEqual(len(run.passages), 1)
        self.assertEqual(marked_markdown(run), ("label ⟨example.test⟩ survives.", False))

    def test_a_literal_sentinel_disables_markers(self):
        model = trace(step(0, "text", text="A \ue000 B.", links=[
            link("citation", "page", start_index=0, end_index=1),
        ]))
        body, positioned = marked_markdown(model.rows[0].text_run)
        self.assertFalse(positioned)
        self.assertNotIn("\ue000", body)
        self.assertNotIn(":blue-badge[", body)

    def test_model_headings_render_as_text_and_fenced_code_is_preserved(self):
        text = "## Summary\n\nDetailed findings\n-----\n\n\x60\x60\x60\n# literal\n\x60\x60\x60"
        self.assertEqual(
            trace_markdown(text), "**Summary**\n\n**Detailed findings**\n\n\n\x60\x60\x60\n# literal\n\x60\x60\x60",
        )

    def test_null_and_empty_groups_are_distinct(self):
        self.assertIsNone(build_trace({"steps": None, "unordered_steps": None}))
        empty = trace()
        self.assertFalse(empty.rows)
        self.assertFalse(empty.has_text)
        self.assertFalse(empty.unordered)
        unknown = trace(unordered=[step(0, "reasoning", order="unknown", opaque=True)])
        self.assertFalse(unknown.rows)
        self.assertEqual(len(unknown.unordered), 1)
