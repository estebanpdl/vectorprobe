"""Receipt-local step groups and explicit references between them."""

from collections import defaultdict

from .redaction import MASK
from .route_evidence import obj
from .route_search import indexed_objects


def string(value):
    return value if isinstance(value, str) else None


def _identity(value):
    return isinstance(value, str) and value.strip() and MASK not in value


def _valid_range(start, end, size):
    return type(start) is int and type(end) is int and 0 <= start < end <= size


def grounding_span(text, segment):
    """Convert a Gemini UTF-8 range only at character boundaries in this part."""
    start = segment.get("startIndex", 0)
    end = segment.get("endIndex")
    encoded = text.encode("utf-8")
    if not _valid_range(start, end, len(encoded)):
        return None
    try:
        first = len(encoded[:start].decode("utf-8"))
        passage = encoded[start:end].decode("utf-8")
    except UnicodeDecodeError:
        return None
    if "text" in segment and segment["text"] != passage:
        return None
    return first, first + len(passage)


def link(kind, path, source=None, *, target=None, span=None):
    """Carry only the reference and verified character bounds, never the passage."""
    source = obj(source)
    start, end = span or (None, None)
    return {
        "kind": kind, "path": path, "target_path": target,
        "url": string(source.get("url", source.get("uri", source.get("sourceUri")))),
        "title": string(source.get("title", source.get("document_title"))),
        "start_index": start, "end_index": end,
    }


def annotations(values, root, *, character_text=None):
    for item, path in indexed_objects(values, root):
        if item.get("type") == "url_citation":
            source = obj(item.get("url_citation")) or item
            if item.get("uncited") is True or source.get("uncited") is True:
                yield link("uncited", path, source)
            else:
                start, end = source.get("start_index"), source.get("end_index")
                span = None
                if isinstance(character_text, str) and _valid_range(start, end, len(character_text)):
                    span = start, end
                yield link("citation", path, source, span=span)


class Steps:
    """Keep receipt order distinct from metadata that lacks a position."""

    def __init__(self, queries):
        self.ordered = []
        self.unknown = []
        self.calls = defaultdict(list)
        self.results = []
        self.queries = defaultdict(list)
        for record in queries or ():
            path = record["path"]
            for suffix in (".action.", ".input.", ".function.arguments ->", ".arguments ->"):
                if suffix in path:
                    path = path.split(suffix, 1)[0]
                    break
            self.queries[path].append(record)

    def add(self, kind, path, *, text=None, summary=None, links=(), url=None, unknown=False,
            block=None, result_count=None, entry_path=None, entry=None):
        group = self.unknown if unknown else self.ordered
        text = string(text)
        entry = obj(entry)
        block = obj(block)
        provider_type = string(block.get("type"))
        opaque = None
        if kind == "reasoning":
            encrypted = string(block.get("encrypted_content"))
            protected = provider_type in ("redacted_thinking", "reasoning.encrypted") or bool(encrypted)
            opaque = protected and (not text or text.strip() in ("", MASK))
            if opaque:
                text = None
        queries = self.queries.get(path) if kind == "search" else None
        if queries:
            summary = queries[0]["query"]
            url = queries[0].get("url") or url
        step = {
            "index": len(group), "order": "unknown" if unknown else "ordered",
            "kind": kind, "path": path, "summary": string(summary),
            "provider_type": provider_type, "result_count": result_count, "opaque": opaque,
            "text": text, "text_length": len(text) if text is not None else None,
            "links": list(links), "url": string(url),
            "queries": [q["query"] for q in queries] if queries else None,
            "entry_path": entry_path, "created_at": string(entry.get("created_at")),
            "completed_at": string(entry.get("completed_at")),
        }
        group.append(step)
        return step

    def call(self, identity, step, tool_type=None):
        if _identity(identity):
            self.calls[identity].append((step, tool_type))

    def result(self, identity, step, reference, tool_type=None):
        if _identity(identity):
            self.results.append((identity, step, reference, tool_type))

    def finish(self):
        # Duplicate or masked IDs cannot identify a single call, even if the
        # adjacent message looks like a match. Results can arrive out of order.
        for identity, result, reference, tool_type in self.results:
            matches = self.calls.get(identity, ())
            if len(matches) != 1:
                continue
            (call, declared), = matches
            if tool_type is not None and tool_type != declared:
                continue
            result["links"].insert(0, link("result_of", reference, target=call["path"]))
            if result["kind"] == "tool_result" and call["kind"] == "search":
                result["kind"] = "search_results"
        if not self.ordered and not self.unknown:
            return {"steps": None, "unordered_steps": None}
        return {"steps": self.ordered, "unordered_steps": self.unknown}
