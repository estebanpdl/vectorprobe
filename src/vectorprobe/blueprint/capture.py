"""Collect one named page, preserving the outcome of each method in order."""

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import re
from urllib.parse import urlencode, urlsplit

from .browser import Visit, visit_page
from .content import Policies, inspect_html, page_outcome, utc_now
from .recipe import ARCHIVE_API, ARCHIVE_REPLAY, origin, web_url
from .transport import FetchError, public_name


@dataclass
class Snapshot:
    metadata: dict
    files: dict[str, bytes]


def _archive_target(named, closest):
    stamp = closest.get("timestamp")
    reported = closest.get("url")
    if not isinstance(stamp, str) or not re.fullmatch(r"[0-9]{14}", stamp) or not isinstance(reported, str):
        raise ValueError("archive did not identify a timestamped replay")
    captured = datetime.strptime(stamp, "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)
    checked = web_url(reported)
    parts = urlsplit(checked)
    if origin(checked) not in {ARCHIVE_REPLAY, "http://web.archive.org"}:
        raise ValueError("archive replay has an unexpected origin")
    match = re.fullmatch(r"/web/([0-9]{14})(?:id_)?/(https?://.+)", parts.path)
    if not match or match[1] != stamp:
        raise ValueError("archive replay has an unexpected timestamp or path")
    embedded = match[2] + ("?" + parts.query if parts.query else "")
    if web_url(embedded) != named:
        raise ValueError("archive replay identifies a different named URL")
    # Request the original archived entity, without the replay toolbar or rewritten links.
    replay = f"{ARCHIVE_REPLAY}/web/{stamp}id_/{named}"
    return dict(reported_replay_url=reported, replay_url=replay, archive_capture_time=captured.isoformat())


def _failure(attempt, exc):
    attempt.update(outcome=exc.outcome, detail=str(exc), history=exc.history)
    if exc.history:
        attempt.update(final_url=exc.history[-1]["url"], http_status=exc.history[-1]["status"])
    if getattr(exc, "resources", None):
        attempt["subresources"] = exc.resources


class Collector:
    def __init__(self, recipe, client, extractor, browser=visit_page):
        self.recipe = recipe
        self.client = client
        self.extractor = extractor
        self.browser = browser
        self.policies = Policies(client, recipe)

    def _article(self, visit, attempt, source, terms):
        main = visit.main
        attempt.update(http_status=main.status, final_url=main.url, history=main.history)
        if attempt["method"] == "playwright":
            attempt["rendered"] = visit.rendered is not None
        if visit.resources:
            attempt["subresources"] = visit.resources
        issue = page_outcome(main)
        if issue:
            attempt["outcome"] = issue
            return None
        html = visit.rendered if visit.rendered is not None else main.body
        try:
            media = main.headers.get("content-type", "")
            page = inspect_html(html, source, "text/html; charset=utf-8" if visit.rendered is not None else media)
            terms.setdefault(origin(source), []).extend(page.terms)
            links = list(page.links)
            if visit.rendered is not None:
                original = inspect_html(main.body, source, media)
                terms[origin(source)].extend(original.terms)
                links.extend(original.links)
            article, outcome = self.extractor.article(html, source, page)
        except (ValueError, RecursionError) as exc:
            # A malformed page belongs in its URL receipt and cannot suppress later sources.
            attempt.update(outcome="extraction_error", detail=type(exc).__name__)
            return None
        attempt["outcome"] = outcome
        if not article:
            return None
        files = {"text.txt": article["text"].encode("utf-8"), "main.html": main.body}
        if visit.rendered is not None:
            files["rendered.html"] = visit.rendered
        metadata = {k: v for k, v in article.items() if k != "text"}
        metadata.update(final_url=main.url, http_status=main.status, url_history=main.history,
                        discovered_links=list(dict.fromkeys(links)), collected_at=utc_now())
        return Snapshot(metadata, files)

    def _wayback(self, named, attempts, terms):
        lookup = ARCHIVE_API + "/wayback/available?" + urlencode({"url": named})
        attempt = dict(method="wayback_lookup", url=lookup, started_at=utc_now())
        attempts.append(attempt)
        try:
            result = self.client.get(lookup, {ARCHIVE_API})
            attempt.update(history=result.history, http_status=result.status, final_url=result.url)
            if result.status != 200:
                attempt["outcome"] = "throttled" if result.status == 429 else "archive_lookup_failed"
                return None
            data = json.loads(result.body)
            if not isinstance(data, dict) or not isinstance(data.get("archived_snapshots"), dict):
                raise ValueError("unrecognized archive availability response")
            closest = data["archived_snapshots"].get("closest")
            if not closest or isinstance(closest, dict) and closest.get("available") is False:
                attempt["outcome"] = "archive_missing"
                return None
            if not isinstance(closest, dict) or closest.get("available") is not True:
                raise ValueError("unrecognized archive availability record")
            if str(closest.get("status")) != "200":
                attempt["outcome"] = "archive_inaccessible"
                return None
            identity = _archive_target(named, closest)
            attempt.update(outcome="available", **identity)
            attempt = dict(method="wayback_replay", url=identity["replay_url"], started_at=utc_now())
            attempts.append(attempt)
            replay_forms = {identity["replay_url"], identity["replay_url"].replace("id_/", "/", 1)}
            result = self.client.get(identity["replay_url"], {ARCHIVE_REPLAY}, permit=replay_forms.__contains__)
            snapshot = self._article(Visit(result), attempt, named, terms)
            if snapshot:
                snapshot.metadata.update(method="wayback", **identity)
            return snapshot
        except FetchError as exc:
            _failure(attempt, exc)
        except (ValueError, UnicodeError, RecursionError) as exc:
            attempt.update(outcome="archive_invalid", detail=str(exc))
        return None

    def collect(self, original):
        attempts = []
        receipt = dict(named_url=original, attempts=attempts, started_at=utc_now())
        try:
            named = web_url(original)
            public_name(urlsplit(named).hostname)
        except (ValueError, FetchError) as exc:
            receipt.update(outcome=getattr(exc, "outcome", "invalid_url"), detail=str(exc), completed_at=utc_now())
            return receipt, None
        scope = {origin(named), *self.recipe.redirect_origins}
        terms = {}
        policy_pages = {origin(named): named}
        snapshot = None
        for method in ("http", "playwright"):
            attempt = dict(method=method, url=named, started_at=utc_now())
            attempts.append(attempt)
            try:
                visit = (Visit(self.client.get(named, scope)) if method == "http"
                         else self.browser(self.client, named, scope))
                policy_pages[origin(visit.main.url)] = visit.main.url
                snapshot = self._article(visit, attempt, visit.main.url, terms)
            except FetchError as exc:
                _failure(attempt, exc)
                if exc.outcome == "unsafe_destination" and not exc.history:
                    receipt.update(outcome=exc.outcome, completed_at=utc_now())
                    return receipt, None
            if snapshot:
                snapshot.metadata["method"] = method
                break
        if not snapshot:
            snapshot = self._wayback(named, attempts, terms)
        policies = [self.policies.observe(url, terms.get(site, [])) for site, url in policy_pages.items()]
        receipt.update(outcome="captured" if snapshot else attempts[-1]["outcome"],
                       policies=policies, completed_at=utc_now())
        if snapshot:
            snapshot.metadata.update(named_url=original, policies=policies)
        return receipt, snapshot
