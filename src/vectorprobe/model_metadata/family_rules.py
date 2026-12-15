"""Separate invalid adapter input from dated model expectations."""

from ..configuration.schema import StudyError


def check_generation(provider, model, values):
    """Only enforce controls that the adapter can actually encode."""
    effort = values.get("reasoning_effort")
    if effort is not None:
        if provider not in {"openai", "mistral", "xai", "openrouter"}:
            raise StudyError(f"No reasoning_effort field for {provider}")
        if provider == "xai" and effort not in {"none", "low", "medium", "high", "xhigh"}:
            raise StudyError(f"Unknown gRPC reasoning effort {effort}")
    thinking = {"thinking_level", "thinking_budget"} & values.keys()
    if thinking and provider != "gemini" and not (provider == "anthropic" and thinking == {"thinking_budget"}):
        raise StudyError("thinking_level and thinking_budget apply only to Gemini")
    if len(thinking) > 1:
        raise StudyError("Select one Gemini thinking_level or thinking_budget")


def generation_warning(rules, values, enabled):
    """Return an advisory without changing the requested settings."""
    effort = values.get("reasoning_effort")
    if effort and (effort in rules.get("exclude_efforts", ()) or effort not in rules.get("efforts", [effort])):
        return f"reasoning effort {effort} may be rejected"
    sampling = {"temperature", "top_p"} & values.keys()
    policy = rules.get("sampling")
    if values.get("temperature", 0) > rules.get("temperature_max", 2):
        return "temperature exceeds the listed maximum"
    if sampling:
        if policy == "none" or (policy == "reasoning_off" and (effort or rules.get("default_effort")) != "none"):
            return "sampling controls may be rejected with reasoning enabled"
        if policy in ("exclusive", "default") and len(sampling) > 1:
            return "only one sampling control is expected"
        if policy == "default" and (values.get("temperature", 1) != 1 or values.get("top_p", 0.99) != 0.99):
            return "only default sampling values are expected"
        if enabled and rules.get("thinking_sampling") == "default" and (
                "top_p" in sampling or values.get("temperature", 1) != 1):
            return "extended thinking may reject the sampling settings"
    level, budget = values.get("thinking_level"), values.get("thinking_budget")
    if level and (rules.get("thinking") == "budget" or level not in rules.get("levels", [level])):
        return f"thinking_level {level} may be rejected"
    if budget is not None:
        if rules.get("thinking") == "level":
            return "thinking_budget may require a level instead"
        if budget > 0 and not rules.get("budget_min", 1) <= budget <= rules.get("budget_max", budget):
            return "thinking_budget is outside the listed range"
    return None
