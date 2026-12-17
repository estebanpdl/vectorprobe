"""Study dimensions, prior evidence, explicit skips and spend preflight."""

from collections import defaultdict

from rich.table import Table

from .cli_output import display_path, one_line
from .execution.journal import encode
from .knowledge.setups import model_setups, rejection_rows
from .planning.conditions import UNAVAILABLE
from .preflight import groups_by_cause
from .terminal_display import amount, console, count, duration_label, line, print_rejections, rows
from .terminal_costs import cap_label, cost_notes, show_costs, show_history_preview


GROUP_LIMIT = 5


def _skip_sentence(group):
    names = {"search": "web search", "location": "search location", "engine": "search engine",
             "api_version": "API version", "zdr": "ZDR"}
    settings = [f"{names.get(axis, axis.replace('_', ' '))} {value}" for axis, value in group["cause"].items()]
    if group["status"] == "skipped":
        return (" and ".join(settings) + "   " if settings else "") + "skipped by study TOML"
    if any("unsupported in campaign attempt " in reason for reason in group["reasons"] if reason):
        return (" and ".join(settings) + "   " if settings else "") + "rejected earlier in this campaign"
    outcome = "not yet verified" if group["status"] == "unverified" else "not supported"
    if not settings:
        # Groups without a setting share a single offline diagnostic.
        for reason in group["reasons"]:
            if reason and reason.strip():
                return f"{outcome}: {reason}"
        return f"{outcome} (condition not identified)"
    if len(settings) == 1:
        return f"{settings[0]} is {outcome}"
    return f"{', '.join(settings[:-1])} and {settings[-1]} are {outcome}"


def _condition_row(item):
    model = f"{item['provider']}/{item['model']}"
    return "Skipped", f"{count(item['count'], 'cell')}   {model}   {_skip_sentence(item)}"


def _group_total(status, groups, *, more=False):
    cells = sum(group["count"] for group in groups)
    unit = "group" if len(groups) == 1 else "groups"
    return (f"{cells} {status} {'cell' if cells == 1 else 'cells'} in "
            f"{len(groups)} {'more ' if more else ''}{unit}")


def _condition_rows(groups, *, label="Skipped", truncate=True):
    rows = []
    for status in ("unsupported", "unverified", "skipped"):
        matching = [g for g in groups if g["status"] == status]
        if not matching:
            continue
        visible = matching[:GROUP_LIMIT] if truncate else matching
        more = matching[len(visible):]
        scope = f"largest {GROUP_LIMIT} shown" if more else "all shown"
        rows.append((label, f"{_group_total(status, matching)} ({scope})"))
        rows.extend(_condition_row(g) for g in visible)
        if more:
            rows.append(("More", _group_total(status, more, more=True)))
    return rows


def _retained_skips(proposed, issues):
    """A campaign group can include both proposed and previously admitted cells."""
    def key(item):
        return encode({k: v for k, v in item.items() if k != "count"})

    shown = {key(item): item["count"] for item in proposed}
    retained = []
    for item in issues:
        if item["status"] in UNAVAILABLE:
            count = item["count"] - shown.get(key(item), 0)
            if count > 0:
                retained.append(dict(item, count=count))
    return groups_by_cause(retained)


def settings(rejections, *, show_search_off=True):
    """Collapse only matching search arms. Keep different settings on the same model distinct."""
    modes = defaultdict(set)
    for rejection in rejections:
        cond = rejection["condition"]
        field = rejection["control"]
        mode = cond["reasoning"]
        if any(part in field for part in ("reasoning", "thinking", "effort")) and mode in ("on", "off"):
            label = f"reasoning {mode}"
        elif field in ("search", "web_search"):
            label = ""
        else:
            label = field
        location = cond.get("location")
        if location and location != "none":
            label += f" + location {location}"
        modes[label].add(cond["web_search"])
    labels = []
    for label, search in modes.items():
        if len(search) == 1 and (True in search or not label or show_search_off):
            label = (label + " + " if label else "") + ("search on" if True in search else "search off")
        labels.append(label or "search on and off")
    return ", ".join(labels)


def _names(models):
    labels = [m["model"] for m in models[:3]]
    if len(models) > 3:
        labels.append(f"{len(models) - 3:,} more")
    return ", ".join(labels)


def _capabilities(out, groups):
    if groups is None:
        line(out, " Capabilities   Past runs unavailable", style="yellow")
        return
    if not any(g["model_count"] for g in groups.values()):
        return
    line(out)
    line(out, " Capabilities, from past runs", style="bold")
    labels = (
        ("answered", "✓ Answered", "green"),
        ("unsupported", "✗ Unsupported", "red"),
        ("partly_tested", "◐ Partly tested", "yellow"),
        ("not_tested", "· Not tested", "yellow"),
    )
    for key, name, color in labels:
        group = groups[key]
        n = group["model_count"]
        if not n:
            continue
        if key == "unsupported":
            detail = count(group["rejected_cells"], "cell") + " rejected before"
        elif key == "answered":
            detail = "every condition answered before"
        else:
            detail = _names(group["models"])
        if out.width < 64:
            line(out, f"  {name}   {count(n, 'model')}", style=color)
            line(out, f"      {detail}")
        else:
            _capability_row(out, name, color, n, detail)
        if key == "unsupported":
            _rejected_models(out, group["models"])


def _capability_row(out, name, color, n, detail):
    table = Table.grid(padding=(0, 2))
    table.add_column(style=color, width=18)
    table.add_column(justify="right", min_width=9)
    table.add_column(overflow="fold")
    table.add_row("  " + name, count(n, "model"), one_line(detail))
    out.print(table)


def _rejected_models(out, models):
    narrow = out.width < 78
    rejected = Table.grid(padding=(0, 1 if out.width < 90 else 3))
    if not narrow:
        rejected.add_column(style="dim", overflow="fold")
        for _ in range(3):
            rejected.add_column(overflow="fold")
    for model in sorted(models, key=lambda m: (m["provider"], m["model"])):
        groups = [row | {"provider": model["provider"]} for row in model["rejections"]]
        for arm, setting in rejection_rows(model_setups(groups)):
            if narrow:
                line(out, f"   {model['provider']}/{model['model']}   {arm}")
                if setting:
                    line(out, "      " + setting)
            else:
                rejected.add_row("      " + one_line(model["provider"]), one_line(model["model"]),
                                 one_line(arm), one_line(setting))
    if not narrow:
        print_rejections(out, rejected)
    line(out, "      Tried again in each run; an answer marks it supported.", style="dim")


def _headline(out, data):
    command = data["command"]
    title = {"validate": "Validate", "estimate": "Estimate", "run": "Run preflight", "resume": "Resume preflight"}
    line(out, f" {title[command]} · {data['study_id']}", style="bold")
    transport = "offline fixture" if data["transport"] == "fake" else "direct"
    calls = count(data["eligible_calls"], "call")
    if command == "validate":
        matrix = data["matrix"]
        repetitions = matrix["repetitions"]
        size = matrix["queries"] * matrix["models"] * repetitions
        dimensions = (count(matrix["queries"], "query"), count(matrix["models"], "model"),
                      count(matrix["cells"] // size, "condition"), count(repetitions, "repetition"))
        line(out, f" {count(matrix['cells'], 'cell')} = " + " × ".join(dimensions))
        change = data["comparison"]
        scope = "All new" if change["new"] == matrix["cells"] == data["eligible_calls"] else f"New work  {calls}"
        line(out, f" {scope} · {transport}")
    else:
        pricing = data["pricing"]
        text = f" {calls} · {transport}"
        if data["transport"] == "direct":
            text += f" · spend cap {cap_label(pricing['cap_usd'])} · spent so far USD {amount(pricing['balance']['settled_usd'])}"
        line(out, text)


def _plan_summary(data, path=None, *, by_model=False):
    out = console()
    _headline(out, data)
    notes = []
    if change := data.get("comparison"):
        if change["matched"] or change["kept"] or change["upgrades"]:
            notes.append(("Cells", f"{change['matched']} matched, {change['kept']} kept, {change['new']} new, "
                          f"{change['upgrades']} upgrades"))
        if change["upgrades"]:
            notes.append(("Upgrades", "Newly qualified cells are eligible on resume."))
        elif not change["new"]:
            notes.append(("Existing", "All proposed cells are already present."))
    if replacements := data.get("replacements"):
        notes.append(("Replacements", f"{replacements['selected']} selected, "
                      f"{replacements['outcome_unknown']} unknown, {replacements['transient_received_error']} transient"))
    if data.get("retry_unsupported"):
        notes.append(("Retry", f"{count(data['retry_unsupported'], 'call')} after earlier capability rejections"))
    if "pricing" in data and data["command"] != "validate":
        show_costs(out, data, by_model)
        notes.extend(cost_notes(data))
    show_history_preview(out, data)
    duration = data.get("duration_estimate")
    if duration and duration["calls"]:
        if duration["seconds"] is not None:
            line(out, f" Expected duration  {duration_label(duration['seconds'])}")
        elif duration["scheduled_seconds"] is not None:
            known = duration_label(duration["scheduled_seconds"])
            attempts = duration["scheduled_attempts"]
            unit = "attempt" if attempts == 1 else "attempts"
            line(out, f" Partial duration  {known} for {attempts:g} timed {unit} · ETA unavailable")
        elif duration["deferred"]:
            line(out, " Expected duration  —  work deferred")
        else:
            line(out, " Expected duration  —  insufficient timing history", style="dim")
    if recent := data.get("last_runs"):
        line(out, f" Last runs  within ±{recent['within_pct']}% ({recent['runs']} runs)")
    if "capability_groups" in data:
        _capabilities(out, data["capability_groups"])
    notes.extend(_condition_rows(data.get("groups_by_cause", [])))
    for warning in data["warnings"]:
        if warning.startswith("OpenRouter estimates use preferred endpoints."):
            warning = "OpenRouter costs assume each model's preferred endpoint. A fallback can cost more."
        notes.append(("Note", warning))
    rows(out, notes)
    if path:
        hint = "   (per model: --by-model)" if data["command"] == "estimate" and not by_model else ""
        line(out)
        line(out, f" Details  {display_path(path)}{hint}", style="dim")
