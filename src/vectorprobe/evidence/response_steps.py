"""Project provider output arrays without interpreting prose or replaying tools."""

from .message_steps import chat_choice, mistral, xai
from .route_evidence import obj
from .route_search import indexed_objects
from .search_evidence import reported_search_queries
from .step_records import Steps, annotations, grounding_span, link, string


def _reasoning(item, path, steps):
    # One reasoning item may contain several summary paragraphs and an opaque
    # sibling. Only the typed, readable parts belong in the step's text.
    texts = []
    for field, kind in (("summary", "summary_text"), ("content", "reasoning_text")):
        for part, _ in indexed_objects(item.get(field), path + "." + field):
            if part.get("type") == kind and isinstance(part.get("text"), str):
                texts.append(part["text"])
    steps.add("reasoning", path, block=item, text="\n".join(texts) if texts else None)


def _responses(provider, body, steps):
    for item, path in indexed_objects(body.get("output"), "$.output"):
        kind = string(item.get("type"))
        if kind == "reasoning":
            _reasoning(item, path, steps)
        elif kind == "message" and item.get("role", "assistant") == "assistant":
            for part, at in indexed_objects(item.get("content"), path + ".content"):
                if part.get("type") == "output_text":
                    text = part.get("text")
                    links = annotations(part.get("annotations"), at + ".annotations",
                                        character_text=text if provider == "openai" else None)
                    steps.add("text", at, block=part, text=text, links=links)
                elif part.get("type") == "refusal":
                    steps.add("refusal", at, block=part, text=part.get("refusal"))
        elif kind in ("web_search_call", "openrouter:web_search"):
            action = obj(item.get("action"))
            name = action.get("type")
            operation = name if name in ("search", "open_page", "find_in_page") else "tool_call"
            sources = [link("source", at, source)
                       for source, at in indexed_objects(action.get("sources"), path + ".action.sources")]
            count = len(sources) if isinstance(action.get("sources"), list) else None
            summary = action.get("pattern") or action.get("url") or name or kind
            steps.add(operation, path, block=item, url=action.get("url"), summary=summary,
                      links=sources, result_count=count)
        elif kind and kind.endswith("_call_output"):
            result = steps.add("tool_result", path, block=item, text=item.get("output"), summary=kind)
            steps.result(item.get("call_id"), result, path + ".call_id", kind.removesuffix("_output"))
        elif kind and kind.endswith("_call"):
            call = steps.add("tool_call", path, block=item, summary=item.get("name") or kind)
            steps.call(item.get("call_id"), call, kind)


def _anthropic(body, steps):
    for block, path in indexed_objects(body.get("content"), "$.content"):
        kind = block.get("type")
        if kind in ("thinking", "redacted_thinking"):
            steps.add("reasoning", path, block=block, text=block.get("thinking") if kind == "thinking" else None)
        elif kind in ("server_tool_use", "tool_use"):
            name = block.get("name")
            call = steps.add("search" if name == "web_search" else "tool_call", path, block=block, summary=name)
            steps.call(block.get("id"), call, name)
        elif kind in ("web_search_tool_result", "tool_result"):
            content = block.get("content")
            sources = [link("source", at, source) for source, at in indexed_objects(content, path + ".content")
                       if source.get("type") == "web_search_result"]
            count = len(sources) if kind == "web_search_tool_result" and isinstance(content, list) else None
            result = steps.add("search_results" if kind == "web_search_tool_result" else "tool_result",
                               path, block=block, summary=obj(content).get("error_code"), text=content,
                               links=sources, result_count=count)
            steps.result(block.get("tool_use_id"), result, path + ".tool_use_id",
                         "web_search" if kind == "web_search_tool_result" else None)
        elif kind == "text":
            cites = (link("citation", at, cite)
                     for cite, at in indexed_objects(block.get("citations"), path + ".citations"))
            steps.add("text", path, block=block, text=block.get("text"), links=cites)


def _gemini_parts(candidate, root, steps):
    texts = {}
    parts = obj(candidate.get("content")).get("parts")
    for part, path in indexed_objects(parts, root + ".content.parts"):
        if part.get("thought") is True:
            steps.add("reasoning", path, block=part, text=part.get("text"))
        elif isinstance(part.get("text"), str):
            texts[path] = steps.add("text", path, block=part, text=part["text"])
        else:
            for key in ("functionCall", "functionResponse", "toolCall", "toolResponse"):
                event = obj(part.get(key))
                if not event:
                    continue
                name = event.get("name") or event.get("toolType")
                at = path + "." + key
                if key.endswith("Call"):
                    kind = "search" if name in ("GOOGLE_SEARCH_WEB", "GOOGLE_SEARCH_IMAGE") else "tool_call"
                    steps.call(event.get("id"), steps.add(kind, at, summary=name))
                else:
                    steps.result(event.get("id"), steps.add("tool_result", at, summary=name), at + ".id")
    return texts


def _gemini(body, steps):
    # The exported answer uses the first candidate. Alternatives are not
    # subsequent steps of that answer.
    candidates = body.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        return
    root = "$.candidates[0]"
    candidate = obj(candidates[0])
    texts = _gemini_parts(candidate, root, steps)
    meta = obj(candidate.get("groundingMetadata"))
    base = root + ".groundingMetadata"
    for field in ("webSearchQueries", "imageSearchQueries"):
        queries = meta.get(field)
        if isinstance(queries, list):
            for i, query in enumerate(queries):
                path = f"{base}.{field}[{i}]"
                if isinstance(query, str) and query.strip():
                    steps.add("search", path, summary=query, unknown=True)

    chunks = {}
    for chunk, path in indexed_objects(meta.get("groundingChunks"), base + ".groundingChunks"):
        source = next((chunk[key] for key in ("web", "retrievedContext", "maps", "image")
                       if isinstance(chunk.get(key), dict)), {})
        chunks[path] = source
        ref = link("source", path, source)
        steps.add("search_results", path, summary=ref["title"] or ref["url"], url=ref["url"],
                  links=[ref], unknown=True)

    def attach(path, segment, links, *, grounding=False):
        if "partIndex" in segment:
            index = segment["partIndex"]
            part = texts.get(f"{root}.content.parts[{index}]") if type(index) is int else None
        else:
            part = next(iter(texts.values())) if len(texts) == 1 else None
        if part is not None:
            if grounding:
                span = grounding_span(part["text"], segment)
                if span is not None:
                    for ref in links:
                        ref["start_index"], ref["end_index"] = span
            part["links"].extend(links)
        elif links:
            # Candidate-level evidence cannot identify a particular passage.
            steps.add("citation", path, links=links, unknown=True)

    for support, path in indexed_objects(meta.get("groundingSupports"), base + ".groundingSupports"):
        indices = support.get("groundingChunkIndices")
        if not isinstance(indices, list):
            continue
        segment = obj(support.get("segment"))
        links = []
        for i, index in enumerate(indices):
            if type(index) is not int:
                continue
            target = f"{base}.groundingChunks[{index}]"
            if target in chunks:
                links.append(link("citation", f"{path}.groundingChunkIndices[{i}]", chunks[target], target=target))
        attach(path, segment, links, grounding=True)
    for key in ("citations", "citationSources"):
        values = obj(candidate.get("citationMetadata")).get(key)
        for cite, path in indexed_objects(values, f"{root}.citationMetadata.{key}"):
            attach(path, cite, [link("citation", path, cite)])


def response_steps(provider: str, body: object, *, queries=None) -> dict[str, list[dict] | None]:
    """Project only the sequence and references supplied by a single receipt."""
    body = obj(body)
    if queries is None:
        queries = reported_search_queries(provider, body, include_urls=True)
    steps = Steps(queries)
    if provider == "openrouter" and not body.get("output"):
        chat_choice(body, steps)
    elif provider in ("openai", "openrouter"):
        _responses(provider, body, steps)
    elif provider == "anthropic":
        _anthropic(body, steps)
    elif provider == "gemini":
        _gemini(body, steps)
    elif provider == "mistral":
        mistral(body, steps)
    elif provider == "xai":
        xai(body, steps)
    return steps.finish()
