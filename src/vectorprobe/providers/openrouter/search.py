"""OpenRouter server-tool settings, endpoint capabilities and saved request evidence."""

from ...configuration.schema import StudyError, integer, text


TOOL = "openrouter:web_search"
FIELDS = ("engine", "mode", "max_results", "max_uses", "max_tool_calls")
EXA_MODES = {"instant", "fast", "auto", "deep-lite", "deep", "deep-reasoning"}
NATIVE_MODEL_FAMILIES = {"openai", "anthropic", "google", "x-ai", "perplexity"}


def validate_options(options, where):
    for key, value in options.items():
        field = f"{where}.{key}"
        if key in ("max_results", "max_uses", "max_tool_calls"):
            integer(value, field, maximum={"max_results": 25, "max_tool_calls": 30}.get(key))
        elif key == "engine" and text(value, field) not in {"native", "exa"}:
            raise StudyError(f"{field}: expected native or exa, or omit for the gateway default")
        elif key == "mode" and text(value, field) not in EXA_MODES:
            raise StudyError(f"{field}: expected an Exa search mode")
    if options.get("engine") == "native" and "mode" in options:
        raise StudyError(f"{where}.mode: native search does not accept an Exa mode")


def wire_fields(options, location=None):
    parameters = {k: v for k, v in options.items() if k != "max_tool_calls"}
    if location:
        parameters["user_location"] = {"type": "approximate", **location}
    tool = {"type": TOOL}
    if parameters:
        tool["parameters"] = parameters
    wire = {"tools": [tool], "tool_choice": "auto"}
    if "max_tool_calls" in options:
        wire["max_tool_calls"] = options["max_tool_calls"]
    return wire


def saved_options(wire):
    """An empty dict means the tool used gateway defaults. None means no tool."""
    for tool in (wire or {}).get("tools", []):
        if tool.get("type") == TOOL:
            options = dict(tool.get("parameters") or {})
            if "max_tool_calls" in wire:
                options["max_tool_calls"] = wire["max_tool_calls"]
            return options
    return None


def recorded_settings(wire):
    options = saved_options(wire)
    if options is None:
        return None
    return {key: options.get(key, "provider default") for key in FIELDS}


def native_support(facts, model):
    advertised = facts.get("native_web_search")
    if type(advertised) is bool:
        return advertised
    # Earlier snapshots did not preserve native_tools. The documented family
    # list rules out other models but cannot prove eligibility for a specific pin.
    if model.partition("/")[0] not in NATIVE_MODEL_FAMILIES or model.startswith("openai/gpt-4o"):
        return False
    return None


def check_native(facts, model, options):
    if options.get("engine") != "native":
        return
    support = native_support(facts, model)
    if support is False:
        raise StudyError("The selected endpoint does not support native web search")
    if support is None:
        raise StudyError("Native web search is unverified for this endpoint. Refresh the model snapshot")
