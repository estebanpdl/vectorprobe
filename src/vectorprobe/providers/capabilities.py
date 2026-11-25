"""Versioned qualification of direct request shapes against offline fixtures."""

from ..settings import ENDPOINTS

MATRIX_VERSION = "2026-11-25.1"
ANTHROPIC_SEARCH = "web_search_20250305"
LEGACY_OPENAI = "openai-responses-fixture/1"
ADAPTERS = {
    "openai": "openai-responses-fixture/2",
    "anthropic": "anthropic-messages-fixture/1",
    "gemini": "gemini-generate-content-fixture/1",
}

# Both conditions use the same endpoint, API version and generation controls.
MODELS = {
    "openai": {"gpt-6-luna", "gpt-6.2-astra"},
    "anthropic": {"claude-haiku-4-5", "claude-haiku-4-5-20251001"},
    "gemini": {"gemini-3.5-flash-lite"},
}
CONTROLS = {
    "openai": {"max_output_tokens", "reasoning_effort"},
    "anthropic": {"max_output_tokens", "temperature", "top_p"},
    "gemini": {"max_output_tokens", "temperature", "top_p"},
}


def assess(request):
    provider = request["provider"]
    if provider not in MODELS:
        return "unverified", "No offline mapping for this provider"
    if ((request["endpoint"], request["api_version"]) != ENDPOINTS[provider]
            or request.get("region") is not None or request.get("route") is not None):
        return "unsupported", "The direct mapping requires its default endpoint, API version and route"
    if request["model"] not in MODELS[provider]:
        return "unverified", "Model is outside the fixture-qualified matrix"
    unverified = sorted(request["generation"].keys() - CONTROLS[provider])
    if unverified:
        return "unverified", "Generation settings outside the fixture matrix: " + ", ".join(unverified)
    options = request.get("search_options", {})
    if (request["web_search"] and provider == "anthropic"
            and options.get("tool_version", ANTHROPIC_SEARCH) != ANTHROPIC_SEARCH):
        return "unsupported", "The configured search tool version has no direct mapping"
    return "supported", "Request mapping qualified with offline fixtures"


def sent_tool(request):
    """Read the tool and version from the saved HTTP body."""
    wire = request.get("wire") or {}
    for tool in wire.get("tools", []):
        if request["provider"] == "gemini" and "googleSearch" in tool:
            return "google_search", request["api_version"]
        if request["provider"] == "anthropic" and tool.get("name") == "web_search":
            return "web_search", tool["type"]
        if request["provider"] == "openai" and tool.get("type") == "web_search":
            return "web_search", tool["type"]
    return None, None
