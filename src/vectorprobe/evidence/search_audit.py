"""Search subtrees and provider-supplied links from recorded response bodies."""

from collections import defaultdict, deque
from html.parser import HTMLParser

from .redaction import MASK
from .route_evidence import executed_engines, obj, objects
from .route_search import gateway_search_counts, gateway_search_tools, indexed_objects


_XAI_WEB_SEARCH = "TOOL_CALL_TYPE_WEB_SEARCH_TOOL"


class _SearchChips(HTMLParser):
    """Keep each anchor's decoded text and href together, in document order."""

    def __init__(self):
        super().__init__()
        self.links = defaultdict(deque)
        self.href = None
        self.text = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            fields = dict(attrs)
            self.text = []
            self.href = None
            href = fields.get("href") or ""
            if "chip" in (fields.get("class") or "").split() and href.lower().startswith(("https://", "http://")):
                self.href = href

    def handle_data(self, data):
        if self.href:
            self.text.append(data)

    def handle_endtag(self, tag):
        if tag == "a" and self.href:
            self.links["".join(self.text)].append(self.href)
            self.href = None


def gemini_links(metadata):
    """Each occurrence of a query can claim at most one chip in its candidate."""
    html = obj(metadata.get("searchEntryPoint")).get("renderedContent")
    chips = _SearchChips()
    if isinstance(html, str):
        try:
            chips.feed(html)
            chips.close()
        except ValueError:
            # Malformed character references must not prevent a receipt export.
            return {}
    return chips.links


def _grounding(metadata):
    # Support intervals describe the answer. Keep offsets, never the copied passage.
    supports = metadata.get("groundingSupports")
    if not isinstance(supports, list):
        return metadata
    cleaned = []
    for support in supports:
        segment = obj(support).get("segment")
        if isinstance(segment, dict) and "text" in segment:
            support = support | {"segment": {k: v for k, v in segment.items() if k != "text"}}
        cleaned.append(support)
    return metadata | {"groundingSupports": cleaned}


def _anthropic(content, root):
    for block, path in indexed_objects(content, root):
        kind = block.get("type")
        if kind == "web_search_tool_result" or (kind == "server_tool_use" and block.get("name") == "web_search"):
            yield path, block
            continue
        for citation, source in indexed_objects(block.get("citations"), path + ".citations"):
            if citation.get("type") == "web_search_result_location":
                yield source, citation
        if isinstance(block.get("content"), list):
            yield from _anthropic(block["content"], path + ".content")


def _responses(body, gateway):
    for tool, path in indexed_objects(body.get("tools"), "$.tools"):
        if tool.get("type") in ("web_search", "web_search_preview", "openrouter:web_search"):
            yield path, tool
    usage = obj(body.get("tool_usage"))
    if "web_search" in usage:
        yield "$.tool_usage.web_search", usage["web_search"]
    for item, path in indexed_objects(body.get("output"), "$.output"):
        if item.get("type") == "web_search_call" or (gateway and item.get("type") == "openrouter:web_search"):
            yield path, item
        elif item.get("type") != "reasoning":
            for part, source in indexed_objects(item.get("content"), path + ".content"):
                for annotation, at in indexed_objects(part.get("annotations"), source + ".annotations"):
                    if annotation.get("type") == "url_citation":
                        yield at, annotation
    if gateway:
        yield from gateway_search_tools(body)
        for engine in executed_engines(body):
            yield engine["path"], engine["raw"]
        yield from gateway_search_counts(body)


def _xai_search_ids(outputs):
    """Resolve only IDs declared by a single assistant web search call."""
    call_types = defaultdict(list)
    for output in objects(outputs):
        message = obj(output.get("message"))
        if message.get("role") == "ROLE_ASSISTANT":
            for call in objects(message.get("tool_calls")):
                identity = call.get("id")
                if isinstance(identity, str) and identity.strip() and MASK not in identity:
                    call_types[identity].append(call.get("type"))
    return {identity for identity, kinds in call_types.items() if kinds == [_XAI_WEB_SEARCH]}


def _xai_search_result(calls, search_ids):
    # CompletionMessage repeats the call in tool_calls. Parallel results can arrive out of order.
    if not isinstance(calls, list) or len(calls) != 1:
        return False
    ref = obj(calls[0])
    identity = ref.get("id")
    return (isinstance(identity, str) and identity in search_ids
            and ref.get("type") in (None, _XAI_WEB_SEARCH))


def _xai(body):
    tools = obj(body.get("settings")).get("tools")
    for tool, path in indexed_objects(tools, "$.settings.tools"):
        if "web_search" in tool:
            yield path + ".web_search", tool["web_search"]
    used = obj(body.get("usage")).get("server_side_tools_used")
    if isinstance(used, list):
        for i, tool in enumerate(used):
            if tool == "SERVER_SIDE_TOOL_WEB_SEARCH":
                yield f"$.usage.server_side_tools_used[{i}]", tool
    if isinstance(body.get("citations"), list) and body["citations"]:
        yield "$.citations", body["citations"]
    search_ids = _xai_search_ids(body.get("outputs"))
    for output, path in indexed_objects(body.get("outputs"), "$.outputs"):
        message = obj(output.get("message"))
        path += ".message"
        calls = message.get("tool_calls")
        for call, source in indexed_objects(calls, path + ".tool_calls"):
            if call.get("type") == _XAI_WEB_SEARCH:
                yield source, call
        if message.get("role") == "ROLE_TOOL" and "content" in message and _xai_search_result(calls, search_ids):
            yield path + ".content", message["content"]
        if isinstance(message.get("citations"), list) and message["citations"]:
            yield path + ".citations", message["citations"]


def _mistral(body):
    for entry, path in indexed_objects(body.get("outputs"), "$.outputs"):
        if entry.get("type") == "tool.execution" and entry.get("name") == "web_search":
            yield path, entry
        elif entry.get("type") == "message.output":
            for part, source in indexed_objects(entry.get("content"), path + ".content"):
                if part.get("type") in ("tool_reference", "reference") and part.get("tool") == "web_search":
                    yield source, part
    connectors = obj(obj(body.get("usage")).get("connectors"))
    if "web_search" in connectors:
        yield "$.usage.connectors.web_search", connectors["web_search"]


def reported_search_raw(provider: str, body: object) -> dict | None:
    """Index only search-specific response fragments by their original JSON paths."""
    body = obj(body)
    raw = {}
    if provider == "anthropic":
        raw.update(_anthropic(body.get("content"), "$.content"))
        server = obj(body.get("usage")).get("server_tool_use")
        if isinstance(server, dict):
            raw["$.usage.server_tool_use"] = server
    elif provider in ("openai", "openrouter"):
        raw.update(_responses(body, provider == "openrouter"))
    elif provider == "gemini":
        for candidate, path in indexed_objects(body.get("candidates"), "$.candidates"):
            meta = candidate.get("groundingMetadata")
            if isinstance(meta, dict):
                raw[path + ".groundingMetadata"] = _grounding(meta)
    elif provider == "xai":
        raw.update(_xai(body))
    elif provider == "mistral":
        raw.update(_mistral(body))
    return raw or None
