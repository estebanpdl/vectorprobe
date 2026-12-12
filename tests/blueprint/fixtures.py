from collections import Counter
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from urllib.parse import urlencode, urlsplit

from vectorprobe.blueprint.capture import Collector
from vectorprobe.blueprint.content import Extractor
from vectorprobe.blueprint.recipe import ARCHIVE_API, ARCHIVE_REPLAY, load_recipe
from vectorprobe.blueprint.transport import Client


SITE = "https://source.test"
PAGE = SITE + "/garden"
TERMS = SITE + "/conditions"
OTHER = "https://redirect.test"
WORDS = ("The greenhouse volunteers recorded the first blossoms in the eastern plot. "
         "The afternoon count included twelve open flowers after three cool nights. "
         "The spring notebook keeps the observation separate from predictions about next week.")
ARTICLE = f"""<!doctype html><html><head><title>Spring notebook</title>
<meta name="author" content="River Green"><meta property="article:published_time" content="2025-04-02">
</head><body><article><h1>Spring notebook</h1><p>{WORDS}</p><p>{WORDS}</p></article>
<footer><a href="/conditions">Terms of use</a><a href="/other-page">More observations</a></footer>
</body></html>""".encode()
SHELL = b"""<!doctype html><html><head><title>Spring notebook</title></head><body>
<button onclick="this.remove(); window.agreed=true">Accept all cookies</button>
<div style="height:1600px"></div><article></article>
<script>addEventListener('scroll', () => {
  if (window.agreed) fetch('/fragment').then(r => r.text()).then(t => document.querySelector('article').innerHTML=t);
});</script></body></html>"""
CHALLENGE = b"<html><head><title>Verify you are human</title></head><body>Check in progress</body></html>"
HEADERS = {"content-type": "text/html; charset=utf-8"}


def result(body, status=200, headers=None):
    return status, HEADERS if headers is None else headers, body


def lookup(url):
    return ARCHIVE_API + "/wayback/available?" + urlencode({"url": url})


def archive(url):
    reported = "http://web.archive.org/web/20250403112233/" + url
    closest = dict(status="200", available=True, timestamp="20250403112233", url=reported)
    response = result(json.dumps({"archived_snapshots": {"closest": closest}}).encode(),
                      headers={"content-type": "application/json"})
    return response, ARCHIVE_REPLAY + "/web/20250403112233id_/" + url


class FakeWire:
    def __init__(self):
        self.calls = []
        self.responses = {}
        self.counts = Counter()
        self.now = 10.

    def sleep(self, delay):
        self.now += delay

    def send(self, url, address, seconds, limit):
        self.calls.append((url, address, self.now))
        index = self.counts[url]
        self.counts[url] += 1
        if urlsplit(url).path == "/robots.txt":
            default = result(b"User-agent: *\nDisallow: /\n", headers={"content-type": "text/plain"})
        elif url == TERMS:
            default = result(b"<p>Automation is prohibited by these synthetic terms.</p>")
        else:
            default = result(b"", 404)
        value = self.responses.get(url, default)
        if isinstance(value, list):
            value = value[index]
        if isinstance(value, Exception):
            raise value
        status, headers, body = value
        return status, headers, body, len(body)


def fixture_extractor():
    # Substitute the external parser only. Challenge classification and receipt mapping stay real.
    extractor = Extractor.__new__(Extractor)
    extractor.version = "fixture"
    extractor.extract = lambda html, **options: (
        json.dumps(dict(text=WORDS, title="Spring notebook", author="River Green", date="2025-04-02"))
        if WORDS.encode() in html else None)
    return extractor


class CaptureCase(TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)
        self.path = self.folder / "sources.toml"
        self.wire = FakeWire()

    def recipe(self, urls=(PAGE,), *, job="spring", extra=""):
        self.path.write_text(
            f'version = 1\njob = "{job}"\nurls = {json.dumps(urls)}\nlanguages = ["en","es"]\n'
            'study_models = ["example/research-model"]\n' + extra, encoding="utf-8")
        return load_recipe(self.path)

    def client(self, recipe, **overrides):
        options = dict(resolve_host=lambda *args: ["93.184.216.34"], send=self.wire.send,
                       clock=lambda: self.wire.now, sleep=self.wire.sleep)
        return Client(recipe.limits, **(options | overrides))

    def collector(self, recipe, **options):
        return Collector(recipe, self.client(recipe), fixture_extractor(), **options)
