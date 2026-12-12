"""Derive researcher-facing sources from the selected receipt, without visiting links."""

import json
import re
from urllib.parse import urlsplit

from .export_schema import OCCURRENCE_FIELDS, SOURCE_KEYS, project_fields


_HOST_LABEL = re.compile(r"(?!-)[a-z0-9-]{1,63}(?<!-)", re.I)
_MEDIA_FIELD = re.compile(r"(?:^|\.|\[)(?:favicon|thumbnail|image|imageurl|image_url|thumbnail_url)(?=$|\.|\[)", re.I)
_OUTPUT = re.compile(r"^\$\.outputs\[(\d+)\]\.")
_MESSAGE_BLOCK = re.compile(r"^\$\.content\[(\d+)\]\.")
_CANDIDATE = re.compile(r"^\$\.candidates\[(\d+)\]\.groundingMetadata\.")
_CHUNK = re.compile(r"\.groundingChunks\[(\d+)\]\.")
_PRIORITY = {"unknown": 0, "search_result": 1, "cited": 2, "media": 3}


def _object(value):
    return value if isinstance(value, dict) else {}


def _item(items, index):
    if isinstance(items, list) and type(index) is int and 0 <= index < len(items):
        return _object(items[index])
    return {}


def _url_host(url):
    try:
        parsed = urlsplit(url)
        if parsed.scheme.lower() in ("http", "https") and parsed.hostname:
            return parsed.hostname.lower().rstrip(".")
    except (ValueError, UnicodeError):
        pass
    return None


def _domain_hint(value):
    if not isinstance(value, str):
        return None
    host = value.strip().rstrip(".").lower()
    try:
        labels = host.encode("idna").decode("ascii").split(".")
    except UnicodeError:
        return None
    if len(labels) > 1 and all(_HOST_LABEL.fullmatch(label) for label in labels):
        return host
    return None


def _gemini_web(body, occurrence, path):
    candidate = _CANDIDATE.match(path)
    if candidate:
        info = _item(body.get("candidates"), int(candidate[1])).get("groundingMetadata")
        chunk = _CHUNK.search(path)
        index = int(chunk[1]) if chunk else occurrence.get("source_index")
        return _object(_item(_object(info).get("groundingChunks"), index).get("web"))
    return {}


def _mistral_result_metadata(body):
    """Older receipts captured URLs inside the connector's JSON string at the outer field path."""
    info = {}

    def visit(value, path):
        if isinstance(value, list):
            for child in value:
                visit(child, path)
        elif isinstance(value, dict):
            title = value.get("title")
            for key, child in value.items():
                if isinstance(child, str) and _url_host(child) and key.lower() in {
                    "url", "favicon", "thumbnail", "image", "image_url", "thumbnail_url"
                }:
                    info[path, child] = ("media" if _MEDIA_FIELD.fullmatch(key) else "search_result", title)
                elif isinstance(child, (list, dict)):
                    visit(child, path)
        elif isinstance(value, str) and value.lstrip().startswith(("{", "[")):
            try:
                parsed = json.loads(value)
            except (ValueError, RecursionError):
                return
            visit(parsed, path)

    for index, entry in enumerate(body.get("outputs") or ()):
        entry = _object(entry)
        if entry.get("type") != "tool.execution" or entry.get("name") != "web_search":
            continue
        result = _object(entry.get("info")).get("result")
        path = f"$.outputs[{index}].info.result"
        visit(result, path)
        if isinstance(result, list):
            for i, part in enumerate(result):
                visit(_object(part).get("text"), f"{path}[{i}].text")
    return info


def _source_kind(provider, occurrence, path, host, body):
    raw = _object(occurrence.get("raw"))
    kind = occurrence.get("kind")
    if host == "imgs.search.brave.com" or _MEDIA_FIELD.search(path) or raw.get("type") in ("image", "image_url", "thumbnail"):
        return "media"
    if kind == "text_url":
        return "cited"
    if provider in ("openai", "openrouter"):
        if ".annotations[" in path and kind == "citation":
            if raw.get("uncited") is True:
                return "search_result"
            if raw.get("type") in (None, "url_citation"):
                return "cited"
        if ".action.sources[" in path or path.endswith(".action.url"):
            return "search_result"
    elif provider == "anthropic":
        block = _MESSAGE_BLOCK.match(path)
        block_type = _item(body.get("content"), int(block[1])).get("type") if block else None
        if block_type == "web_search_tool_result":
            return "search_result"
        if ".citations[" in path and kind == "citation":
            return "cited" if block_type in ("text", None) else "unknown"
        if kind == "source" and ".content[" in path.removeprefix("$.content["):
            return "search_result"
    elif provider == "gemini":
        if kind == "citation" and (".groundingSupports[" in path or ".citationMetadata." in path):
            return "cited"
        if ".groundingChunks[" in path or ".toolResponse." in path:
            return "search_result"
    elif provider == "mistral":
        if kind == "citation" and ".content[" in path and raw.get("type") in (None, "reference", "tool_reference"):
            return "cited"
        if kind == "source" and ".info.result" in path:
            return "search_result"
    elif provider == "xai":
        if path.startswith("$.citations["):
            return "search_result"
        output = _OUTPUT.match(path)
        message = _object(_item(body.get("outputs"), int(output[1])).get("message")) if output else {}
        if message.get("role") == "ROLE_TOOL" or ".tool_calls[" in path:
            return "search_result"
        if message.get("role") == "ROLE_ASSISTANT" and ".citations[" in path:
            span = _object(occurrence.get("span"))
            start, end = span.get("start"), span.get("end")
            if type(end) is int and end > (start if type(start) is int else 0):
                return "cited"
    return "unknown"


def source_projection(result):
    """Preserve individual evidence and group exact URLs in their first recorded order."""
    occurrences = (result.get("search") or {}).get("occurrences")
    columns = dict.fromkeys(("source_count", "cited_count", "media_count", "source_domains", "source_urls",
                             "source_kinds", "source_titles", "search_occurrences"))
    if occurrences is None:
        return columns, []
    provider = result["provider"]
    body = _object(result.get("raw_response"))
    metadata = _mistral_result_metadata(body) if provider == "mistral" and occurrences else {}
    annotated = []
    sources = {}
    for occurrence in occurrences:
        path = occurrence.get("path") or ""
        url = occurrence.get("url")
        host = _url_host(url) if isinstance(url, str) else None
        widget = provider == "gemini" and (".searchEntryPoint." in path or ".sourceFlaggingUris" in path)
        kind = _source_kind(provider, occurrence, path, host, body) if host and not widget else "unknown"
        title = occurrence.get("title")
        if provider == "xai" and not title:
            title = _object(_object(occurrence.get("raw")).get("web_citation")).get("title")
        if host and (path, url) in metadata:
            metadata_kind, saved_title = metadata[path, url]
            kind = "media" if "media" in (kind, metadata_kind) else metadata_kind
            title = title or saved_title
        annotated.append(project_fields(occurrence | {"source_kind": kind}, OCCURRENCE_FIELDS))
        if not host or widget:
            continue
        web = _gemini_web(body, occurrence, path) if provider == "gemini" else {}
        title = title or web.get("title")
        title = title if isinstance(title, str) and title else None
        domain = _domain_hint(web.get("domain"))
        if provider == "gemini" and _CHUNK.search(path) and ".web." in path:
            domain = domain or _domain_hint(_object(occurrence.get("raw")).get("domain"))
        if provider == "gemini" and _CANDIDATE.match(path):
            domain = domain or _domain_hint(title)
        publisher = (domain or host).removeprefix("www.")
        current = sources.get(url)
        if current is None:
            sources[url] = {"rank": len(sources) + 1, "kind": kind, "title": title, "url": url,
                            "domain": publisher, "path": path}
        else:
            if _PRIORITY[kind] > _PRIORITY[current["kind"]]:
                current.update(kind=kind, path=path)
            current["title"] = current["title"] or title
            if domain:
                current["domain"] = publisher
    ordered = list(sources.values())
    kinds = [row["kind"] for row in ordered]
    columns.update(source_count=len(ordered), cited_count=kinds.count("cited"), media_count=kinds.count("media"),
                   search_occurrences=annotated)
    if ordered:
        columns.update(source_domains="\n".join(dict.fromkeys(row["domain"] for row in ordered)),
                       source_urls="\n".join(row["url"] for row in ordered), source_kinds="\n".join(kinds))
        if any(row["title"] for row in ordered):
            columns["source_titles"] = "\n".join(" ".join((row["title"] or "").splitlines()) for row in ordered)
    keys = project_fields(result, SOURCE_KEYS)
    keys.update(observation_revision_id=None, label=None)
    return columns, [keys | row for row in ordered]
