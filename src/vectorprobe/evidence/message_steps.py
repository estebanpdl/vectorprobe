"""Message, tool and reference records in chat and Conversations receipts."""

import json

from .redaction import MASK
from .route_evidence import obj
from .route_search import indexed_objects
from .search_evidence import decoded_object
from .step_records import annotations, link, string


def _mistral_sources(info, path):
    result = obj(info).get("result")
    root = path + ".info.result"
    if isinstance(result, str):
        result = decoded_object(result)
        root += " -> $"
    if isinstance(result, dict):
        # The connector keys web results by opaque strings.
        for key, source in result.items():
            if isinstance(obj(source).get("url"), str):
                yield link("source", f"{root}[{json.dumps(key)}]", source)
    else:
        for source, at in indexed_objects(result, root):
            if isinstance(source.get("url"), str):
                yield link("source", at, source)


def mistral(body, steps):
    for entry, path in indexed_objects(body.get("outputs"), "$.outputs"):
        # The timestamp pair belongs to the whole entry, including all of its parts.
        timing = {"entry_path": path, "entry": entry}
        if entry.get("type") == "tool.execution":
            name = entry.get("name")
            if name == "web_search":
                sources = list(_mistral_sources(entry.get("info"), path))
                steps.add("search", path, block=entry, summary=name, links=sources,
                          result_count=len(sources) if sources else None, **timing)
            else:
                steps.add("tool_call", path, block=entry, summary=name, **timing)
            continue
        if entry.get("type") != "message.output" or entry.get("role", "assistant") != "assistant":
            continue
        content = entry.get("content")
        if isinstance(content, str):
            steps.add("text", path + ".content", block=entry, text=content, **timing)
        for part, at in indexed_objects(content, path + ".content"):
            kind = part.get("type")
            if kind == "thinking":
                for chunk, leaf in indexed_objects(part.get("thinking"), at + ".thinking"):
                    if chunk.get("type") == "text":
                        steps.add("reasoning", leaf, block=chunk, text=chunk.get("text"), **timing)
            elif kind == "text":
                steps.add("text", at, block=part, text=part.get("text"), **timing)
            elif kind in ("tool_reference", "reference"):
                # A reference has a position but no explicit text range.
                steps.add("citation", at, block=part, summary=part.get("title"), url=part.get("url"),
                          links=[link("citation", at, part)], **timing)


def _calls(message, path, steps, *, chat=False):
    for call, at in indexed_objects(message.get("tool_calls"), path + ".tool_calls"):
        function = obj(call.get("function"))
        name = function.get("name")
        web = call.get("type") == "TOOL_CALL_TYPE_WEB_SEARCH_TOOL"
        kind = "tool_call"
        if web and name in ("web_search", "open_page", "find_in_page"):
            kind = "search" if name == "web_search" else name
        args = decoded_object(function.get("arguments")) if web else {}
        summary = args.get("pattern") or args.get("url") or name or call.get("type")
        step = steps.add(kind, at, block=call, summary=summary, url=args.get("url"), entry_path=path,
                         unknown=chat and bool(message.get("content")))
        steps.call(call.get("id"), step, call.get("type"))


def _web_citations(message, root, kind):
    for cite, path in indexed_objects(message.get("citations"), root + ".citations"):
        if isinstance(cite.get("web_citation"), dict):
            yield link(kind, path, cite["web_citation"])


def xai(body, steps):
    for output, path in indexed_objects(body.get("outputs"), "$.outputs"):
        message = obj(output.get("message"))
        at = path + ".message"
        calls = message.get("tool_calls")
        if message.get("role") == "ROLE_TOOL":
            sources = list(_web_citations(message, at, "source"))
            count = len(sources) if isinstance(message.get("citations"), list) else None
            result = steps.add("tool_result", at, block=message, text=message.get("content"),
                               links=sources, result_count=count)
            # The SDK repeats the call here. This is a reference, never another call.
            if isinstance(calls, list) and len(calls) == 1:
                ref = obj(calls[0])
                steps.result(ref.get("id"), result, at + ".tool_calls[0].id", ref.get("type"))
        elif message.get("role") == "ROLE_ASSISTANT":
            text = string(message.get("reasoning_content"))
            encrypted = string(message.get("encrypted_content"))
            unknown = bool(calls or message.get("content"))
            if encrypted and encrypted.strip() and (text or "").strip() in ("", MASK):
                steps.add("reasoning", at + ".encrypted_content", block=message, entry_path=at, unknown=unknown)
            elif text is not None:
                steps.add("reasoning", at + ".reasoning_content", block=message, text=text,
                          entry_path=at, unknown=unknown)
            _calls(message, at, steps)
            if isinstance(message.get("content"), str):
                steps.add("text", at + ".content", text=message["content"], entry_path=at,
                          links=_web_citations(message, at, "citation"), unknown=bool(calls))

    # Receipt-wide citations identify sources but carry no position in the answer.
    values = body.get("citations")
    if isinstance(values, list) and values:
        sources = [link("source", f"$.citations[{i}]", {"url": url})
                   for i, url in enumerate(values) if isinstance(url, str)]
        if sources:
            steps.add("citation", "$.citations", result_count=len(sources), links=sources, unknown=True)


def chat_choice(body, steps):
    """Handle a gateway chat message when no Responses output was recorded."""
    choices = body.get("choices")
    if not isinstance(choices, list) or not choices:
        return
    message = obj(obj(choices[0]).get("message"))
    if message.get("role", "assistant") != "assistant":
        return
    root = "$.choices[0].message"
    details = message.get("reasoning_details")
    if isinstance(details, list) and details:
        for part, at in indexed_objects(details, root + ".reasoning_details"):
            field = {"reasoning.summary": "summary", "reasoning.text": "text"}.get(string(part.get("type")))
            text = part.get(field) if field else None
            steps.add("reasoning", at, block=part, text=text, unknown=True)
    else:
        for key in ("reasoning", "reasoning_content"):
            if string(message.get(key)):
                steps.add("reasoning", root + "." + key, text=message[key], unknown=True)
                break
    _calls(message, root, steps, chat=True)
    content = message.get("content")
    if isinstance(content, str):
        steps.add("text", root + ".content", text=content,
                  links=annotations(message.get("annotations"), root + ".annotations"))
    for part, at in indexed_objects(content, root + ".content"):
        if part.get("type") == "text":
            steps.add("text", at, block=part, text=part.get("text"),
                      links=annotations(part.get("annotations"), at + ".annotations"))
