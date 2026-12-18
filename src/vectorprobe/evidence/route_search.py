"""Search observations for Protobuf chat, Conversations entries and gateway output."""

from .route_evidence import gateway_usage, obj


def indexed_objects(values, path):
    for i, item in enumerate(values if isinstance(values, list) else ()):
        if isinstance(item, dict):
            yield item, f"{path}[{i}]"


def _counter(found, path, name, count):
    state = None
    if type(count) is int and count >= 0:
        state = "used" if count else "not_used"
    found.signal(path, name, count, state)


def xai(body, found):
    used = obj(body.get("usage")).get("server_side_tools_used")
    if isinstance(used, list):
        _counter(found, "$.usage.server_side_tools_used", "server_side_web_search",
                 used.count("SERVER_SIDE_TOOL_WEB_SEARCH"))
    citations = body.get("citations")
    for i, url in enumerate(citations if isinstance(citations, list) else ()):
        if isinstance(url, str):
            path = f"$.citations[{i}]"
            found.occurrence("citation", path, url, url)
            found.signal(path, "citation", url, "attributed")
    for output, path in indexed_objects(body.get("outputs"), "$.outputs"):
        message = obj(output.get("message"))
        path += ".message"
        if message.get("role") == "ROLE_ASSISTANT":
            found.links_in_text(message.get("content"), path + ".content")
        elif message.get("role") == "ROLE_TOOL":
            found.tool_sources(message.get("content"), path + ".content")
        for tool, source in indexed_objects(message.get("tool_calls"), path + ".tool_calls"):
            if tool.get("type") == "TOOL_CALL_TYPE_WEB_SEARCH_TOOL":
                state = {"TOOL_CALL_STATUS_COMPLETED": "used", "TOOL_CALL_STATUS_FAILED": "failed"}.get(
                    tool.get("status"), "attempted")
                found.signal(source, "web_search_tool_call", tool, "failed" if tool.get("error_message") else state)
                found.tool_sources(tool, source)
        for cite, source in indexed_objects(message.get("citations"), path + ".citations"):
            web = obj(cite.get("web_citation"))
            found.occurrence("citation", source, web.get("url"), cite,
                             span={"start": cite.get("start_index"), "end": cite.get("end_index")})
            if web:
                found.signal(source, "web_citation", cite, "attributed")


def mistral(body, found):
    for entry, path in indexed_objects(body.get("outputs"), "$.outputs"):
        kind = entry.get("type")
        if kind == "tool.execution" and entry.get("name") == "web_search":
            info = obj(entry.get("info"))
            state = "used" if entry.get("completed_at") else "attempted"
            if info.get("error") or entry.get("error") or info.get("status") in ("error", "failed"):
                state = "failed"
            found.signal(path, kind, entry, state)
            found.tool_sources(info, path + ".info")
        if kind != "message.output":
            continue
        content = entry.get("content")
        found.links_in_text(content, path + ".content")
        for chunk, source in indexed_objects(content, path + ".content"):
            if chunk.get("type") == "text":
                found.links_in_text(chunk.get("text"), source + ".text")
            elif chunk.get("type") in ("tool_reference", "reference"):
                found.occurrence("citation", source, chunk.get("url"), chunk, title=chunk.get("title"))
                if chunk.get("tool") == "web_search":
                    found.signal(source, "tool_reference", chunk, "attributed")
    connectors = obj(obj(body.get("usage")).get("connectors"))
    if "web_search" in connectors:
        _counter(found, "$.usage.connectors.web_search", "web_search_connector", connectors["web_search"])


def gateway_search_tools(body):
    metadata = obj(body.get("openrouter_metadata"))
    for stage, path in indexed_objects(metadata.get("pipeline"), "$.openrouter_metadata.pipeline"):
        tools = obj(stage.get("data")).get("tools")
        if stage.get("type") == "server_tools" and isinstance(tools, list):
            for i, tool in enumerate(tools):
                if tool == "openrouter:web_search":
                    yield f"{path}.data.tools[{i}]", tool


def gateway_search_counts(body):
    details = obj(gateway_usage(body).get("server_tool_use_details"))
    if "web_search_requests" in details:
        root = "$.usage" if isinstance(body.get("usage"), dict) else "$.error.metadata.usage"
        yield root + ".server_tool_use_details.web_search_requests", details["web_search_requests"]


def openrouter(body, found, *, engine_paths=True):
    for path, tool in gateway_search_tools(body):
        found.signal(path, "gateway_server_tool_invocation", tool, "attempted")
    for item, path in indexed_objects(body.get("output"), "$.output"):
        if item.get("type") != "openrouter:web_search":
            continue
        state = {"completed": "used", "failed": "failed"}.get(item.get("status"), "attempted")
        found.signal(path, item["type"], item, "failed" if item.get("error") else state)
        engine = item.get("engine") or obj(item.get("action")).get("engine")
        if isinstance(engine, str) and engine.strip():
            engine_path = path + (".engine" if item.get("engine") else ".action.engine")
            found.signal(engine_path if engine_paths else path, "returned_search_engine", engine,
                         "used" if engine_paths and state == "used" and not item.get("error") else None)
        found.tool_sources(item.get("action"), path + ".action")
    for path, count in gateway_search_counts(body):
        _counter(found, path, "gateway_web_search_requests", count)
