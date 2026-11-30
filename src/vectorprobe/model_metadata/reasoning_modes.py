"""Dated model and route mappings for a default-effort reasoning comparison."""

from dataclasses import dataclass
import re


SOURCES = {
    "openai": "https://developers.openai.com/api/docs/guides/reasoning#reasoning-effort",
    "anthropic": "https://platform.claude.com/docs/en/build-with-claude/thinking#configuring-thinking",
    "gemini": "https://aistudio.google.com/docs/thinking#thinking-levels",
    "xai": "https://docs.x.ai/developers/model-capabilities/text/reasoning",
    "mistral": "https://docs.mistral.ai/inference/conversations/reasoning",
    "openrouter": "https://openrouter.ai/docs/guides/best-practices/reasoning-tokens#discovering-per-model-reasoning-options",
}
DATE = "2026-11-27"
CLAUDE_EFFORT = "https://platform.claude.com/docs/en/build-with-claude/effort"
MISTRAL_MEDIUM_EFFORT = "https://docs.mistral.ai/resources/cookbooks/mistral-reasoning#reasoning-modes"


@dataclass(frozen=True)
class Modes:
    default_enabled: bool | None = None
    default_effort: str | None = None
    on: str = "unverified"
    off: str = "unverified"
    visibility: str | None = None
    default_source: str | None = None

    def action(self, assignment, scoped):
        if assignment is None:
            return "omit"
        if not assignment:
            return self.off
        # An explicit effort can turn on a model whose default is off or unknown.
        # The adapter or endpoint listing must still qualify that exact value.
        if "reasoning_effort" in scoped and (self.visibility == "gateway" or self.default_effort == "none"):
            return "omit"
        return self.on

    def conflict(self, generation, provider, enabled, action, scoped):
        """Inherited controls must implement the default assignment for this arm."""
        if enabled and scoped:
            generation = {key: value for key, value in generation.items() if key not in scoped}
        effort = generation.get("reasoning_effort")
        if effort is not None:
            expected = self.default_effort if enabled else "none"
            if effort != expected or (enabled and effort == "none"):
                return "TOML reasoning_effort conflicts with the default-effort assignment"
        level = generation.get("thinking_level")
        if level is not None and (not enabled or level != self.default_effort):
            return "TOML thinking_level conflicts with the reasoning assignment"
        budget = generation.get("thinking_budget")
        if budget is not None and not (action == "manual" or
                (provider == "gemini" and budget == (-1 if enabled else 0))):
            return "TOML thinking_budget conflicts with the reasoning assignment"
        return None


def gateway_modes(facts):
    meta = facts.get("reasoning") or {}
    if not isinstance(meta, dict):
        return Modes()
    default = meta.get("default_enabled")
    mandatory = meta.get("mandatory")
    effort = meta.get("default_effort")
    # An omitted list means there is no effort selector. JSON null permits every effort.
    efforts = meta.get("supported_efforts", [])
    parameters = set(facts.get("parameters", ()))
    switch = bool(parameters & {"reasoning", "reasoning_effort"})
    if mandatory is True:
        default = True
    on = "omit" if default is True else "unverified"
    if default is False and effort and effort != "none" and switch:
        on = "gateway_enabled" if "reasoning" in parameters else "unverified"
    off = "unsupported" if mandatory is True else "unverified"
    if mandatory is False:
        if switch and (efforts is None or isinstance(efforts, list) and "none" in efforts):
            off = "none"
        elif default is False:
            off = "omit"
        elif default is True and "reasoning" in parameters and "supported_efforts" not in meta:
            off = "gateway_disabled"
    return Modes(default if type(default) is bool else None, effort, on, off, "gateway")


def model_modes(provider, model, facts=None, *, web_search=False):
    if provider == "openrouter":
        return gateway_modes(facts or {})
    if provider == "openai":
        if model.startswith(("gpt-4.1", "gpt-4o", "gpt-4-turbo", "gpt-3.5")):
            return Modes(False, None, "unsupported", "omit")
        if model.startswith(("gpt-6.2-astra", "gpt-6.2-sol", "gpt-6.1-sol", "gpt-6-astra")):
            return Modes(True, None, "omit", "unsupported", "responses")
        if model.startswith(("gpt-6-luna", "gpt-6.1-terra", "gpt-6-sol")):
            return Modes(True, "medium", "omit", "none", "responses")
        if model.startswith(("gpt-5.1", "gpt-5.2", "gpt-5.4")):
            return Modes(False, "none", "unsupported", "none", "responses")
        if re.match(r"^(o[134](?:-|$)|gpt-5(?:$|-(?:mini|nano|pro|20)))", model):
            return Modes(True, None, "omit", "unsupported", "responses")
    if provider == "anthropic":
        if model == "claude-haiku-5-5":
            return Modes(True, "medium", "adaptive", "disabled", "anthropic", CLAUDE_EFFORT)
        if model == "claude-sonnet-5-5":
            # A single Messages turn without tools has no opportunity for inter-tool thinking.
            off = "unsupported" if web_search else "between_tools"
            return Modes(True, "high", "adaptive", off, "anthropic", CLAUDE_EFFORT)
        if model == "claude-opus-5-5":
            return Modes(True, "medium", "adaptive", "unsupported", "anthropic", CLAUDE_EFFORT)
        if model.startswith(("claude-opus-4-7", "claude-opus-4-8", "claude-opus-5",
                             "claude-fable-5", "claude-mythos-", "claude-sonnet-5", "claude-haiku-5")):
            return Modes(True, None, "adaptive", "unsupported", "anthropic")
        if model.startswith(("claude-sonnet-4-6", "claude-opus-4-6")):
            return Modes(False, None, "adaptive", "disabled", "anthropic")
        if model.startswith(("claude-haiku-4-5", "claude-sonnet-4-5", "claude-opus-4-5", "claude-3-7-sonnet")):
            return Modes(False, None, "manual", "disabled", "anthropic")
    if provider == "gemini":
        if model in ("gemini-4-neon", "gemini-4-hydrogen"):
            return Modes(True, "high", "omit", "unsupported", "gemini")
        if model == "gemini-4-argon":
            return Modes(True, "medium", "omit", "unsupported", "gemini")
        if model.startswith("gemini-2.5-flash"):
            lite = model.startswith("gemini-2.5-flash-lite")
            return Modes(not lite, None, "dynamic", "zero", "gemini")
        if model.startswith("gemini-2.5-pro"):
            return Modes(True, None, "omit", "unsupported", "gemini")
        if re.match(r"^gemini-[34](?:[.-]|$)", model):
            effort = "minimal" if model.startswith("gemini-3.5-flash-lite") else None
            return Modes(True, effort, "omit", "unsupported", "gemini")
    if provider == "xai":
        if model.startswith("grok-4.3"):
            return Modes(True, "low", "omit", "none", "xai")
        if model.startswith(("grok-4.5", "grok-4.6", "grok-4.7")):
            return Modes(True, "high", "omit", "unsupported", "xai")
    if provider == "mistral":
        if model.startswith("mistral-large-4"):
            return Modes(True, "high", "omit", "unsupported", "automatic")
        if model == "mistral-medium-3-5":
            return Modes(False, "none", "unsupported", "none", "automatic", MISTRAL_MEDIUM_EFFORT)
        if model.startswith(("mistral-small-2603", "mistral-small-4")):
            return Modes(False, "none", "unsupported", "none", "automatic")
    return Modes()
