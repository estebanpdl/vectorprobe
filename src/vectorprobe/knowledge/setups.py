"""Arrange exact API conditions for display without changing the evidence used by planning."""

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime

from .observations import canonical, setup_condition
from ..configuration.settings import GENERATION_KEYS
from ..execution.rejections import control_names
from ..terminal_display import count, provider_quote


def _text(value):
    return value if isinstance(value, str) else provider_quote(value)


def rejected_setting(record):
    """Use the stored field name and prefer the provider's encoded value over a generation alias."""
    condition = record["condition"]
    name = (record.get("latest") or record).get("control")
    if not name:
        return ""
    values = []
    for path, value in condition.get("reasoning_controls", {}).items():
        if path.startswith("thinkingConfig."):
            path = "generationConfig." + path
        if name in control_names(path):
            values.append(value)
    if len(values) > 1:
        return name
    if values:
        value = values[0]
    elif name in {"web_search", "openrouter:web_search", "google_search", "googleSearch"}:
        value = condition["web_search"]
    elif name == "user_location":
        # The ledger stores geography only. OpenAI also sends a type for the neutral profile.
        fields = condition.get("location_fields") or {}
        provider = record.get("provider")
        if provider == "openai" or (fields and provider in {"anthropic", "openrouter"}):
            value = {"type": "approximate", **fields}
        else:
            value = fields or None
    else:
        generation = condition.get("generation", {})
        key = name.removeprefix("completion_args.").removeprefix("generationConfig.")
        key = {"max_tokens": "max_output_tokens", "maxOutputTokens": "max_output_tokens",
               "topP": "top_p", "reasoning.effort": "reasoning_effort"}.get(key, key)
        value = generation.get(key, condition.get("search_options", {}).get(key))
        if value is None and key == "reasoning_effort":
            value = condition.get("effort")
    return name if value is None else f"{name} = {_text(value)}"


def _controls(group):
    cond = group["condition"]
    effort = cond.get("effort")
    generation = dict(cond.get("generation", {}))
    if generation.get("reasoning_effort") == effort:
        generation.pop("reasoning_effort", None)
    # The ordinary off encodings are part of the arm.
    if cond["reasoning"] == "off":
        if effort == "none":
            effort = None
        if generation.get("thinking_budget") == 0:
            del generation["thinking_budget"]
    return {
        "route": group.get("route"), "preferred": group.get("preferred_route"),
        "effort": effort, "location": cond.get("location", "none"),
        "location fields": cond.get("location_fields", {}), **generation,
        "fallbacks": cond.get("allow_fallbacks", False),
        "zdr": cond.get("zdr", False), "endpoint": group.get("endpoint"),
        "API": group.get("api_version"), "adapter": group.get("adapter"),
    }


def _arm_controls(group):
    """A provider can encode an arm differently depending on whether search is enabled."""
    cond = group["condition"]
    arm = cond["reasoning"], cond["web_search"]
    generation = cond.get("generation", {})
    yield "search", cond["web_search"], cond.get("search_options", {})
    yield "capture", arm, cond.get("capture", {})
    yield "enabled", arm, cond.get("enabled")
    yield "controls", (arm, cond.get("effort"), generation.get("thinking_budget")), cond.get("reasoning_controls", {})
    yield "generation effort", (arm, cond.get("effort")), generation.get("reasoning_effort")
    if cond["reasoning"] == "off":
        yield "sent effort", arm, cond.get("effort")
        yield "budget", arm, generation.get("thinking_budget")


@dataclass
class Setup:
    controls: dict
    cells: dict = field(default_factory=dict)
    label: str = ""
    pool_label: str = ""


def fallback_label(pool):
    return f"fallbacks on ({count(len(pool), 'endpoint')})" if pool else "fallbacks on"


def _route_label(setup, route):
    for group in setup.cells.values():
        if (group.get("latest") or {}).get("outcome") == "accepted":
            if any(p["served_route"] == route for p in group.get("routing", ())):
                return f"served by {route}"
    return f"preferred {route}" if setup.controls["fallbacks"] else f"pinned {route}"


def _labels(setup, base):
    controls = setup.controls
    parts = []
    pool_label = ""
    for key in dict.fromkeys([*controls, *base]):
        value = controls.get(key)
        if key in controls and key in base and canonical(value) == canonical(base[key]):
            continue
        if key == "route":
            if value:
                parts.append(_route_label(setup, value))
        elif key == "preferred":
            if value:
                parts.append(f"preferred {value}")
        elif key == "fallbacks":
            if value:
                latest = max(setup.cells.values(), key=lambda g: datetime.fromisoformat(g["last_seen"])
                             if "last_seen" in g else datetime.min)
                pool_label = fallback_label(latest["condition"].get("allowed_routes"))
            else:
                parts.append("fallbacks off")
        elif key == "zdr":
            parts.append("ZDR on" if value else "ZDR off")
        elif isinstance(value, dict):
            parts.extend(f"{k} {_text(v)}" for k, v in sorted(value.items()))
            if not value:
                parts.append(f"{key} default")
        else:
            parts.append(f"{key} {_text(value) if value is not None else 'default'}")
    return ", ".join(parts), pool_label


def model_setups(groups):
    """Build the four-column rows for one model, keeping every exact arm distinct."""
    if not groups:
        return []
    groups = sorted(groups, key=lambda g: (g["condition"]["reasoning"], g["condition"]["web_search"],
                                           canonical(_controls(g)), canonical(setup_condition(g))))
    frequencies = defaultdict(Counter)
    for group in groups:
        for key, arm, value in _arm_controls(group):
            frequencies[key, arm][canonical(value)] += 1

    typical = {key: values.most_common(1)[0][0] for key, values in frequencies.items()}
    setups = {}
    for group in groups:
        cond = group["condition"]
        controls = _controls(group)
        for key, arm, value in _arm_controls(group):
            if canonical(value) != typical[key, arm]:
                controls[key] = value
        setup = setups.setdefault(canonical(controls), Setup(controls))
        setup.cells[cond["reasoning"], cond["web_search"]] = group

    def rank(row):
        c = row.controls
        return (bool(c["route"]), bool(c["effort"]), c["location"] != "none", len(c), -len(row.cells))

    ordered = sorted(setups.values(), key=rank)
    base = ordered[0].controls
    defaults = base | {"route": None, "preferred": None, "fallbacks": False, "zdr": False,
                       "effort": None, "location": "none"}
    if len({row.controls["preferred"] for row in ordered if row.controls["preferred"]}) == 1:
        defaults["preferred"] = base["preferred"]
    for key in GENERATION_KEYS.intersection(base):
        if any(row.controls.get(key) != base[key] for row in ordered[1:]):
            del defaults[key]
    for row in ordered:
        row.label, row.pool_label = _labels(row, defaults if row is ordered[0] else base)
    return ordered


def reasoning_label(mode):
    return "reasoning " + ("default" if mode == "provider_default" else mode)


def rejection_rows(setups):
    """Collapse search on and off only for the same setup, arm and rejected setting."""
    shown = set()
    for setup in setups:
        pairs = defaultdict(set)
        for (mode, search), group in setup.cells.items():
            record = group.get("latest", group)
            if record and record.get("outcome", "rejected") == "rejected":
                setting = rejected_setting(group)
                pairs[mode, setting].add(search)
        for (mode, setting), searches in pairs.items():
            arm = reasoning_label(mode)
            if len(searches) == 1:
                arm += " + search " + ("on" if True in searches else "off")
            if (arm, setting) not in shown:
                shown.add((arm, setting))
                yield arm, setting
