import os
from unittest.mock import Mock, patch

from tests.network_guard import sitecustomize
from vectorprobe.blueprint.browser import ResourceRoutes, Visit
from vectorprobe.blueprint.capture import Collector
from vectorprobe.blueprint.content import Extractor, inspect_html
from vectorprobe.blueprint.render_process import _serve
from vectorprobe.blueprint.transport import FetchError, Response
from .fixtures import (ARTICLE, HEADERS, OTHER, PAGE, SHELL, SITE, WORDS, CaptureCase, result)


class BrowserTests(CaptureCase):
    def test_installed_extractor_reads_bytes_and_source_metadata(self):
        extractor = Extractor()
        article, outcome = extractor.article(ARTICLE, PAGE, inspect_html(ARTICLE, PAGE))
        self.assertEqual(outcome, "captured")
        self.assertIn(WORDS, article["text"])
        self.assertEqual(article["author"], "River Green")
        self.assertEqual(article["publication_date"], "2025-04-02")
        self.assertEqual(article["title"], "Spring notebook")
        self.assertEqual(article["extraction_version"], extractor.version)

    def test_resource_interception_fulfills_only_the_pinned_main_and_scoped_bounded_gets(self):
        recipe = self.recipe(extra="[limits]\nmax_subresources=2\n")
        client = self.client(recipe)
        page = Mock()
        visit = Visit(Response(PAGE, 200, HEADERS, SHELL, []))
        routes = ResourceRoutes(visit, client, {SITE}, client.budget(), page)
        def route(url, kind, *, navigate=False, method="GET"):
            stub = Mock()
            request = stub.request
            request.url, request.method, request.resource_type, request.frame = url, method, kind, page.main_frame
            request.is_navigation_request.return_value = navigate
            routes(stub)
            return stub
        route(PAGE, "document", navigate=True).fulfill.assert_called_once()
        route(SITE + "/linked", "document", navigate=True).abort.assert_called_once()
        route(SITE + "/submit", "fetch", method="POST").abort.assert_called_once()
        route(OTHER + "/remote.js", "script").abort.assert_called_once()
        route(SITE + "/lazy", "xhr").fulfill.assert_called_once()
        route(SITE + "/over-limit", "image").abort.assert_called_once()
        self.assertEqual(set(self.wire.counts), {SITE + "/lazy"})
        self.assertEqual([row["outcome"] for row in visit.resources], ["out_of_scope", "received"])

    def test_parent_enforces_a_deadline_even_when_the_renderer_never_replies(self):
        recipe = self.recipe()
        pipe = Mock()
        pipe.poll.return_value = False
        visit = Visit(Response(PAGE, 200, HEADERS, SHELL, []))
        client = self.client(recipe)
        with self.assertRaises(FetchError) as caught:
            _serve(pipe, client, {SITE}, client.budget(), visit)
        self.assertEqual(caught.exception.outcome, "timeout")
        pipe.recv.assert_not_called()

    def test_installed_chromium_renders_consent_and_lazy_fragment_without_network(self):
        # asyncio's Windows wakeup socket pair needs loopback in the renderer child.
        # This test startup still rejects every public socket and DNS lookup.
        startup = self.folder / "startup"
        startup.mkdir()
        (startup / "sitecustomize.py").write_text(
            "from tests.network_guard import sitecustomize as guard\n"
            "_scope = guard.loopback_tcp()\n_scope.__enter__()\n", encoding="utf-8")
        recipe = self.recipe(extra="[limits]\ntimeout_seconds=45\n")
        self.wire.responses.update({PAGE: result(SHELL), SITE + "/fragment": result(b"<p>" + WORDS.encode() + b"</p>")})
        client = self.client(recipe)
        paths = os.pathsep.join([str(startup), os.environ["PYTHONPATH"]])
        with patch.dict(os.environ, PYTHONPATH=paths), sitecustomize.loopback_tcp():
            receipt, snapshot = Collector(recipe, client, Extractor()).collect(PAGE)
        outcomes = [a["outcome"] for a in receipt["attempts"]]
        self.assertEqual(outcomes, ["no_text", "captured"], receipt["attempts"])
        self.assertEqual(snapshot.metadata["method"], "playwright")
        self.assertEqual(snapshot.files["main.html"], SHELL)
        self.assertIn(WORDS.encode(), snapshot.files["rendered.html"])
        self.assertIn(WORDS.encode(), snapshot.files["text.txt"])
        self.assertEqual(self.wire.counts[SITE + "/fragment"], 1)
        self.assertEqual(self.wire.counts[PAGE], 2)
