"""Human-readable views of the API evidence report."""

from collections import Counter, defaultdict
from datetime import datetime, timezone

from rich.table import Table
from rich.text import Text

from .setups import model_setups, reasoning_label, rejected_setting, rejection_rows
from ..cli_output import one_line
from ..terminal_display import console, count, line, print_rejections, provider_quote


def _date(stamp):
    return datetime.fromisoformat(stamp).astimezone(timezone.utc).strftime("%d %b").lstrip("0")


def _result(group, *, detail=False):
    if group is None:
        return Text("·", style="dim")
    event = group["latest"]
    if not event:
        symbol, style, n, label = "?", "yellow", group["count"], "errors only"
    elif event["outcome"] == "accepted":
        n = group["accepted"]
        symbol, style, label = "✓", "green", "answer" if n == 1 else "answers"
    else:
        symbol, style, n, label = "✗", "red", group["rejected"], "rejected"
    return Text(f"{symbol} {n:,}" + (f" {label}" if detail else ""), style=style)


def _grid(out, models, modes):
    narrow = out.width < 70
    compact = out.width < 92
    headings = ("off", "on") if compact else ("search off", "search on")
    width = 6 if narrow else 7 if compact else 10
    largest = max(g["count"] for setups in models.values() for row in setups for g in row.cells.values())
    width = max(width, len(f"✓ {largest:,}"))
    table = Table.grid(padding=(0, 1 if compact else 2))
    if not narrow:
        table.add_column(style="dim", overflow="fold")
    table.add_column(overflow="fold")
    for _ in modes:
        table.add_column(width=2 * width + 2, justify="center", overflow="fold")
    table.add_row(*([""] if narrow else ["", ""]), *(Text(reasoning_label(m), style="bold") for m in modes))
    header = "  ".join(label.center(width) for label in headings)
    left = [] if narrow else ["  provider"]
    table.add_row(*left, "model / search" if compact else "model", *[header] * len(modes))
    previous = None
    for (provider, model), setups in models.items():
        first = True
        for setup in setups:
            if not any(mode in modes for mode, _ in setup.cells):
                continue
            pairs = []
            for mode in modes:
                pair = Text()
                for search in (False, True):
                    result = _result(setup.cells.get((mode, search)))
                    result.align("center", width)
                    if search:
                        pair.append("  ")
                    pair.append(result)
                pairs.append(pair)
            name = one_line(provider) if previous != provider else ""
            if narrow and name:
                table.add_row(name, style="bold dim")
            label = (model + " " + setup.label).rstrip() if first else "  " + setup.label
            left = [] if narrow else ["  " + name]
            table.add_row(*left, one_line(label), *pairs)
            previous = provider
            first = False
    out.print(table)


def _catalog(out, report):
    files = report["snapshots"]
    text = count(len(files), "snapshot")
    if files:
        name = files[-1]["file"]
        text += f", {report['snapshot_bytes'] / 1_000_000:.1f} MB"
        try:
            stamp = datetime.strptime(name, "openrouter-%Y%m%dT%H%M%S.%fZ.json")
        except ValueError:
            text += ", latest date unavailable"
        else:
            text += ", latest " + stamp.strftime("%d %b %H:%M UTC").lstrip("0")
    line(out, " OpenRouter catalogue   " + text)


def _overview(out, report, records, groups):
    models = {key: model_setups(items) for key, items in groups.items()}
    n = sum(len(rows) for rows in models.values())
    header = f" Knowledge · {count(len(records), 'observation')} · {count(n, 'model setup')}"
    if records:
        latest = max(records, key=lambda r: datetime.fromisoformat(r["observed_at"]))
        header += f" · last run {_date(latest['observed_at'])} ({latest['study_id']})"
    line(out, header, style="bold")
    line(out)
    modes = {g["condition"]["reasoning"] for g in report["capabilities"]}
    if modes & {"off", "on"}:
        _grid(out, models, ("off", "on"))
    if "provider_default" in modes:
        _grid(out, models, ("provider_default",))
    if models:
        line(out)
        line(out, "  ✓ answered   ✗ rejected (tried again each run)   ? errors only, no decision   · not seen")
        line(out, "  Counts show recorded answers, rejections or errors.", style="dim")
    narrow = out.width < 74
    rejected = Table.grid(padding=(0, 2))
    for _ in range(1 if narrow else 3):
        rejected.add_column(overflow="fold")
    names = Counter(model for _, model in models)
    for (provider, model), setups in models.items():
        name = model if names[model] == 1 else f"{provider}/{model}"
        for arm, setting in rejection_rows(setups):
            if narrow:
                rejected.add_row(one_line(f"  {name}   {arm}") + "\n    " + one_line(setting))
            else:
                rejected.add_row("  " + one_line(name), one_line(arm), one_line(setting))
    if rejected.row_count:
        line(out)
        line(out, " Rejected settings", style="bold red")
        print_rejections(out, rejected)
    line(out)
    _catalog(out, report)
    line(out, " Details: vectorprobe knowledge show --model <name>   ·   all fields: --json", style="dim")


def _tokens(stats):
    return f"{stats['median']:.0f} / {stats['p90']}" if stats else "unreported"


def _details(out, provider, model, groups):
    latest = max((g["last_seen"] for g in groups), key=datetime.fromisoformat)
    total = sum(g["count"] for g in groups)
    line(out, f" {provider} / {model} · {count(len(groups), 'setup')} · "
         f"{count(total, 'observation')} · {_date(latest)}", style="bold")
    line(out)
    narrow = out.width < 78
    table = Table.grid(padding=(0, 1 if out.width < 88 else 2))
    for _ in range(5):
        table.add_column(overflow="fold")
    suffix = "" if narrow else " tokens"
    metric = "median/p90" if narrow else "median / p90"
    table.add_row("  setup", "result", "latest", "output" + suffix, "reasoning" + suffix, style="bold")
    table.add_row("", "", "", metric, metric, style="dim")
    quotes = defaultdict(list)
    for setup in model_setups(groups):
        for (mode, search), group in setup.cells.items():
            arm = f"{reasoning_label(mode)} · search {'on' if search else 'off'}"
            label = "  " + (arm.replace(" · ", "\n  ") if narrow else arm)
            if setup.label:
                label += "\n    " + one_line(setup.label)
            tokens = group["tokens"]
            table.add_row(label, _result(group, detail=not narrow), _date(group["last_seen"]),
                          _tokens(tokens["output"]) if tokens else "—",
                          _tokens(tokens["reasoning"]) if tokens else "—")
            event = group["latest"]
            if event and event["outcome"] == "rejected":
                setting = rejected_setting(group)
                quotes[setting, event["error"]["message"]].append((arm, event))
    out.print(table)
    for (setting, message), sources in quotes.items():
        line(out)
        line(out, f" Rejected: {setting}" if setting else " Rejected", style="bold red")
        line(out, "   " + (provider_quote(message) if message else "No provider message recorded"))
        for arm, event in sources:
            line(out, f"   {arm} · {event['study_id']} · campaign {event['campaign'][:8]} · "
                 f"receipt {event['receipt']}", style="dim")


def _percent(rate):
    if not rate["evidence_n"]:
        return "—"
    value = rate["dispatch_pct"]
    return "<1%" if 0 < value < 1 else f"{value:.0f}%"


def _reliability(out, groups):
    line(out, " Dispatch reliability · rates per marked attempt", style="bold")
    narrow = out.width < 80
    table = Table.grid(padding=(0, 1))
    table.add_column(overflow="fold")
    if narrow:
        table.add_column(overflow="fold")
    else:
        for _ in range(7):
            table.add_column(justify="right", no_wrap=True)
        table.add_row("  reason/search", "n", "reject", "transient", "refuse", "unknown", "unsent", "p50/p90 s",
                      style="bold")
    for setup in model_setups(groups):
        for (mode, search), group in setup.cells.items():
            label = "  " + ("default" if mode == "provider_default" else mode) + ("/on" if search else "/off")
            if setup.label:
                label += "\n    " + one_line(setup.label)
            rates, outcomes, times = group["rates"], group["outcomes"], group["latency_seconds"]
            elapsed = f"{times['p50']:.2f}/{times['p90']:.2f}" if times["count"] else "—"
            reject, transient, refuse = (_percent(rates[key]) for key in ("rejected", "transient", "refused"))
            n, unknown, unsent = str(group["attempts"]), str(outcomes["missing"]), str(outcomes["unsent"])
            if narrow:
                table.add_row(label, f"n {n} · unknown {unknown} · unsent {unsent}\n"
                              f"reject {reject} · transient {transient}\nrefuse {refuse} · p50/p90 s {elapsed}")
            else:
                table.add_row(label, n, reject, transient, refuse, unknown, unsent, elapsed)
    out.print(table)
    line(out, "  — unavailable · retry chains and evidence counts in --json", style="dim")


def show(report, records, *, detailed):
    out = console()
    if report["recovered_incomplete_record"]:
        line(out, " Recovery   Discarded an incomplete final record after an interrupted write.", style="yellow")
    models = defaultdict(list)
    for group in report["capabilities"]:
        models[group["provider"], group["model"]].append(group)
    ordered = dict(sorted(models.items()))
    if detailed:
        measured = {(provider, name): model["setups"]
                    for provider, data in report.get("reliability", {}).get("providers", {}).items()
                    for name, model in data["models"].items()}
        if not ordered and not measured:
            line(out, " No matching API observations.")
        for key in sorted(ordered.keys() | measured.keys()):
            if key in ordered:
                _details(out, *key, ordered[key])
            else:
                line(out, f" {key[0]} / {key[1]} · no received API observations", style="bold")
            if key in measured:
                line(out)
                _reliability(out, measured[key])
            line(out)
    else:
        _overview(out, report, records, ordered)
