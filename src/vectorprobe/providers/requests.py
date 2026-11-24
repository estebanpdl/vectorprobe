"""Approved direct operations and their SDK arguments."""

import re

from ..adapter import wire_request
from ..schema import StudyError
from ..settings import ENDPOINTS, check_anthropic_generation, generation_settings

PACKAGES = {"openai": "openai", "anthropic": "anthropic", "gemini": "google-genai"}
OPERATIONS = {"openai": "responses.create", "anthropic": "messages.create", "gemini": "models.generate_content"}


def prepare(request):
    provider = request["provider"]
    if provider not in PACKAGES:
        raise StudyError("Unsupported direct adapter")
    endpoint, version = ENDPOINTS[provider]
    if (request["endpoint"] != endpoint or request["api_version"] != version
            or request.get("route") is not None or request.get("region") is not None):
        raise StudyError("Unsupported direct endpoint, API version, region or route")
    if request["web_search"] is not False or request.get("search_options"):
        raise StudyError("This adapter requires search off")
    model = request["model"]
    if not isinstance(model, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]*", model):
        raise StudyError("Expected a literal direct model ID")
    prompt, system = request["prompt"], request["system_prompt"]
    if not isinstance(prompt, str) or not prompt.strip() or (system is not None and not isinstance(system, str)):
        raise StudyError("Invalid prompt")
    generation = generation_settings(request["generation"], "generation")
    if provider == "openai":
        return endpoint, wire_request(request | {"generation": generation}) | {"service_tier": "default"}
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
        return endpoint, {"model": model, "service_tier": "standard_only",
                          "messages": [{"role": "user", "content": prompt}],
                          **({"system": system} if system is not None else {}), **generation}
    return f"{endpoint}/{model}:generateContent", {
        "model": model, "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "config": {**generation, "service_tier": "standard", **({"system_instruction": {"parts": [{"text": system}]}}
                                    if system is not None else {}),
                   "automatic_function_calling": {"disable": True}, "automatic_continuation": False},
    }
