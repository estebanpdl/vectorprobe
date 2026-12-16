"""Reasoning evidence from provider-returned fields, independent of the answer."""

from .route_search import indexed_objects
from .route_evidence import gateway_endpoints, gateway_mismatches, gateway_usage, obj


OPAQUE = "encrypted-redacted"


def reported_tokens(provider, usage):
    if provider in ("openai", "openrouter", "anthropic"):
        key = "thinking_tokens" if provider == "anthropic" else "reasoning_tokens"
        value = obj(usage.get("output_tokens_details")).get(key)
    elif provider == "xai":
        value = usage.get("reasoning_tokens")
    elif provider == "gemini":
        value = usage.get("thoughtsTokenCount")
    else:
        return None
    return value if type(value) is int and value >= 0 else None


def _block(path, kind, value):
    if isinstance(value, str) and value.strip():
        yield {"path": path, "kind": kind, "text": None if kind == OPAQUE else value}


def _responses(request, body, upstream):
    full = (request["provider"] == "openrouter" and request["model"].startswith(
        ("qwen/qwen3.8-", "mistralai/mistral-small-2603", "deepseek/deepseek-v4.1-"))
        and (body.get("model") or any(row.get("model") for row in gateway_endpoints(body)))
        and not gateway_mismatches(request, body, upstream))
    for item, path in indexed_objects(body.get("output"), "$.output"):
        if item.get("type") != "reasoning":
            continue
        for part, sub in indexed_objects(item.get("summary"), path + ".summary"):
            if part.get("type") == "summary_text":
                yield from _block(sub + ".text", "summary", part.get("text"))
        for part, sub in indexed_objects(item.get("content"), path + ".content"):
            if part.get("type") == "reasoning_text":
                yield from _block(sub + ".text", "full" if full else None, part.get("text"))
        yield from _block(path + ".encrypted_content", OPAQUE, item.get("encrypted_content"))


def _anthropic(request, body, controls):
    kind = "full" if request["model"].startswith("claude-3-7-sonnet") else "summary"
    if controls.get("thinking.type") == "between_tools":
        kind = "between_tools"
    for item, path in indexed_objects(body.get("content"), "$.content"):
        if item.get("type") == "thinking":
            yield from _block(path + ".thinking", kind, item.get("thinking"))
            yield from _block(path + ".signature", OPAQUE, item.get("signature"))
        elif item.get("type") == "redacted_thinking":
            yield from _block(path + ".data", OPAQUE, item.get("data"))


def _gemini(body):
    candidates = body.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        return
    parts = obj(obj(candidates[0]).get("content")).get("parts")
    for part, path in indexed_objects(parts, "$.candidates[0].content.parts"):
        if part.get("thought") is True:
            yield from _block(path + ".text", "summary", part.get("text"))
        yield from _block(path + ".thoughtSignature", OPAQUE, part.get("thoughtSignature"))


def _xai(request, body):
    for output, path in indexed_objects(body.get("outputs"), "$.outputs"):
        message = obj(output.get("message"))
        if message.get("role") == "ROLE_ASSISTANT":
            kind = "summary" if request["model"].startswith("grok-4.7") else None
            yield from _block(path + ".message.reasoning_content", kind, message.get("reasoning_content"))
            yield from _block(path + ".message.encrypted_content", OPAQUE, message.get("encrypted_content"))


def _mistral(body):
    for output, path in indexed_objects(body.get("outputs"), "$.outputs"):
        if output.get("type") != "message.output" or output.get("role", "assistant") != "assistant":
            continue
        for part, sub in indexed_objects(output.get("content"), path + ".content"):
            if part.get("type") == "thinking":
                for chunk, leaf in indexed_objects(part.get("thinking"), sub + ".thinking"):
                    if chunk.get("type") == "text":
                        yield from _block(leaf + ".text", "full", chunk.get("text"))


def _legacy_policy(request):
    """Read controls actually frozen on a pre-dimension wire when finishing a receipt."""
    wire = request.get("wire")
    if not isinstance(wire, dict):
        return None
    paths = {
        "openai": ("reasoning.effort",), "openrouter": ("reasoning.effort", "reasoning.enabled"),
        "xai": ("reasoning_effort",), "mistral": ("completion_args.reasoning_effort",),
        "anthropic": ("thinking.type", "thinking.budget_tokens"),
        "gemini": ("generationConfig.thinkingConfig.thinkingBudget", "generationConfig.thinkingConfig.thinkingLevel"),
    }
    controls = {}
    for path in paths[request["provider"]]:
        value = wire
        for field in path.split("."):
            value = obj(value).get(field)
        if value is not None:
            controls[path.removeprefix("generationConfig.")] = value
    enabled = None
    if controls:
        enabled = not any(v in ("none", "EFFORT_NONE", "disabled", "between_tools", False) for v in controls.values())
    return {"requested": "provider_default", "effective_enabled": enabled, "provider_default": None,
            "controls": controls, "origins": dict.fromkeys(controls, "saved wire"), "capture": {},
            "capture_origin": None, "visibility": None, "source": "saved wire", "date": None}


def reasoning_record(request, delivery=None, body=None, *, upstream=None):
    policy = request.get("reasoning")
    if policy is None and delivery is not None:
        policy = _legacy_policy(request)
    if policy is None:
        return None
    provider = request["provider"]
    data = obj(body) if delivery == "received" else {}
    usage = gateway_usage(data) if provider == "openrouter" else obj(data.get("usageMetadata" if provider == "gemini" else "usage"))
    count = reported_tokens(provider, usage)
    parsable = isinstance(data.get({"openai": "output", "openrouter": "output", "anthropic": "content",
                                   "xai": "outputs", "mistral": "outputs", "gemini": "candidates"}[provider]), list)
    items = []
    if parsable:
        if provider in ("openai", "openrouter"):
            items = list(_responses(request, data, upstream))
        elif provider == "anthropic":
            items = list(_anthropic(request, data, policy["controls"]))
        elif provider == "gemini":
            items = list(_gemini(data))
        elif provider == "mistral":
            items = list(_mistral(data))
        else:
            items = list(_xai(request, data))
    readable = [b for b in items if b["text"] is not None]
    output = usage.get("output_tokens")
    conflict = (count == 0 and bool(readable)) or (provider in ("openai", "openrouter", "anthropic")
                and type(output) is int and count is not None and count > output)
    if delivery in (None, "unsent"):
        observed = "not_applicable"
    elif conflict:
        observed = "unknown"
    elif count or readable:
        observed = "used"
    elif count == 0:
        observed = "not_used"
    else:
        observed = "unknown"
    kinds = list(dict.fromkeys(b["kind"] for b in items))
    if readable:
        kind = next((k for k in ("full", "summary", "between_tools") if k in kinds), None)
    else:
        kind = OPAQUE if items else "none" if parsable else None
    return {**policy, "controls_sent": policy["controls"] if delivery == "received" else None,
            "capture_sent": policy["capture"] if delivery == "received" else None,
            "observed": observed, "reported_tokens": count, "kind": kind, "kinds": kinds,
            "blocks": items, "text": "\n".join(b["text"] for b in readable) if readable else None,
            "has_readable_text": bool(readable), "has_opaque_content": OPAQUE in kinds, "conflicting_evidence": conflict,
            "off_condition_evidence": policy.get("effective_enabled") is False and observed == "used"}
