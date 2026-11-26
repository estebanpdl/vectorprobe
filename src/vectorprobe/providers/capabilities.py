"""Versioned qualification of direct request shapes against offline fixtures."""

from ..settings import ENDPOINTS

MATRIX_VERSION = "2026-11-26.2"
ANTHROPIC_SEARCH = "web_search_20250305"
LEGACY_OPENAI = "openai-responses-fixture/1"
ADAPTERS = {
    "openai": "openai-responses-fixture/2",
    "anthropic": "anthropic-messages-fixture/1",
    "gemini": "gemini-generate-content-fixture/1",
    "xai": "xai-grpc-chat/1",
    "mistral": "mistral-conversations/1",
    "openrouter": "openrouter-responses/1",
}

GATEWAY_MODEL = "mistralai/mistral-small-2603"
GATEWAY_ROUTE = "mistral/zdr"
GATEWAY_ENGINE = "exa"

# Both conditions use the same endpoint, API version and generation controls.
MODELS = {
    "openai": {"gpt-6-luna", "gpt-6.2-astra"},
    "anthropic": {"claude-haiku-4-5", "claude-haiku-4-5-20251001"},
    "gemini": {"gemini-3.5-flash-lite"},
    "xai": {"grok-4.3"},
    "mistral": {"mistral-small-2603"},
    "openrouter": {GATEWAY_MODEL},
}
CONTROLS = {
    "openai": {"max_output_tokens", "reasoning_effort"},
    "anthropic": {"max_output_tokens", "temperature", "top_p"},
    "gemini": {"max_output_tokens", "temperature", "top_p"},
    "xai": {"max_output_tokens", "temperature", "top_p"},
    "mistral": {"max_output_tokens", "temperature", "top_p"},
    "openrouter": {"max_output_tokens", "temperature", "top_p"},
}


def assess(request):
    provider = request["provider"]
    if provider not in MODELS:
        return "unverified", "No offline mapping for this provider"
    if ((request["endpoint"], request["api_version"]) != ENDPOINTS[provider]
            or request.get("region") is not None or (provider != "openrouter" and request.get("route") is not None)):
        return "unsupported", "The direct mapping requires its default endpoint, API version and route"
    if request["model"] not in MODELS[provider]:
        return "unverified", "Model is outside the fixture-qualified matrix"
    if provider == "openrouter" and request.get("route") != GATEWAY_ROUTE:
        return "unsupported", f"Pin the qualified upstream with route = '{GATEWAY_ROUTE}'"
    unverified = sorted(request["generation"].keys() - CONTROLS[provider])
    if unverified:
        return "unverified", "Generation settings outside the fixture matrix: " + ", ".join(unverified)
    options = request.get("search_options", {})
    if request["web_search"] and provider == "mistral" and options.get("tool_version", "web_search") != "web_search":
        return "unsupported", "Only standard Conversations web_search is qualified"
    if request["web_search"] and provider == "openrouter" and options.get("engine", GATEWAY_ENGINE) != GATEWAY_ENGINE:
        return "unsupported", f"Only the pinned {GATEWAY_ENGINE} search engine is qualified"
    if (request["web_search"] and provider == "anthropic"
            and options.get("tool_version", ANTHROPIC_SEARCH) != ANTHROPIC_SEARCH):
        return "unsupported", "The configured search tool version has no direct mapping"
    return "supported", "Request mapping qualified with offline fixtures"


def sent_tool(request):
    """Read the tool and version from the saved request."""
    wire = request.get("wire") or {}
    for tool in wire.get("tools", []):
        if request["provider"] == "xai" and "web_search" in tool:
            return "web_search", "xai_api.Chat/GetCompletion"
        if request["provider"] == "mistral" and tool.get("type") == "web_search":
            return "web_search", "v1/conversations"
        if request["provider"] == "openrouter" and tool.get("type") == "openrouter:web_search":
            return tool["type"], (tool.get("parameters") or {}).get("engine")
        if request["provider"] == "gemini" and "googleSearch" in tool:
            return "google_search", request["api_version"]
        if request["provider"] == "anthropic" and tool.get("name") == "web_search":
            return "web_search", tool["type"]
        if request["provider"] == "openai" and tool.get("type") == "web_search":
            return "web_search", tool["type"]
    return None, None
