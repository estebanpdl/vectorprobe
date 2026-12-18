"""Ordered search signals, URL occurrences and recorded queries in provider receipts."""

import json
import re
from dataclasses import dataclass, field

from ..configuration.schema import unique_json_object
from ..providers.openrouter.search import recorded_settings
from ..providers.capabilities import sent_tool
from . import route_search
from .redaction import MASK
from .route_evidence import executed_engines, obj
from .route_search import indexed_objects as _objects
from .search_audit import gemini_links


def _recorded_text(value):
    return isinstance(value, str) and value.strip() not in ("", MASK)


def _invalid_number(_value):
    raise ValueError("Invalid JSON number")


def decoded_object(arguments):
    """Read a JSON object recorded as a string, rejecting ambiguous keys."""
    if not isinstance(arguments, str):
        return {}
    try:
        return obj(json.loads(arguments, object_pairs_hook=unique_json_object, parse_constant=_invalid_number))
    except (ValueError, RecursionError):
        return {}


def _response_queries(provider, body):
    kind = "web_search_call" if provider == "openai" else "openrouter:web_search"
    for item, path in _objects(body.get("output"), "$.output"):
        action = obj(item.get("action"))
        if item.get("type") != kind or action.get("type") != "search":
            continue
        query = action.get("query")
        values = action.get("queries") if provider == "openai" else None
        values = values if isinstance(values, list) else []
        # The singular OpenAI field can mirror an entry in the ordered list.
        # Keep its indexed occurrence, including any repetitions in that list.
        fields = [(f"{path}.action.queries[{i}]", value) for i, value in enumerate(values)]
        if _recorded_text(query) and query not in values:
            fields.insert(0, (path + ".action.query", query))
        yield item.get("id"), fields


def _query_actions(provider, body):
    if provider in ("openai", "openrouter"):
        yield from _response_queries(provider, body)
    elif provider == "anthropic":
        for block, path in _objects(body.get("content"), "$.content"):
            if block.get("type") == "server_tool_use" and block.get("name") == "web_search":
                yield block.get("id"), [(path + ".input.query", obj(block.get("input")).get("query"))]
    elif provider == "xai":
        for output, path in _objects(body.get("outputs"), "$.outputs"):
            calls = obj(output.get("message")).get("tool_calls")
            for call, source in _objects(calls, path + ".message.tool_calls"):
                function = obj(call.get("function"))
                if call.get("type") == "TOOL_CALL_TYPE_WEB_SEARCH_TOOL" and function.get("name") == "web_search":
                    query = decoded_object(function.get("arguments")).get("query")
                    yield call.get("id"), [(source + ".function.arguments -> $.query", query)]
    elif provider == "mistral":
        for item, path in _objects(body.get("outputs"), "$.outputs"):
            if item.get("type") == "tool.execution" and item.get("name") == "web_search":
                yield item.get("id"), [(path + ".arguments -> $.query", decoded_object(item.get("arguments")).get("query"))]


def _gemini_queries(body, include_urls):
    for candidate, path in _objects(body.get("candidates"), "$.candidates"):
        metadata = obj(candidate.get("groundingMetadata"))
        queries = metadata.get("webSearchQueries")
        if not isinstance(queries, list):
            continue
        links = gemini_links(metadata) if include_urls else {}
        for i, query in enumerate(queries):
            if _recorded_text(query):
                matches = links.get(query)
                record = {"provider": "gemini", "query": query,
                          "path": f"{path}.groundingMetadata.webSearchQueries[{i}]"}
                if include_urls:
                    record["url"] = matches.popleft() if matches else None
                yield record


def reported_search_queries(provider: str, body: object, *, include_urls: bool = False) -> list[dict[str, str | None]] | None:
    """Read ordered query fields directly from a new or saved response body.

    The first copy with usable text supplies all fields for an action ID.
    With include_urls, a query can carry its matching Gemini chip href.
    For JSON-encoded arguments, ' -> ' separates the two field paths.
    Gateway engine signals remain scoped to the receipt because pipeline
    entries need not correspond individually to queries or billed units.
    """
    if provider == "gemini":
        return list(_gemini_queries(obj(body), include_urls)) or None
    seen = set()
    records = []
    for identity, fields in _query_actions(provider, obj(body)):
        identified = _recorded_text(identity)
        if identified and identity in seen:
            continue
        for path, query in fields:
            if _recorded_text(query):
                record = {"provider": provider, "query": query, "path": path}
                if include_urls:
                    record["url"] = None
                records.append(record)
                if identified:
                    seen.add(identity)
    return records or None


def _span(item, start, end):
    span = {key: item[key] for key in (start, end) if key in item}
    return span or None


_URL = re.compile(r"""https?://[^\s<>"'\x60]+""", re.IGNORECASE)


@dataclass
class Evidence:
    signals: list = field(default_factory=list)
    occurrences: list = field(default_factory=list)

    def signal(self, path, kind, raw, state=None):
        self.signals.append({"path": path, "type": kind, "raw": raw, "state": state})

    def occurrence(self, kind, path, url, raw=None, *, span=None, title=None, **indices):
        self.occurrences.append({"kind": kind, "path": path, "url": url, "title": title,
                                 "span": span, "raw": raw, **indices})

    def links_in_text(self, text, path, kind="text_url"):
        if not isinstance(text, str):
            return
        for match in _URL.finditer(text):
            url = match.group().rstrip(".,;:!?")
            for opening, closing in (("(", ")"), ("[", "]"), ("{", "}")):
                while url.endswith(closing) and url.count(closing) > url.count(opening):
                    url = url[:-1]
            self.occurrence(kind, path, url, span={"start": match.start(), "end": match.start() + len(url)})

    def tool_sources(self, value, path):
        """Keep individual URL fields and links embedded in tool output text."""
        if isinstance(value, dict):
            for key, child in value.items():
                child_path = f"{path}.{key}"
                if key.lower().endswith(("url", "uri")) and isinstance(child, str):
                    self.occurrence("source", child_path, child, value, title=value.get("title"))
                elif key != "citations":
                    self.tool_sources(child, child_path)
        elif isinstance(value, list):
            for index, child in enumerate(value):
                self.tool_sources(child, f"{path}[{index}]")
        elif isinstance(value, str):
            self.links_in_text(value, path, "source")


def _openai(body, found):
    for item, path in _objects(body.get("output"), "$.output"):
        if item.get("type") == "reasoning":
            continue
        if item.get("type") == "web_search_call":
            status = item.get("status")
            action = item.get("action")
            if status == "failed":
                state = "failed"
            elif status == "completed" or (isinstance(action, dict) and action.get("sources")):
                state = "used"
            else:
                state = "attempted"
            found.signal(path, "web_search_call", item, state)
            found.tool_sources(action, path + ".action")
        for part, part_path in _objects(item.get("content"), path + ".content"):
            found.links_in_text(part.get("text"), part_path + ".text")
            found.links_in_text(part.get("refusal"), part_path + ".refusal")
            for cite, cite_path in _objects(part.get("annotations"), part_path + ".annotations"):
                if "citation" in str(cite.get("type", "")):
                    found.occurrence("citation", cite_path, cite.get("url"), cite, title=cite.get("title"),
                                     span=_span(cite, "start_index", "end_index"))
                if cite.get("type") == "url_citation":
                    found.signal(cite_path, "url_citation", cite, "attributed")


def _anthropic(body, found):
    def blocks(content, root, *, tool_output=False):
        for block, path in _objects(content, root):
            kind = block.get("type")
            if kind == "server_tool_use" and block.get("name") == "web_search":
                found.signal(path, kind, block, "used")
                found.tool_sources(block.get("input"), path + ".input")
            if kind == "web_search_tool_result":
                result = block.get("content")
                failed = isinstance(result, dict) and result.get("type") == "web_search_tool_result_error"
                found.signal(path, kind, block, "failed" if failed else "used")
                found.tool_sources(result, path + ".content")
            if kind == "text" and not tool_output:
                found.links_in_text(block.get("text"), path + ".text")
            for cite, cite_path in _objects(block.get("citations"), path + ".citations"):
                found.occurrence("citation", cite_path, cite.get("url"), cite,
                                 title=cite.get("title", cite.get("document_title")),
                                 span=_span(cite, "start_char_index", "end_char_index"))
                if cite.get("type") == "web_search_result_location":
                    found.signal(cite_path, cite["type"], cite, "used")
            if isinstance(block.get("content"), list):
                blocks(block["content"], path + ".content", tool_output=tool_output or kind == "web_search_tool_result")

    blocks(body.get("content"), "$.content")
    usage = body.get("usage")
    server = usage.get("server_tool_use") if isinstance(usage, dict) else None
    if isinstance(server, dict) and "web_search_requests" in server:
        count = server["web_search_requests"]
        state = None
        if type(count) is int and count >= 0:
            state = "used" if count else "not_used"
        found.signal("$.usage.server_tool_use.web_search_requests", "web_search_requests", count, state)


def _chunk_source(chunk):
    if isinstance(chunk, dict):
        for kind in ("web", "retrievedContext", "maps", "image"):
            if isinstance(chunk.get(kind), dict):
                return chunk[kind]
    return {}


def _grounding(meta, path, found):
    found.signal(path, "groundingMetadata", meta)
    for key, kind in (("webSearchQueries", "webSearchQuery"), ("imageSearchQueries", "imageSearchQuery")):
        queries = meta.get(key)
        if isinstance(queries, list):
            for i, query in enumerate(queries):
                found.signal(f"{path}.{key}[{i}]", kind, query, "used" if isinstance(query, str) and query else None)
    entry = meta.get("searchEntryPoint")
    if isinstance(entry, dict):
        present = entry.get("renderedContent") or entry.get("sdkBlob")
        found.signal(path + ".searchEntryPoint", "searchEntryPoint", entry, "used" if present else None)
        found.tool_sources(entry, path + ".searchEntryPoint")
    found.tool_sources(meta.get("sourceFlaggingUris"), path + ".sourceFlaggingUris")
    chunks = meta.get("groundingChunks")
    chunks = chunks if isinstance(chunks, list) else []
    for chunk, chunk_path in _objects(chunks, path + ".groundingChunks"):
        if isinstance(chunk.get("web"), dict) and chunk["web"].get("uri"):
            found.signal(chunk_path + ".web", "web", chunk["web"], "used")
        found.tool_sources(chunk, chunk_path)
    for support, support_path in _objects(meta.get("groundingSupports"), path + ".groundingSupports"):
        indices = support.get("groundingChunkIndices")
        if not isinstance(indices, list) or not indices:
            found.occurrence("citation", support_path, None, support, span=support.get("segment"), source_index=None)
            continue
        for i, index in enumerate(indices):
            source = _chunk_source(chunks[index]) if type(index) is int and 0 <= index < len(chunks) else {}
            found.occurrence("citation", f"{support_path}.groundingChunkIndices[{i}]",
                             source.get("uri", source.get("sourceUri")), support, title=source.get("title"),
                             span=support.get("segment"), source_index=index)


def _gemini(body, found):
    for candidate, path in _objects(body.get("candidates"), "$.candidates"):
        content = candidate.get("content")
        for part, part_path in _objects(content.get("parts") if isinstance(content, dict) else None,
                                       path + ".content.parts"):
            if not part.get("thought"):
                found.links_in_text(part.get("text"), part_path + ".text")
            for key in ("toolCall", "toolResponse"):
                event = part.get(key)
                if isinstance(event, dict):
                    state = None
                    if event.get("toolType") in ("GOOGLE_SEARCH_WEB", "GOOGLE_SEARCH_IMAGE"):
                        payload = event.get("response")
                        failed = event.get("error") or (isinstance(payload, dict) and payload.get("error"))
                        state = "failed" if failed else "used"
                    found.signal(part_path + "." + key, key, event, state)
                    found.tool_sources(event, part_path + "." + key)
        meta = candidate.get("groundingMetadata")
        if isinstance(meta, dict):
            _grounding(meta, path + ".groundingMetadata", found)
        cites = candidate.get("citationMetadata")
        if isinstance(cites, dict):
            for key in ("citationSources", "citations"):
                for cite, cite_path in _objects(cites.get(key), f"{path}.citationMetadata.{key}"):
                    found.occurrence("citation", cite_path, cite.get("uri"), cite, title=cite.get("title"),
                                     span=_span(cite, "startIndex", "endIndex"))


def complete_openai_output(body):
    output = body.get("output")
    if body.get("status") != "completed" or body.get("error") or not isinstance(output, list) or not output:
        return False
    for item in output:
        if not isinstance(item, dict) or not isinstance(item.get("type"), str) or not item["type"]:
            return False
        if item["type"] == "message":
            parts = item.get("content")
            if item.get("status", "completed") != "completed" or not isinstance(parts, list) or not parts:
                return False
            for part in parts:
                if not isinstance(part, dict) or part.get("type") not in ("output_text", "refusal"):
                    return False
                field = "text" if part["type"] == "output_text" else "refusal"
                if not isinstance(part.get(field), str):
                    return False
    return True


def _complete_anthropic_message_without_tools(body):
    usage, blocks = body.get("usage"), body.get("content")
    if (body.get("type") != "message" or body.get("stop_reason") not in ("end_turn", "stop_sequence")
            or not isinstance(usage, dict) or "server_tool_use" in usage
            or not isinstance(blocks, list) or not blocks or body.get("error")):
        return False
    if any(type(usage.get(name)) is not int or usage[name] < 0 for name in ("input_tokens", "output_tokens")):
        return False
    for block in blocks:
        if not isinstance(block, dict) or block.get("type") not in ("text", "thinking", "redacted_thinking"):
            return False
        field = "data" if block["type"] == "redacted_thinking" else block["type"]
        if not isinstance(block.get(field), str) or not block[field] or block.get("citations"):
            return False
    return True


def search_evidence(provider, body, requested, *, execution_engines=True):
    body = body if isinstance(body, dict) else {}
    found = Evidence()
    {"openai": _openai, "anthropic": _anthropic, "gemini": _gemini,
     "xai": route_search.xai, "mistral": route_search.mistral, "openrouter": _openai}[provider](body, found)
    if provider == "openrouter":
        route_search.openrouter(body, found, engine_paths=execution_engines)
        if execution_engines:
            found.signals.extend(executed_engines(body))
    states = {signal["state"] for signal in found.signals}
    observed = "unknown"
    if "failed" in states:
        observed = "failed"
    elif "used" in states:
        observed = "used"
    elif not states.intersection(("attempted", "attributed")):
        if ("not_used" in states or (provider == "openai" and complete_openai_output(body))
                or (provider == "anthropic" and requested and _complete_anthropic_message_without_tools(body))):
            observed = "not_used"
    return {"observed": observed, "signals": found.signals, "occurrences": found.occurrences,
            "off_condition_evidence": not requested and bool(states & {"failed", "used", "attempted", "attributed"})}


def search_record(request, delivery, evidence, scope, *, legacy_engines=False):
    requested = request["web_search"]
    mechanism, version = sent_tool(request)
    sent = mechanism is not None and delivery in ("received", "received_error")
    if requested and delivery == "missing":
        sent = None
    observed = "unknown" if delivery in ("received", "received_error", "missing") else "not_applicable"
    routing = {}
    if request["provider"] == "openrouter":
        signals = (evidence or {}).get("signals") or []
        executed = [s["raw"] for s in signals if s["type"] == "executed_search_engine"]
        returned = [s["raw"] for s in signals if s["type"] == "returned_search_engine"]
        routing = {"configured_engine": version, "settings": recorded_settings(request.get("wire")),
                   "reported_engines": executed or returned or ([] if legacy_engines else None)}
    return {"requested": requested, "scope": scope, "sent": sent, "mechanism": mechanism, "version": version, **routing,
            "observed": observed, "off_condition_evidence": None, "signals": None, "occurrences": None,
            **(evidence or {})}
