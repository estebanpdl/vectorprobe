from unittest import TestCase

from vectorprobe.app.anatomy import build_trace, marked_markdown, trace_markdown


def step(index, kind, *, path=None, order="ordered", **fields):
    return {
        "index": index, "kind": kind, "path": path or f"$.{order}[{index}]", "order": order, **fields,
    }


def link(kind, name, **fields):
    return {"kind": kind, "url": f"https://example.test/{name}", **fields}


def trace(*steps, provider="openai", unordered=()):
    return build_trace({"provider": provider, "steps": list(steps), "unordered_steps": list(unordered)})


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
        self.assertFalse(empty.unordered)
        unknown = trace(unordered=[step(0, "reasoning", order="unknown", opaque=True)])
        self.assertFalse(unknown.rows)
        self.assertEqual(len(unknown.unordered), 1)
