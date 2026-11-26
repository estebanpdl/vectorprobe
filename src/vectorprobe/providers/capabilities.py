"""Versioned qualification of direct request shapes against offline fixtures."""

from dataclasses import dataclass

from ..settings import ENDPOINTS

MATRIX_VERSION = "2026-11-26.3"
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


@dataclass(frozen=True)
class GatewayQualification:
    route: str
    engine: str
    controls: frozenset[str]
    send_zdr_flag: bool
    output_limit: int | None = None


SAMPLING_CONTROLS = frozenset({"max_output_tokens", "temperature", "top_p"})
GATEWAY_MODELS = {
    # The original Mistral wire pins its dedicated ZDR slug without a separate flag.
    "mistralai/mistral-small-2603": GatewayQualification("mistral/zdr", "exa", SAMPLING_CONTROLS, send_zdr_flag=False),
    "reflection/beam-1.0-501b-a23b": GatewayQualification(
        "nebius/fp4", "exa", SAMPLING_CONTROLS, send_zdr_flag=True, output_limit=131072),
}

# Both conditions use the same endpoint, API version and generation controls.
MODELS = {
    "openai": {"gpt-6-luna", "gpt-6.2-astra"},
    "anthropic": {"claude-haiku-4-5", "claude-haiku-4-5-20251001"},
    "gemini": {"gemini-3.5-flash-lite"},
    "xai": {"grok-4.3"},
    "mistral": {"mistral-small-2603"},
    "openrouter": GATEWAY_MODELS.keys(),
}
CONTROLS = {
    "openai": {"max_output_tokens", "reasoning_effort"},
    "anthropic": SAMPLING_CONTROLS,
    "gemini": SAMPLING_CONTROLS,
    "xai": SAMPLING_CONTROLS,
    "mistral": SAMPLING_CONTROLS,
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
    gateway = GATEWAY_MODELS[request["model"]] if provider == "openrouter" else None
    if gateway and request.get("route") != gateway.route:
        return "unsupported", f"Pin the qualified upstream with route = '{gateway.route}'"
    controls = gateway.controls if gateway else CONTROLS[provider]
    unverified = sorted(request["generation"].keys() - controls)
    if unverified:
        return "unverified", "Generation settings outside the fixture matrix: " + ", ".join(unverified)
    output_tokens = request["generation"].get("max_output_tokens")
    if (gateway and gateway.output_limit is not None and type(output_tokens) is int
            and output_tokens > gateway.output_limit):
        return "unsupported", f"The {gateway.route} endpoint allows at most {gateway.output_limit} output tokens"
    options = request.get("search_options", {})
    if request["web_search"] and provider == "mistral" and options.get("tool_version", "web_search") != "web_search":
        return "unsupported", "Only standard Conversations web_search is qualified"
    if request["web_search"] and gateway and options.get("engine", gateway.engine) != gateway.engine:
        return "unsupported", f"Only the pinned {gateway.engine} search engine is qualified"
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
