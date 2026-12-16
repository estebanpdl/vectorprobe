"""Freeze effective generation controls, capture options and transport policy at admission."""

from ..model_metadata.reasoning_modes import model_modes
from ..model_metadata.rules import for_request, rule_source
from ..providers.openrouter.catalog import snapshot_source
from ..configuration.schema import StudyError


REQUIRED = "api-required, set to model maximum"
SEARCH_EFFORT_WARNING = "web search may be rejected at the requested reasoning effort"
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
            if options.get("engine") == "native" and not for_request(request).get("native_max_uses"):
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


def _manual_budget(model, generation, origins, rules):
    maximum = generation["max_output_tokens"] - 1
    value = generation.get("thinking_budget")
    if value is None:
        if not rules.get("manual_max"):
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
    rules = for_request(request)
    modes = model_modes(provider, model, facts, web_search=request["web_search"], override=request.get("model_rules"))

    def mode_source(key):
        if provider == "openrouter" and key not in rules:
            return snapshot_source(facts) if facts else request.get("gateway_snapshot")
        return rule_source(request, key)

    default_source = mode_source("default_enabled") or {}
    default = {"enabled": modes.default_enabled, "effort": modes.default_effort,
               "model": model, "api_version": request["api_version"], "endpoint": request["endpoint"],
               "route": request.get("route"), "date": default_source.get("date"), "source": default_source.get("source")}
    scoped = scoped or {}
    action = modes.action(assignment, scoped)
    enabled = modes.default_enabled if assignment is None else assignment
    generic = action in {"unverified", "unsupported"}
    issue = None
    mode_key = "on" if assignment else "off"
    if assignment is False and request["web_search"] and "off_search" in rules:
        mode_key = "off_search"
    issue_source = mode_source(mode_key) if generic else None
    if action == "unsupported":
        issue = f"reasoning {'on' if assignment else 'off'} may be rejected on this endpoint"
        # A search-specific warning does not invalidate the model's explicit off control.
        if mode_key == "off_search" and rules.get("off") not in (None, "omit", "unverified", "unsupported"):
            mode_key = "off"
            action = rules["off"]
            generic = False
    if generic:
        action = _generic_action(provider, assignment, generation)
    if provider == "anthropic":
        _required_output(request, entry, generation, origins)
        if entry.get("output_limit") and generation["max_output_tokens"] > entry["output_limit"]:
            issue = "max_output_tokens exceeds the listed model maximum"
            issue_source = dict(source_kind="model catalog", source=(entry.get("sources") or [None])[0],
                                date=entry.get("retrieved"))
    if assignment is not None:
        effort = generation.get("reasoning_effort")
        if ((effort is not None and (effort != "none") != assignment)
                or ("thinking_budget" in generation and (generation["thinking_budget"] != 0) != assignment)
                or ("thinking_level" in generation and not assignment)):
            raise StudyError(f"{model}: generation settings conflict with the reasoning assignment")
        if not generic and not issue:
            issue = modes.conflict(generation, provider, assignment, action, scoped)
            if issue:
                issue_source = mode_source("default_effort")
    if assignment is None:
        if "reasoning_effort" in generation:
            enabled = generation["reasoning_effort"] != "none"
        if "thinking_budget" in generation:
            enabled = generation["thinking_budget"] != 0
            if provider == "anthropic":
                action = "manual"
        if "thinking_level" in generation:
            enabled = True
    if request["web_search"] and generation.get("reasoning_effort") in rules.get("search_excludes", ()):
        issue = SEARCH_EFFORT_WARNING
        issue_source = rule_source(request, "search_excludes")
    if action == "none":
        generation.setdefault("reasoning_effort", "none")
    elif action in ("dynamic", "zero"):
        generation.setdefault("thinking_budget", -1 if action == "dynamic" else 0)
    controls, capture = {}, {}
    if provider == "anthropic":
        if "thinking_budget" in generation and enabled:
            action = "manual"
        if action == "manual":
            reason = _manual_budget(model, generation, origins, rules)
            if reason:
                issue = reason
                issue_source = dict(source_kind="adapter", source=MANUAL_SOURCE, date=None)
            controls["thinking.type"] = "enabled"
        elif action in ("adaptive", "disabled", "between_tools"):
            controls["thinking.type"] = action
        elif enabled and modes.on == "adaptive":
            # The API requires a discriminator to request the default adaptive mode's display.
            controls["thinking.type"] = "adaptive"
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
        elif modes.visibility == "gateway" and rules.get("capture_summary") and "reasoning" in facts.get("parameters", []):
            capture = {"reasoning.summary": "auto"}
    assignment_origin = "generic provider control" if generic else "documented assignment"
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
    source = mode_source(mode_key) if assignment is not None and mode_key in rules else default_source
    reasoning = {"requested": requested, "effective_enabled": enabled, "provider_default": default,
                 "controls": controls, "origins": control_origins, "capture": capture, "capture_origin": capture_origin,
                 "visibility": modes.visibility,
                 "source": source.get("source"), "date": source.get("date")}
    generation_policy = {"effective": generation, "origins": origins,
                         "output_maximum": entry.get("output_limit"), "sources": entry.get("sources", []),
                         "retrieved": entry.get("retrieved"), "manual_budget_source": MANUAL_SOURCE if action == "manual" else None}
    if not issue and (generic or (provider == "mistral" and modes.visibility is None and "reasoning_effort" in generation)):
        issue = f"{model}: reasoning control not confirmed"
        issue_source = issue_source or mode_source("visibility")
    if issue:
        reasoning["eligibility"] = {"status": "unverified", "reason": issue, "provenance": issue_source}
    return {"reasoning": reasoning, "generation_policy": generation_policy,
            "request_timeout": _timeout(request, entry, generation, enabled, timeout)}
