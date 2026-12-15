"""Freeze effective generation controls, capture options and transport policy at admission."""

from ..model_metadata.reasoning_modes import DATE, SOURCES, model_modes
from ..configuration.schema import StudyError


REQUIRED = "api-required, set to model maximum"
MINIMAL_SEARCH_CONFLICT = "Responses web search is unavailable at GPT-5 minimal reasoning effort"
MANUAL_SOURCE = "https://platform.claude.com/docs/en/build-with-claude/extended-thinking"
WORKER_GRACE = 30
# Keep whole seconds representable by Windows socket polling and millisecond SDK options.
MAX_TRANSPORT_SECONDS = (2**31 - 1) // 1000
UNKNOWN_WINDOW = 1_048_576


def transport_deadlines(request, seconds):
    """Apply the transport ceiling at execution, including for saved admissions."""
    policy = request.get("request_timeout") or {
        "transport": "unary-grpc" if request["provider"] == "xai" else "non-streaming-http",
        "basis": {"origin": "saved operations"},
    }
    effective = min(seconds, MAX_TRANSPORT_SECONDS)
    return policy | {"seconds": seconds, "transport_seconds": effective, "worker_seconds": effective + WORKER_GRACE}


def _timeout(request, entry, generation, enabled, explicit):
    transport = "unary-grpc" if request["provider"] == "xai" else "non-streaming-http"
    if explicit is not None:
        seconds, basis = explicit, {"origin": "explicit TOML"}
    else:
        output = generation.get("max_output_tokens") or entry.get("output_limit")
        context = entry.get("input_limit")
        fallback = output is None
        tokens = output or context or UNKNOWN_WINDOW
        separate = 0
        if enabled is not False and request["provider"] in ("gemini", "xai"):
            budget = generation.get("thinking_budget")
            separate = budget if budget is not None and budget >= 0 else (entry.get("thinking_limit") or context or UNKNOWN_WINDOW)
        search = request["web_search"]
        tool_limit = request["search_options"].get("max_uses") if search else 0
        if search and request["provider"] == "openrouter":
            options = request["search_options"]
            if options.get("engine") == "native" and not request["model"].startswith("anthropic/"):
                tool_limit = None
            steps = options.get("max_tool_calls")
            if steps is not None:
                tool_limit = min(steps, tool_limit) if tool_limit is not None else steps
        rounds = (tool_limit + 1) if tool_limit is not None else 2
        # For an uncapped tool loop the number of server turns is itself an assumption.
        seconds = (tokens + separate) * rounds + 300
        basis = {"origin": "generation envelope", "output_tokens": tokens, "separate_thinking_tokens": separate,
                 "output_basis": ("context window" if context else "fallback window") if fallback else "output maximum",
                 "tokens_per_second": 1, "transport_overhead_seconds": 300, "generation_rounds": rounds,
                 "rounds_basis": "assumed tool round" if tool_limit is None else "configured tool limit"}
    return {"seconds": seconds, "worker_seconds": seconds + WORKER_GRACE, "transport": transport, "basis": basis}


def effective_generation(request):
    return request.get("generation_policy", {}).get("effective", request["generation"])


def _required_output(request, entry, generation, origins):
    limit = entry.get("output_limit")
    if "max_output_tokens" not in generation:
        if limit is None:
            raise StudyError(f"{request['model']}: Messages requires max_tokens. Set generation.max_output_tokens "
                             "in TOML because this operation has no dated output maximum.")
        generation["max_output_tokens"] = limit
        origins["max_output_tokens"] = REQUIRED
    elif limit and generation["max_output_tokens"] > limit:
        raise StudyError(f"{request['model']}: max_output_tokens exceeds the dated Messages maximum of {limit}")


def _manual_budget(model, generation, origins):
    maximum = generation["max_output_tokens"] - 1
    value = generation.get("thinking_budget")
    if value is None:
        if not model.startswith(("claude-haiku-4-5", "claude-opus-4-5", "claude-sonnet-4-5")):
            raise StudyError(f"{model}: Messages thinking.budget_tokens has no qualified maximum. "
                             "Set generation.thinking_budget in TOML.")
        value = maximum
        generation["thinking_budget"] = value
        origins["thinking_budget"] = REQUIRED
    if not 1024 <= value <= maximum:
        return "Messages requires 1024 <= thinking_budget < max_output_tokens"
    return None


def _generic_action(provider, enabled, generation):
    """Apply an explicit arm using the adapter's controls without inferring a model default."""
    if provider == "openrouter":
        return "gateway_enabled" if enabled else "gateway_disabled"
    if provider == "anthropic":
        if enabled and "thinking_budget" in generation:
            return "manual"
        return "adaptive" if enabled else "disabled"
    if provider == "gemini":
        if enabled and "thinking_level" in generation:
            return "omit"
        return "dynamic" if enabled else "zero"
    effort = "high" if provider == "mistral" else "medium"
    generation.setdefault("reasoning_effort", effort if enabled else "none")
    return "omit"


def admission_policy(request, assignment, entry, *, timeout=None, scoped=None):
    provider, model = request["provider"], request["model"]
    generation = request["generation"].copy()
    origins = dict.fromkeys(generation, "explicit TOML")
    facts = request.get("gateway_endpoint") or {}
    modes = model_modes(provider, model, facts, web_search=request["web_search"])
    default = {"enabled": modes.default_enabled, "effort": modes.default_effort,
               "model": model, "api_version": request["api_version"], "endpoint": request["endpoint"],
               "route": request.get("route"), "date": facts.get("retrieved_at", DATE)[:10],
               "source": facts.get("source", modes.default_source or SOURCES[provider])}
    scoped = scoped or {}
    action = modes.action(assignment, scoped)
    enabled = modes.default_enabled if assignment is None else assignment
    uncertain = action == "unverified"
    if uncertain:
        action = _generic_action(provider, assignment, generation)
    issue = None
    if action == "unsupported":
        detail = "default-effort enablement" if assignment else "disabled mode"
        issue = (action, f"{model}: {detail} is {action} on this endpoint")
        if assignment and modes.default_effort == "none":
            issue = (action, f"{model} defaults to none. Enabling reasoning requires an explicit non-default effort.")
    if provider == "anthropic" and not issue:
        _required_output(request, entry, generation, origins)
    if assignment is not None and not issue:
        if uncertain:
            # A supplied on value need only enable reasoning when no default is known.
            effort = generation.get("reasoning_effort")
            conflict = None
            if ((effort is not None and (effort != "none") != assignment)
                    or ("thinking_budget" in generation and (generation["thinking_budget"] != 0) != assignment)
                    or ("thinking_level" in generation and not assignment)):
                conflict = "Generation settings conflict with the reasoning assignment"
        else:
            conflict = modes.conflict(generation, provider, assignment, action, scoped)
        if conflict:
            issue = ("unsupported", conflict)
    if assignment is None:
        if "reasoning_effort" in generation:
            enabled = generation["reasoning_effort"] != "none"
        if "thinking_budget" in generation:
            enabled = generation["thinking_budget"] != 0
            if provider == "anthropic" and modes.on == "manual":
                action = "manual"
        if "thinking_level" in generation:
            enabled = True
    if (provider == "openai" and (model == "gpt-5" or model.startswith("gpt-5-"))
            and request["web_search"] and generation.get("reasoning_effort") == "minimal"):
        issue = ("unsupported", MINIMAL_SEARCH_CONFLICT)
    if action == "none":
        generation.setdefault("reasoning_effort", "none")
    elif action in ("dynamic", "zero"):
        generation.setdefault("thinking_budget", -1 if action == "dynamic" else 0)
    controls, capture = {}, {}
    if provider == "anthropic":
        if action == "manual":
            reason = _manual_budget(model, generation, origins)
            if reason:
                issue = ("unsupported", reason)
            controls["thinking.type"] = "enabled"
        elif "thinking_budget" in generation:
            issue = ("unsupported", f"{model}: thinking_budget requires manual extended thinking")
        elif action in ("adaptive", "disabled", "between_tools"):
            controls["thinking.type"] = action
        elif enabled and modes.on == "adaptive":
            # The API requires a discriminator to request the default adaptive mode's display.
            controls["thinking.type"] = "adaptive"
        if enabled and ("top_p" in generation or generation.get("temperature", 1) != 1):
            issue = ("unsupported", "Extended thinking requires compatible Messages sampling settings")
    if action in ("gateway_enabled", "gateway_disabled") and "reasoning_effort" not in generation:
        controls["reasoning.enabled"] = action == "gateway_enabled"
    paths = {"openai": "reasoning.effort", "openrouter": "reasoning.effort", "xai": "reasoning_effort",
             "mistral": "completion_args.reasoning_effort"}
    if "reasoning_effort" in generation and provider in paths:
        effort = generation["reasoning_effort"]
        controls[paths[provider]] = "EFFORT_" + effort.upper() if provider == "xai" else effort
    if "thinking_budget" in generation:
        field = "thinking.budget_tokens" if provider == "anthropic" else "thinkingConfig.thinkingBudget"
        controls[field] = generation["thinking_budget"]
    if "thinking_level" in generation:
        controls["thinkingConfig.thinkingLevel"] = generation["thinking_level"].upper()
    if enabled and not issue:
        if modes.visibility == "responses":
            capture = {"reasoning.summary": "auto", "include": ["reasoning.encrypted_content"]}
        elif modes.visibility == "anthropic":
            capture = {"thinking.display": "summarized"}
        elif modes.visibility == "gemini":
            capture = {"thinkingConfig.includeThoughts": True}
        elif modes.visibility == "xai":
            capture = {"use_encrypted_content": True}
        elif modes.visibility == "gateway" and model.startswith("openai/") and "reasoning" in facts.get("parameters", []):
            capture = {"reasoning.summary": "auto"}
    assignment_origin = "generic provider control" if uncertain else "documented assignment"
    for key in generation:
        origins.setdefault(key, assignment_origin)
    for key in ("max_output_tokens", "reasoning_effort", "thinking_budget"):
        origins.setdefault(key, "omitted")
    requested = "provider_default" if assignment is None else "on" if assignment else "off"
    control_origins = {}
    for key in controls:
        if key in paths.values():
            origin = origins.get("reasoning_effort")
        elif key.endswith(("budget_tokens", "thinkingBudget")):
            origin = origins.get("thinking_budget")
        elif key.endswith("thinkingLevel"):
            origin = origins.get("thinking_level")
        else:
            origin = None
        if key == "thinking.type" and action == "manual" and "thinking_budget" in request["generation"]:
            origin = "enabled by explicit TOML budget"
        control_origins[key] = origin or ("documented provider default" if assignment is None else assignment_origin)
    capture_origin = "requested" if capture else "automatic" if enabled and modes.visibility in ("gateway", "automatic") else None
    reasoning = {"requested": requested, "effective_enabled": enabled, "provider_default": default,
                 "controls": controls, "origins": control_origins, "capture": capture, "capture_origin": capture_origin,
                 "visibility": modes.visibility,
                 "source": SOURCES[provider], "date": DATE}
    generation_policy = {"effective": generation, "origins": origins,
                         "output_maximum": entry.get("output_limit"), "sources": entry.get("sources", []),
                         "retrieved": entry.get("retrieved"), "manual_budget_source": MANUAL_SOURCE if action == "manual" else None}
    if issue:
        reasoning["eligibility"] = {"status": issue[0], "reason": issue[1]}
    elif uncertain or (provider == "mistral" and modes.visibility is None and "reasoning_effort" in generation):
        reasoning["eligibility"] = {"status": "unverified", "reason": f"{model}: reasoning control not confirmed"}
    return {"reasoning": reasoning, "generation_policy": generation_policy,
            "request_timeout": _timeout(request, entry, generation, enabled, timeout)}
