import json
from vectorprobe.blueprint.browser import Visit
from vectorprobe.blueprint.capture import Collector
from vectorprobe.blueprint.content import inspect_html
from .fixtures import (ARTICLE, CHALLENGE, OTHER, PAGE, SHELL, SITE, TERMS, WORDS,
                       CaptureCase, archive, fixture_extractor, lookup, result)


def raw_browser(client, named, scope):
    main = client.get(named, scope)
    return Visit(main, main.body)


class CaptureTests(CaptureCase):
    def test_http_policy_evidence_and_links_never_become_article_requests(self):
        recipe = self.recipe((PAGE, SITE + "/second"))
        self.wire.responses.update({url: result(ARTICLE) for url in recipe.urls})
        collector = self.collector(recipe)
        for named in recipe.urls:
            receipt, snapshot = collector.collect(named)
            self.assertEqual(["http"], [attempt["method"] for attempt in receipt["attempts"]])
            self.assertEqual(snapshot.files, {"main.html": ARTICLE, "text.txt": WORDS.encode()})
            self.assertEqual(snapshot.metadata["publication_date"], "2025-04-02")
            self.assertIn(SITE + "/other-page", snapshot.metadata["discovered_links"])
            policy, = snapshot.metadata["policies"]
            self.assertIs(policy["robots"]["allows_user_agent"], False)
            self.assertEqual(policy["terms"]["source"], TERMS)
            self.assertIn("prohibited", policy["terms"]["content"])
            self.assertTrue(policy["terms"]["observed_at"])
        self.assertEqual(set(self.wire.counts), {*recipe.urls, TERMS, SITE + "/robots.txt"})
        self.assertEqual(self.wire.counts[TERMS], 1)
        self.assertEqual(self.wire.counts[SITE + "/robots.txt"], 1)

    def test_unavailable_policies_do_not_change_capture_or_invent_metadata(self):
        recipe = self.recipe()
        self.wire.responses.update({PAGE: result(ARTICLE), SITE + "/robots.txt": result(b"", 404),
                                    TERMS: TimeoutError()})
        extractor = fixture_extractor()
        extractor.extract = lambda *args, **kw: json.dumps({"text": WORDS})
        receipt, snapshot = Collector(recipe, self.client(recipe), extractor).collect(PAGE)
        self.assertEqual(receipt["outcome"], "captured")
        self.assertIsNone(snapshot.metadata["title"])
        self.assertIsNone(snapshot.metadata["author"])
        self.assertIsNone(snapshot.metadata["publication_date"])
        policy, = snapshot.metadata["policies"]
        self.assertIsNone(policy["robots"]["allows_user_agent"])
        self.assertEqual(policy["terms"]["reason"], "timeout")
        self.assertIsNone(Collector(recipe, self.client(recipe), extractor).policies.observe(PAGE, [])["terms"]["source"])

    def test_declared_policy_encoding_and_unsupported_terms_format_are_observable(self):
        self.assertEqual(inspect_html(b'<a href="/condiciones">T\xe9rminos de uso</a>', PAGE,
                                      "text/html; charset=windows-1252").terms, [SITE + "/condiciones"])
        recipe = self.recipe(extra=f'[terms_urls]\n"{SITE}"="{TERMS}"\n')
        self.wire.responses.update({PAGE: result(ARTICLE), TERMS: result(b"binary", headers={"content-type": "application/pdf"})})
        receipt, snapshot = self.collector(recipe).collect(PAGE)
        terms = snapshot.metadata["policies"][0]["terms"]
        self.assertEqual(receipt["outcome"], "captured")
        self.assertEqual(terms["reason"], "unsupported_terms_format")
        self.assertEqual(terms["availability"], "unavailable")
        self.assertEqual(len(terms["sha256"]), 64)

    def test_rendered_document_and_original_entity_are_retained_separately(self):
        self.wire.responses[PAGE] = result(SHELL)
        def render(client, url, scope):
            return Visit(client.get(url, scope), ARTICLE)
        receipt, snapshot = self.collector(self.recipe(), browser=render).collect(PAGE)
        self.assertEqual([a["outcome"] for a in receipt["attempts"]], ["no_text", "captured"])
        self.assertEqual(snapshot.metadata["method"], "playwright")
        self.assertEqual(snapshot.files, {"main.html": SHELL, "rendered.html": ARTICLE, "text.txt": WORDS.encode()})
        self.assertEqual(self.wire.counts[PAGE], 2)

    def test_denial_challenge_and_archive_keep_distinct_receipts_and_times(self):
        named = PAGE + "?v=2"
        self.wire.responses[named] = [result(b"denied", 403), result(CHALLENGE)]
        available, replay = archive(named)
        self.wire.responses.update({lookup(named): available, replay: result(ARTICLE)})
        receipt, snapshot = self.collector(self.recipe((named,)), browser=raw_browser).collect(named)
        self.assertEqual([a["outcome"] for a in receipt["attempts"]],
                         ["access_denied", "access_challenge", "available", "captured"])
        self.assertEqual([a["http_status"] for a in receipt["attempts"]], [403, 200, 200, 200])
        self.assertEqual(snapshot.metadata["method"], "wayback")
        self.assertEqual(snapshot.metadata["archive_capture_time"], "2025-04-03T11:22:33+00:00")
        self.assertNotEqual(snapshot.metadata["collected_at"], snapshot.metadata["archive_capture_time"])
        self.assertEqual(snapshot.metadata["named_url"], named)
        self.assertEqual(snapshot.metadata["replay_url"], replay)

    def test_live_timeouts_and_missing_archive_remain_a_per_url_outcome(self):
        self.wire.responses.update({PAGE: TimeoutError(), lookup(PAGE): result(b'{"archived_snapshots":{}}')})
        receipt, snapshot = self.collector(self.recipe(), browser=raw_browser).collect(PAGE)
        self.assertIsNone(snapshot)
        self.assertEqual(receipt["outcome"], "archive_missing")
        self.assertEqual([a["method"] for a in receipt["attempts"]], ["http", "playwright", "wayback_lookup"])
        self.assertEqual([a["outcome"] for a in receipt["attempts"]], ["timeout", "timeout", "archive_missing"])

    def test_gone_page_and_throttled_page_use_archive_within_scope(self):
        available, replay = archive(PAGE)
        self.wire.responses.update({PAGE: result(b"", 410), lookup(PAGE): available, replay: result(ARTICLE)})
        collector = self.collector(self.recipe(), browser=raw_browser)
        receipt, snapshot = collector.collect(PAGE)
        self.assertEqual([a["outcome"] for a in receipt["attempts"]], ["gone", "gone", "available", "captured"])
        self.wire.responses[PAGE] = result(b"", 429, {"retry-after": "600"})
        receipt, snapshot = collector.collect(PAGE)
        self.assertEqual([a["outcome"] for a in receipt["attempts"]], ["throttled", "throttled", "available", "captured"])
        self.assertEqual(self.wire.counts[PAGE], 3)

    def test_malformed_or_unrelated_archive_results_never_start_a_replay(self):
        for body in [b"not json", b"[]", b'{"archived_snapshots":42}', archive(OTHER + "/other")[0][2]]:
            with self.subTest(body=body):
                self.wire.responses.update({PAGE: result(b"", 404), lookup(PAGE): result(body)})
                receipt, snapshot = self.collector(self.recipe(), browser=raw_browser).collect(PAGE)
                self.assertIsNone(snapshot)
                self.assertEqual(receipt["outcome"], "archive_invalid")
        self.assertFalse(any("/web/" in url for url in self.wire.counts))

    def test_archive_redirect_to_another_document_is_recorded(self):
        available, replay = archive(PAGE)
        self.wire.responses.update({PAGE: result(b"", 410), lookup(PAGE): available,
                                    replay: result(b"", 302, {"location": replay.replace("/garden", "/other")})})
        receipt, snapshot = self.collector(self.recipe(), browser=raw_browser).collect(PAGE)
        self.assertIsNone(snapshot)
        self.assertEqual(receipt["attempts"][-1]["outcome"], "out_of_scope")
        self.assertEqual(receipt["attempts"][-1]["history"][0]["status"], 302)

    def test_archive_can_redirect_to_the_same_timestamp_and_named_page(self):
        available, raw = archive(PAGE)
        replay = raw.replace("id_/", "/")
        self.wire.responses.update({PAGE: result(b"", 410), lookup(PAGE): available,
                                    raw: result(b"", 302, {"location": replay}), replay: result(ARTICLE)})
        receipt, snapshot = self.collector(self.recipe(), browser=raw_browser).collect(PAGE)
        self.assertEqual(receipt["outcome"], "captured")
        self.assertEqual([h["url"] for h in snapshot.metadata["url_history"]], [raw, replay])

    def test_invalid_and_private_sources_never_enter_archive_queries(self):
        recipe = self.recipe()
        collector = Collector(recipe, self.client(recipe, resolve_host=lambda *args: ["10.0.0.1"]),
                              fixture_extractor())
        for named in ["file:///page", "https://user:pw@source.test/page", "http://127.0.0.1/a",
                      "https://one.local/x", PAGE]:
            with self.subTest(named=named):
                receipt, snapshot = collector.collect(named)
                self.assertIsNone(snapshot)
                self.assertIn(receipt["outcome"], {"invalid_url", "unsafe_destination"})
        self.assertEqual(self.wire.calls, [])
