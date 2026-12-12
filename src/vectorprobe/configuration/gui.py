"""Resolve the study's optional manual observation plan in collection order."""

from dataclasses import dataclass
from itertools import product
import logging

from .schema import StudyError, integer, strings, table


@dataclass(frozen=True)
class GuiConditions:
    # None leaves a control unspecified. An empty tuple declares that it is absent.
    web_search: tuple[str, ...] | None
    reasoning: tuple[str, ...] | None

    def combinations(self):
        return product(self.web_search or ("",), self.reasoning or ("",))


@dataclass(frozen=True)
class GuiPlan:
    surfaces: dict[str, GuiConditions]
    repetitions: int

    def row_count(self, query_count: int) -> int:
        arms = sum(1 for settings in self.surfaces.values() for _ in settings.combinations())
        return query_count * self.repetitions * arms


def _controls(fields, context):
    parsed = {}
    for key in ("web_search", "reasoning"):
        if key not in fields:
            continue
        values = fields[key]
        if (not isinstance(values, list) or any(type(v) is not bool for v in values)
                or len(values) != len(set(values))):
            raise StudyError(f"{context}.{key}: expected an array of distinct booleans")
        parsed[key] = tuple("on" if v else "off" for v in values)
    return parsed


def gui_plan(value, run_repetitions: int) -> GuiPlan:
    cfg = table(value, "gui", {"surfaces", "models", "repetitions", "web_search", "reasoning", "surface_settings"})
    names = "surfaces"
    if "models" in cfg:
        if "surfaces" in cfg:
            raise StudyError("gui: use only one of surfaces and its alias models")
        names = "models"
        logging.getLogger(__name__).warning(
            "gui.models names browser surfaces. Use gui.surfaces and record the displayed model in model_label."
        )
    surfaces = strings(cfg.get(names), f"gui.{names}", distinct=True)
    if any(name != name.strip() for name in surfaces):
        raise StudyError(f"gui.{names}: surface identifiers cannot have leading or trailing whitespace")
    repetitions = integer(cfg.get("repetitions", run_repetitions), "gui.repetitions")
    defaults = _controls(cfg, "gui")
    overrides = table(cfg.get("surface_settings", {}), "gui.surface_settings", set(surfaces))
    settings = {}
    for surface in surfaces:
        context = f"gui.surface_settings.{surface}"
        override = table(overrides.get(surface, {}), context, {"web_search", "reasoning"})
        arms = defaults | _controls(override, context)
        settings[surface] = GuiConditions(arms.get("web_search"), arms.get("reasoning"))
    return GuiPlan(settings, repetitions)
