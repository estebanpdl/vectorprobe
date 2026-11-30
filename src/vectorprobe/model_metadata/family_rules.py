"""Generation constraints for the pinned provider API versions."""

import re

from ..configuration.schema import StudyError


def check_anthropic_generation(model, values):
    sampling = {"temperature", "top_p"} & values.keys()
    default_only = model.startswith(("claude-fable-5", "claude-mythos-5", "claude-mythos-preview", "claude-opus-5",
                                     "claude-opus-4-7", "claude-opus-4-8", "claude-sonnet-5", "claude-haiku-5"))
    exclusive = default_only or model.startswith(("claude-opus-4-1", "claude-opus-4-5", "claude-opus-4-6",
                                                 "claude-sonnet-4-5", "claude-sonnet-4-6", "claude-haiku-4-5"))
    if (exclusive and len(sampling) > 1) or values.get("temperature", 0) > 1:
        raise StudyError("Select one Anthropic sampling setting in the range [0, 1]")
    if default_only and (values.get("temperature", 1) != 1 or values.get("top_p", 0.99) != 0.99):
        raise StudyError(f"{model} accepts only its default sampling values on this Messages API version")


def check_generation(provider, model, values):
    effort = values.get("reasoning_effort")
    sampling = {"temperature", "top_p"} & values.keys()
    if effort is not None and provider == "mistral":
        from .reasoning_modes import model_modes
        modes = model_modes(provider, model)
        if (modes.visibility is None or effort not in {"none", "high"}
                or (effort == "none" and modes.off == "unsupported")):
            raise StudyError(f"No established reasoning_effort mapping for {model}")
    elif effort is not None and provider not in {"openai", "xai", "openrouter"}:
        raise StudyError(f"No established reasoning_effort mapping for {provider}")
    thinking = {"thinking_level", "thinking_budget"} & values.keys()
    if thinking and provider != "gemini" and not (provider == "anthropic" and thinking == {"thinking_budget"}):
        raise StudyError("thinking_level and thinking_budget apply only to Gemini")
    if provider == "anthropic":
        check_anthropic_generation(model, values)
    if provider == "openai":
        if effort and model.startswith(("gpt-4o", "gpt-4.1", "gpt-4-turbo", "gpt-3.5")):
            raise StudyError(f"{model} does not support reasoning effort")
        mandatory = model.startswith(("gpt-6.2-astra", "gpt-6.2-sol", "gpt-6.1-sol", "gpt-6-astra"))
        if model.startswith(("gpt-6.2-astra", "gpt-6.2-sol", "gpt-6.1-terra", "gpt-6-luna")) and effort in {"minimal", "ultra"}:
            raise StudyError(f"{model} does not support reasoning effort {effort}")
        if mandatory and (sampling or effort in {"none", "minimal"}):
            raise StudyError(f"{model} requires reasoning and rejects sampling controls")
        if sampling and re.match(r"^(o[134](?:-|$)|gpt-5(?:$|-(?:mini|nano|pro|20)))", model):
            raise StudyError(f"{model} rejects sampling controls")
        conditional = model.startswith(("gpt-5.1", "gpt-5.2", "gpt-5.4", "gpt-6-luna", "gpt-6-sol", "gpt-6.1-terra"))
        default_effort = "none" if model.startswith(("gpt-5.1", "gpt-5.2", "gpt-5.4")) else "medium"
        if conditional and sampling and (effort or default_effort) != "none":
            raise StudyError(f"{model} accepts sampling controls only with reasoning effort none")
    if provider == "xai" and effort:
        if effort not in {"none", "low", "medium", "high", "xhigh"} or (model.startswith(("grok-4.5", "grok-4.6", "grok-4.7")) and effort == "none"):
            raise StudyError(f"{model} cannot send reasoning effort {effort}")
        if model.startswith(("grok-4.3", "grok-4.5")) and effort == "xhigh":
            raise StudyError(f"{model} does not support xhigh reasoning")
    if provider != "gemini" or not thinking:
        return
    if len(thinking) > 1:
        raise StudyError("Select one Gemini thinking_level or thinking_budget")
    level, budget = values.get("thinking_level"), values.get("thinking_budget")
    if level and model.startswith("gemini-2.5-"):
        raise StudyError(f"{model} uses thinking_budget")
    if budget is not None:
        if model.startswith(("gemini-4-", "gemini-3-", "gemini-3.")):
            raise StudyError(f"{model} uses thinking_level")
        if model.startswith("gemini-2.5-pro") and budget != -1 and not 128 <= budget <= 32768:
            raise StudyError("Gemini 2.5 Pro thinking_budget must be -1 or between 128 and 32768")
        if model.startswith("gemini-2.5-flash") and budget not in {-1, 0}:
            minimum = 512 if model.startswith("gemini-2.5-flash-lite") else 1
            if not minimum <= budget <= 24576:
                raise StudyError(f"{model} thinking_budget must be -1, 0, or between {minimum} and 24576")
        return
    limits = {"gemini-4-carbon": {"low", "medium", "high"}, "gemini-4-argon": {"low", "medium", "high"},
              "gemini-4-hydrogen": {"low", "medium", "high", "xhigh"}, "gemini-4-neon": {"low", "medium", "high", "xhigh"},
              "gemini-3.1-pro": {"low", "medium", "high"}, "gemini-3-pro": {"low", "high"},
              "gemini-3.8-flash": {"low", "medium", "high"}, "gemini-3.5-flash-lite": {"minimal", "low", "medium", "high"}}
    for prefix, allowed in limits.items():
        if model.startswith(prefix) and level not in allowed:
            raise StudyError(f"{model} does not support thinking_level {level}")
