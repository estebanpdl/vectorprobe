"""Approved direct operations and their SDK arguments."""

import re

from ..execution.adapter import wire_request
from ..configuration.schema import StudyError
from ..model_metadata.family_rules import check_generation
from ..planning.request_policy import effective_generation
from ..configuration.settings import ENDPOINTS, generation_settings, search_settings
from .openrouter import catalog as gateway_catalog, search as gateway_search
from .capabilities import ANTHROPIC_SEARCH, assess

PACKAGES = {"openai": "openai", "anthropic": "anthropic", "gemini": "google-genai",
            "xai": "xai-sdk", "mistral": "mistralai", "openrouter": "openrouter"}
OPERATIONS = {"openai": "responses.create", "anthropic": "messages.create", "gemini": "models.generate_content",
              "xai": "/xai_api.Chat/GetCompletion", "mistral": "beta.conversations.start",
              "openrouter": "beta.responses.send"}


def prepare(request, *, check_matrix=True):
    provider = request["provider"]
    if provider not in PACKAGES:
        raise StudyError("Unsupported direct adapter")
    endpoint, version = ENDPOINTS[provider]
    if (request["endpoint"] != endpoint or request["api_version"] != version
            or (provider != "openrouter" and request.get("route") is not None) or request.get("region") is not None):
        raise StudyError("Unsupported direct endpoint, API version, region or route")
    search = request["web_search"]
    location = request.get("search_location")
    fields = location["fields"] if location else {}
    if type(search) is not bool or (not search and request.get("search_options")):
        raise StudyError("Expected a boolean search condition and options only when search is on")
    model = request["model"]
    pattern = gateway_catalog.LITERAL if provider == "openrouter" else r"[a-zA-Z0-9][a-zA-Z0-9._:-]*"
    if not isinstance(model, str) or not re.fullmatch(pattern, model):
        raise StudyError("Expected a literal direct model ID")
    prompt, system = request["prompt"], request["system_prompt"]
    if not isinstance(prompt, str) or not prompt.strip() or (system is not None and not isinstance(system, str)):
        raise StudyError("Invalid prompt")
    generation = generation_settings(effective_generation(request), "generation")
    reasoning = request.get("reasoning", {})
    capture = reasoning.get("capture", {})
    controls = reasoning.get("controls", {})
    check_generation(provider, model, generation)
    options = search_settings(request.get("search_options", {}), provider, "search")
    if check_matrix or provider in ("xai", "mistral", "openrouter"):
        capability, reason = assess(request)
        if capability == "unsupported":
            raise StudyError(reason)
    if provider == "xai":
        from .xai.rpc import arguments
        return endpoint, arguments(model, prompt, system, generation, search, fields) | capture
    if provider == "mistral":
        completion = generation.copy()
        if "max_output_tokens" in completion:
            completion["max_tokens"] = completion.pop("max_output_tokens")
        if search:
            completion["tool_choice"] = "auto"
        return endpoint, {"inputs": prompt, "model": model, "store": False,
                          **({"instructions": system} if system is not None else {}),
                          **({"completion_args": completion} if completion else {}),
                          **({"tools": [{"type": "web_search"}]} if search else {})}
    if provider == "openrouter":
        facts = gateway_catalog.request_endpoint(request)
        routing = {"allow_fallbacks": request.get("gateway_defaults", False), "require_parameters": True}
        if facts:
            routing["only"] = [facts["tag"]]
        if "gateway_pool" in request:
            pool = [endpoint["tag"] for endpoint in request["gateway_pool"]]
            if not pool or pool[0] != facts["tag"] or len(pool) != len(set(pool)):
                raise StudyError("Invalid saved OpenRouter fallback pool")
            routing.update(only=pool, order=[facts["tag"]], allow_fallbacks=True)
        if request.get("gateway_zdr") or (request.get("wire") or {}).get("provider", {}).get("zdr"):
            routing["zdr"] = True
        if "reasoning_effort" in generation:
            generation["reasoning"] = {"effort": generation.pop("reasoning_effort")}
        if "reasoning.enabled" in controls:
            generation["reasoning"] = {"enabled": controls["reasoning.enabled"]}
        if "reasoning.summary" in capture:
            generation.setdefault("reasoning", {})["summary"] = capture["reasoning.summary"]
        return endpoint, {"input": prompt, "model": model, "service_tier": "default", **generation,
                          "provider": routing,
                          "plugins": [{"id": "web", "enabled": False}],
                          **({"instructions": system} if system is not None else {}),
                          **(gateway_search.wire_fields(options, fields) if search else {})}
    if provider == "openai":
        args = wire_request(request | {"generation": generation, "search_options": options}) | {"service_tier": "default"}
        if search and location is not None:
            args["tools"][0]["user_location"] = {"type": "approximate", **fields}
        if capture:
            args.setdefault("reasoning", {})["summary"] = capture["reasoning.summary"]
            args.setdefault("include", []).extend(capture["include"])
        return endpoint, args
    if "reasoning_effort" in generation:
        raise StudyError("Unsupported reasoning setting for this adapter")
    if provider == "anthropic":
        if "max_output_tokens" not in generation:
            raise StudyError(f"{model}: Messages requires max_tokens. Set generation.max_output_tokens.")
        generation["max_tokens"] = generation.pop("max_output_tokens")
        if "thinking.type" in controls:
            thinking = {"type": controls["thinking.type"]}
            if "thinking_budget" in generation:
                thinking["budget_tokens"] = generation.pop("thinking_budget")
            if "thinking.display" in capture:
                thinking["display"] = capture["thinking.display"]
            generation["thinking"] = thinking
        # SDK 2.x removed typed sampling arguments. The pinned legacy API still
        # accepts these fields for the qualified model.
        sampling = {key: generation.pop(key) for key in ("temperature", "top_p") if key in generation}
        if sampling:
            generation["extra_body"] = sampling
        if search:
            tool = {"type": ANTHROPIC_SEARCH, "name": "web_search"}
            if fields:
                tool["user_location"] = {"type": "approximate", **fields}
            if "max_uses" in options:
                tool["max_uses"] = options["max_uses"]
            generation.update(tools=[tool], tool_choice={"type": "auto"})
        return endpoint, {"model": model, "service_tier": "standard_only",
                          "messages": [{"role": "user", "content": prompt}],
                          **({"system": system} if system is not None else {}), **generation}
    thinking = {}
    if "thinking_level" in generation:
        thinking["thinkingLevel"] = generation.pop("thinking_level").upper()
    if "thinking_budget" in generation:
        thinking["thinkingBudget"] = generation.pop("thinking_budget")
    if capture:
        thinking["includeThoughts"] = capture["thinkingConfig.includeThoughts"]
    # google-genai 3.6 serializes typed nested thinking fields in snake_case.
    # Supply the canonical v1beta REST field names through its per-call body option.
    if thinking:
        generation["http_options"] = {"extra_body": {"generationConfig": {"thinkingConfig": thinking}}}
    return f"{endpoint}/{model}:generateContent", {
        "model": model, "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "config": {**generation, "service_tier": "standard", **({"system_instruction": {"parts": [{"text": system}]}}
                                    if system is not None else {}),
                   **({"tools": [{"google_search": {}}]} if search else {}),
                   "automatic_function_calling": {"disable": True}, "automatic_continuation": False},
    }


def fixture_wire(request):
    """Serialize the provider body locally without resolving a key."""
    _, args = prepare(request, check_matrix=False)
    if request["provider"] == "xai":
        from .xai.rpc import request_wire
        return request_wire(args)
    if request["provider"] == "mistral":
        return args | {"stream": False}
    if request["provider"] == "openrouter":
        return args | {"store": False, "stream": False}
    if request["provider"] == "openai":
        return args
    if request["provider"] == "anthropic":
        extra = args.pop("extra_body", {})
        return args | extra
    config = args["config"]
    wire = {"contents": args["contents"], "serviceTier": config["service_tier"]}
    fields = {"max_output_tokens": "maxOutputTokens", "temperature": "temperature", "top_p": "topP"}
    generation = {wire_key: config[key] for key, wire_key in fields.items() if key in config}
    if "http_options" in config:
        generation.update(config["http_options"]["extra_body"]["generationConfig"])
    wire["generationConfig"] = generation
    if "system_instruction" in config:
        wire["systemInstruction"] = config["system_instruction"]
    if "tools" in config:
        wire["tools"] = [{"googleSearch": {}}]
    return wire
