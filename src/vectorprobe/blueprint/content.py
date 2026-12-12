"""Extract article text and retain link and source-policy observations."""

from datetime import datetime, timezone
from email.message import Message
from hashlib import sha256
from html.parser import HTMLParser
import json
import re
from urllib.parse import urljoin
from urllib.robotparser import RobotFileParser

from .recipe import USER_AGENT, origin, web_url
from .transport import FetchError


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class PageLinks(HTMLParser):
    def __init__(self, url):
        super().__init__(convert_charrefs=True)
        self.base = url
        self.links = []
        self.terms = []
        self.current = None
        self.label = []
        self.title = []
        self.in_title = False

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if tag == "title":
            self.in_title = True
        if tag != "a" or not attributes.get("href"):
            return
        self.handle_endtag("a")
        try:
            self.current = web_url(urljoin(self.base, attributes["href"]))
        except ValueError:
            return
        self.links.append(self.current)
        self.label = [attributes.get("rel") or "", attributes.get("aria-label") or ""]

    def handle_data(self, data):
        if self.current:
            self.label.append(data)
        if self.in_title:
            self.title.append(data)

    def handle_endtag(self, tag):
        if tag == "title":
            self.in_title = False
        if tag == "a" and self.current:
            label = " ".join(self.label).casefold()
            if re.search(r"\b(terms(?: of (?:use|service))?|términos|condiciones de uso|conditions d’utilisation)\b",
                         label):
                self.terms.append(self.current)
            self.current = None


def decode_content(body, content_type=""):
    header = Message()
    header["Content-Type"] = content_type
    charset = header.get_content_charset()
    if not charset:
        meta = re.search(rb"<meta\b[^>]{0,256}?\bcharset\s*=\s*[\"']?\s*([a-z0-9._-]+)", body[:4096], re.I)
        charset = meta[1].decode("ascii") if meta else "utf-8-sig"
    try:
        return body.decode(charset, errors="replace")
    except (LookupError, ValueError):
        return body.decode("utf-8-sig", errors="replace")


def inspect_html(html, url, content_type=""):
    parser = PageLinks(url)
    try:
        parser.feed(decode_content(html, content_type))
        parser.close()
    except AssertionError as exc:
        raise ValueError("invalid HTML declaration") from exc
    parser.handle_endtag("a")
    return parser


def page_outcome(response):
    if response.status == 429:
        return "throttled"
    if response.status in (401, 403):
        return "access_denied"
    if response.status in (404, 410):
        return "gone"
    if not 200 <= response.status < 300:
        return "http_error"
    media = response.headers.get("content-type", "").partition(";")[0].strip().lower()
    if media and media not in {"text/html", "application/xhtml+xml"}:
        return "unsupported_content"
    return None


class Extractor:
    def __init__(self):
        from importlib.metadata import version
        from trafilatura import extract
        self.extract = extract
        self.version = version("trafilatura")

    def article(self, html, url, page):
        title = " ".join(" ".join(page.title).casefold().split()).strip(".!… ")
        if re.fullmatch(r"just a moment|access denied|attention required(?:!.*)?|"
                        r"verify (?:that )?you are human|checking your browser|captcha", title):
            return None, "access_challenge"
        from lxml.etree import LxmlError
        try:
            result = self.extract(html, url=url, output_format="json", with_metadata=True,
                                  include_comments=False, favor_precision=True)
        except (LxmlError, ValueError, RuntimeError, OverflowError) as exc:
            raise ValueError("the document could not be extracted") from exc
        if not result:
            return None, "no_text"
        data = json.loads(result)
        body = (data.get("text") or "").strip()
        if not body:
            return None, "no_text"
        # An isolated consent control can itself be returned as main text on a shell page.
        if len(body) < 500 and re.fullmatch(
                r"(?:[\s.!|,-]*(?:accept(?: all)?(?: cookies)?|reject(?: all)?(?: cookies)?|"
                r"manage (?:options|cookies)|cookie (?:settings|preferences)|we use cookies|"
                r"agree and continue|continue without accepting))+[\s.!|,-]*", body.casefold()):
            return None, "no_text"
        return dict(text=body, title=data.get("title") or None, author=data.get("author") or None,
                    publication_date=data.get("date") or None, extractor="trafilatura",
                    extraction_version=self.version), "captured"


class Policies:
    def __init__(self, client, recipe):
        self.client = client
        self.recipe = recipe
        self.cache = {}

    def _read(self, kind, url, scope):
        key = kind, url, tuple(sorted(scope))
        if key in self.cache:
            return self.cache[key]
        observation = dict(source=url, observed_at=utc_now(), availability="unavailable")
        try:
            response = self.client.get(url, scope)
            observation.update(final_url=response.url, http_status=response.status, history=response.history)
            if 200 <= response.status < 300:
                content = decode_content(response.body, response.headers.get("content-type", ""))
                media = response.headers.get("content-type", "").lower()
                observation["sha256"] = sha256(response.body).hexdigest()
                if kind == "robots" and ("html" in media or content.lstrip().startswith("<")):
                    observation["reason"] = "expected_robots_text"
                elif kind == "terms" and media and not (media.startswith("text/") or "xhtml" in media):
                    observation["reason"] = "unsupported_terms_format"
                else:
                    observation.update(availability="available", content=content)
            else:
                observation["reason"] = page_outcome(response)
        except FetchError as exc:
            observation.update(reason=exc.outcome, history=exc.history)
        self.cache[key] = observation
        return observation

    def observe(self, url, terms_links):
        site = origin(url)
        scope = {site, *self.recipe.redirect_origins}
        robots = self._read("robots", site + "/robots.txt", scope).copy()
        robots["allows_user_agent"] = None
        if robots["availability"] == "available":
            parser = RobotFileParser()
            try:
                parser.parse(robots["content"].splitlines())
                robots["allows_user_agent"] = parser.can_fetch(USER_AGENT, url)
            except ValueError:
                robots["reason"] = "unparseable_rules"
        terms_url = self.recipe.terms_urls.get(site) or next(
            (link for link in terms_links if origin(link) in scope), None)
        if terms_url:
            terms = self._read("terms", terms_url, scope)
        else:
            terms = dict(source=None, observed_at=utc_now(), availability="unavailable",
                         reason="no_terms_link_observed")
        return dict(origin=site, page_url=url, robots=robots, terms=terms)
