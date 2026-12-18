from importlib.util import find_spec
import json
from unittest import TestCase, skipUnless


@skipUnless(find_spec("streamlit"), "requires the app extra")
class SearchRawTests(TestCase):
    def setUp(self):
        from vectorprobe.app.views.search_raw import build_nodes

        self.build_nodes = build_nodes

    def test_sorts_only_top_level_paths(self):
        paths = ["$.output[10]", "$.output[1]", "$.output[5]", "$.output[9]"]
        nodes = self.build_nodes(json.dumps(dict.fromkeys(paths, {"10": 0, "1": 0, "2": 0})))
        self.assertEqual([node["key"] for node in nodes], [*paths[1:], paths[0]])
        self.assertEqual([child["key"] for child in nodes[0]["children"]], ["10", "1", "2"])

    def test_formats_scalars_in_python(self):
        node, = self.build_nodes(json.dumps({"path": [2**60, "東京", True, False, None]}))
        self.assertEqual(
            [child["value"] for child in node["children"]],
            ["1152921504606846976", '"東京"', "true", "false", "null"],
        )

    def test_folds_strings_only_above_limit(self):
        short, long = self.build_nodes(json.dumps({"a": "é" * 160, "b": "é" * 161}))
        self.assertEqual(short, {"key": "a", "value": '"' + "é" * 160 + '"'})
        self.assertEqual(long["value"], '"' + "é" * 72 + '…"')
        self.assertEqual(long["full_text"], '"' + "é" * 161 + '"')
        self.assertEqual(long["count"], "161\N{NO-BREAK SPACE}characters")

    def test_expands_a_single_path_at_default_depth(self):
        node, = self.build_nodes('{"path": {"nested": [1]}}')
        self.assertTrue(node["expanded"])
        self.assertFalse(node["children"][0]["expanded"])
        self.assertTrue(all(not node["expanded"] for node in self.build_nodes('{"a": [1], "b": [2]}')))

    def test_labels_object_and_array_counts(self):
        nodes = self.build_nodes('{"a": {"one": 1}, "b": [1], "c": {"one": 1, "two": 2}, "d": [1, 2]}')
        self.assertEqual(
            [node["count"] for node in nodes],
            ["1\N{NO-BREAK SPACE}key", "1\N{NO-BREAK SPACE}item",
             "2\N{NO-BREAK SPACE}keys", "2\N{NO-BREAK SPACE}items"],
        )

    def test_displays_empty_containers_as_leaves(self):
        self.assertEqual(self.build_nodes('{"a": {}, "b": []}'), [
            {"key": "a", "value": "{}", "count": "0\N{NO-BREAK SPACE}keys"},
            {"key": "b", "value": "[]", "count": "0\N{NO-BREAK SPACE}items"},
        ])
        self.assertEqual(self.build_nodes("{}"), [])

    def test_returns_no_tree_for_non_objects_or_invalid_json(self):
        for raw in ("[]", '"string"', "1", "null", "{"):
            with self.subTest(raw=raw):
                self.assertIsNone(self.build_nodes(raw))
