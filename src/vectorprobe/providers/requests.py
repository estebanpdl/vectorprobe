"""Approved direct operations and their SDK arguments."""

import re

from ..adapter import wire_request
from ..schema import StudyError
from ..settings import ENDPOINTS, check_anthropic_generation, generation_settings, search_settings
from .capabilities import ANTHROPIC_SEARCH, assess

PACKAGES = {"openai": "openai", "anthropic": "anthropic", "gemini": "google-genai"}
OPERATIONS = {"openai": "responses.create", "anthropic": "messages.create", "gemini": "models.generate_content"}


def prepare(request, *, check_matrix=True):
    provider = request["provider"]
    if provider not in PACKAGES:
        raise StudyError("Unsupported direct adapter")
    endpoint, version = ENDPOINTS[provider]
    if (request["endpoint"] != endpoint or request["api_version"] != version
            or request.get("route") is not None or request.get("region") is not None):
        raise StudyError("Unsupported direct endpoint, API version, region or route")
    search = request["web_search"]
    if type(search) is not bool or (not search and request.get("search_options")):
        raise StudyError("Expected a boolean search condition and options only when search is on")
    options = search_settings(request.get("search_options", {}), provider, "search")
    if search and check_matrix:
        capability, reason = assess(request)
        if capability != "supported":
            raise StudyError(reason)
    model = request["model"]
    if not isinstance(model, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]*", model):
        raise StudyError("Expected a literal direct model ID")
    prompt, system = request["prompt"], request["system_prompt"]
    if not isinstance(prompt, str) or not prompt.strip() or (system is not None and not isinstance(system, str)):
        raise StudyError("Invalid prompt")
    generation = generation_settings(request["generation"], "generation")
    if provider == "openai":
        return endpoint, wire_request(request | {"generation": generation, "search_options": options}) | {"service_tier": "default"}
    if "reasoning_effort" in generation:
        raise StudyError("Unsupported reasoning setting for this adapter")
    if provider == "anthropic":
        check_anthropic_generation(model, generation)
        generation["max_tokens"] = generation.pop("max_output_tokens")
        # SDK 2.x removed typed sampling arguments. The pinned legacy API still
        # accepts these fields for the qualified model.
        sampling = {key: generation.pop(key) for key in ("temperature", "top_p") if key in generation}
        if sampling:
            generation["extra_body"] = sampling
        if search:
            tool = {"type": ANTHROPIC_SEARCH, "name": "web_search"}
            if "max_uses" in options:
                tool["max_uses"] = options["max_uses"]
            generation.update(tools=[tool], tool_choice={"type": "auto"})
        return endpoint, {"model": model, "service_tier": "standard_only",
                          "messages": [{"role": "user", "content": prompt}],
                          **({"system": system} if system is not None else {}), **generation}
    return f"{endpoint}/{model}:generateContent", {
        "model": model, "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "config": {**generation, "service_tier": "standard", **({"system_instruction": {"parts": [{"text": system}]}}
                                    if system is not None else {}),
                   **({"tools": [{"google_search": {}}]} if search else {}),
                   "automatic_function_calling": {"disable": True}, "automatic_continuation": False},
    }


def fixture_wire(request):
    """Serialize the provider body without constructing a client or resolving a key."""
    _, args = prepare(request, check_matrix=False)
    if request["provider"] == "openai":
        return args
    if request["provider"] == "anthropic":
        extra = args.pop("extra_body", {})
        return args | extra
    config = args["config"]
    wire = {"contents": args["contents"], "serviceTier": config["service_tier"]}
    fields = {"max_output_tokens": "maxOutputTokens", "temperature": "temperature", "top_p": "topP"}
    generation = {wire_key: config[key] for key, wire_key in fields.items() if key in config}
    wire["generationConfig"] = generation
    if "system_instruction" in config:
        wire["systemInstruction"] = config["system_instruction"]
    if "tools" in config:
        wire["tools"] = [{"googleSearch": {}}]
    return wire
