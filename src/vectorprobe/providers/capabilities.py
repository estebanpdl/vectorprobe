"""Versioned qualification of direct request shapes against offline fixtures."""

from .openrouter import catalog as gateway_catalog, search as gateway_search
from ..model_metadata.family_rules import check_generation
from ..planning.request_policy import effective_generation
from ..configuration.schema import StudyError
from ..configuration.search_locations import qualification
from ..configuration.settings import ENDPOINTS

MATRIX_VERSION = "2026-12-15.1"
ANTHROPIC_SEARCH = "web_search_20250305"
DIRECT_MAPPING = "The direct mapping requires its default endpoint, API version and route"
LEGACY_OPENAI = "openai-responses-fixture/1"
ADAPTERS = {
    "openai": "openai-responses-fixture/2",
    "anthropic": "anthropic-messages-fixture/1",
    "gemini": "gemini-generate-content-fixture/1",
    "xai": "xai-grpc-chat/1",
    "mistral": "mistral-conversations/1",
    "openrouter": "openrouter-responses/1",
}


SAMPLING_CONTROLS = frozenset({"max_output_tokens", "temperature", "top_p"})
CONTROLS = {
    "openai": SAMPLING_CONTROLS | {"reasoning_effort"},
    "anthropic": SAMPLING_CONTROLS | {"thinking_budget"},
    "gemini": SAMPLING_CONTROLS | {"thinking_level", "thinking_budget"},
    "xai": SAMPLING_CONTROLS | {"reasoning_effort"},
    "mistral": SAMPLING_CONTROLS | {"reasoning_effort"},
    "openrouter": SAMPLING_CONTROLS | {"reasoning_effort"},
}


def endpoint_conflicts(request):
    provider = request["provider"]
    endpoint, version = ENDPOINTS[provider]
    expected = {"endpoint": endpoint, "api_version": version, "region": None}
    if provider != "openrouter":
        expected["route"] = None
    return [key for key, value in expected.items() if request.get(key) != value]


def search_tool_issue(request):
    if not request["web_search"]:
        return None
    options = request.get("search_options", {})
    if request["provider"] == "mistral" and options.get("tool_version", "web_search") != "web_search":
        return "Only standard Conversations web_search is qualified"
    if request["provider"] == "anthropic" and options.get("tool_version", ANTHROPIC_SEARCH) != ANTHROPIC_SEARCH:
        return "The configured search tool version has no direct mapping"
    return None


def assess(request):
    provider = request["provider"]
    if provider not in CONTROLS:
        return "unverified", "No offline mapping for this provider"
    if endpoint_conflicts(request):
        return "unsupported", DIRECT_MAPPING
    location = qualification(request)
    if location and location[0] == "unsupported":
        return location
    eligibility = request.get("reasoning", {}).get("eligibility")
    if eligibility and eligibility["status"] == "unsupported":
        return eligibility["status"], eligibility["reason"]
    generation = effective_generation(request)
    try:
        check_generation(provider, request["model"], generation)
    except StudyError as exc:
        return "unsupported", str(exc)
    unverified = sorted(generation.keys() - CONTROLS[provider])
    if unverified:
        return "unverified", "Generation settings outside the fixture matrix: " + ", ".join(unverified)
    if provider == "openrouter":
        try:
            gateway_search.validate_options(request.get("search_options", {}), "search")
            facts = gateway_catalog.request_endpoint(request)
        except StudyError as exc:
            return "unsupported", str(exc)
        if request["web_search"]:
            if issue := gateway_search.check_native(facts, request["model"], request.get("search_options", {})):
                return "unverified", issue
    if issue := search_tool_issue(request):
        return "unsupported", issue
    if location:
        return location
    if eligibility:
        return eligibility["status"], eligibility["reason"]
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
