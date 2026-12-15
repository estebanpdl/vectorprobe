"""Dated model and route mappings for a default-effort reasoning comparison."""

from dataclasses import dataclass
from .rules import resolve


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
        # The adapter checks the encoding and reports any listing warnings.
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


def model_modes(provider, model, facts=None, *, web_search=False, override=None):
    rules = resolve(provider, model, override)
    base = gateway_modes(facts or {}) if provider == "openrouter" else Modes()
    off = rules.get("off", base.off)
    if web_search:
        off = rules.get("off_search", off)
    return Modes(rules.get("default_enabled", base.default_enabled),
                 rules.get("default_effort", base.default_effort),
                 rules.get("on", base.on), off, rules.get("visibility", base.visibility),
                 rules["source"])
