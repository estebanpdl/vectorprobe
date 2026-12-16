"""Inspect and exchange received evidence without exposing campaign text."""

from pathlib import Path

from . import catalog, ledger
from .evidence import prediction_label, rebuild, token_label
from ..cli_output import json_text, summary
from ..configuration.schema import StudyError
from ..configuration.settings import ENDPOINTS


def configure(commands):
    group = commands.add_parser("knowledge", help="Manage shared evidence from received answers", allow_abbrev=False)
    actions = group.add_subparsers(dest="action", required=True)
    for action in ("show", "export", "import", "forget", "recover-controls"):
        sub = actions.add_parser(action, allow_abbrev=False)
        sub.add_argument("--json", action="store_true", help="Print a JSON report")
        if action == "recover-controls":
            sub.add_argument("campaign", type=Path, metavar="CAMPAIGN",
                             help="Study TOML or direct campaign directory with the saved journal")
        elif action in ("import", "export"):
            sub.add_argument("file", type=Path, metavar="FILE")
        else:
            sub.add_argument("--provider", choices=[*sorted(ENDPOINTS), "surface"])
            sub.add_argument("--model", help="Match an exact model ID or displayed label")
        if action == "forget":
            sub.add_argument("--all", action="store_true", help="Remove all observations, including surface facts")


def _token_summary(tokens):
    def describe(key):
        stats = tokens.get(key)
        if stats:
            return f"{key} {stats['median']:g} median / {stats['p90']} p90"
        return f"{key} unreported"
    return f"{token_label(tokens)}. {describe('output')}, {describe('reasoning')}"


def prediction_rows(data):
    """Group equal sources in the console. Keep every condition in the JSON report."""
    groups = {}
    for item in data.get("predictions", ()):
        source = prediction_label(item)
        model = f"{item['provider']}/{item['model']}"
        if item.get("route"):
            model += f" via {item['route']}"
        groups.setdefault(source, set()).add(model)
    def labels(models):
        return ", ".join(sorted(models)) if len(models) <= 5 else f"{len(models)} model routes"

    rows = [("Basis", f"{labels(models)}   {label}") for label, models in groups.items()]
    if data["command"] == "estimate":
        methods = {}
        for group in data["pricing"]["selected"]["groups"]:
            model = f"{group['provider']}/{group['model']}"
            if group["learned_tokens"]:
                search = "on" if group["web_search"] else "off"
                for tokens in group["learned_tokens"]:
                    method = f"reasoning {group['reasoning']}, search {search}   {_token_summary(tokens)}"
                    methods.setdefault(method, set()).add(model)
            else:
                for method in group["output_assumptions"]:
                    methods.setdefault(method, set()).add(model)
        rows.extend(("Output", f"{labels(models)}   {method}") for method, models in methods.items())
    return rows


def _show(provider, model):
    records, recovered = ledger.read_for_display()
    rows = [r for r in records if ledger.matches(r, provider, model)]
    groups = list(rebuild(rows).values())
    manual = [row for row in rows if row["kind"] == "surface"]
    files = catalog.inventory() if provider in (None, "openrouter") else []
    size = sum(item["bytes"] for item in files)
    details = dict(observations=len(rows), capabilities=groups, surfaces=manual, snapshots=files,
                   snapshot_bytes=size, recovered_incomplete_record=recovered)
    lines = [("Records", len(rows)), ("API groups", len(groups)), ("Surface", len(manual))]
    if recovered:
        lines.append(("Recovery", "Discarded an incomplete final record after an interrupted write."))
    for group in groups:
        label = f"{group['provider']}/{group['model']}"
        if group["route"]:
            label += f" via {group['route']}"
        cond = group["condition"]
        event = group["latest"]
        decision = event["outcome"] if event else "no decisive reply"
        if event:
            decision += f" {event['observed_at'][:10]} ({event['study_id']} / {event['campaign'][:8]})"
        lines.extend([
            ("Model", label),
            ("Controls", f"reasoning {cond['reasoning']}, effort {cond['effort'] or 'default'}, "
                         f"search {'on' if cond['web_search'] else 'off'}, location {cond['location']}"),
            ("Latest", decision),
            ("Observed", f"{group['accepted']} accepted, {group['rejected']} rejected, {group['imported']} imported "
                         f"({group['first_seen'][:10]} to {group['last_seen'][:10]})"),
        ])
        if group["tokens"]:
            lines.append(("Output", _token_summary(group["tokens"])))
    for row in manual:
        controls = row["condition"]
        lines.append(("Surface", f"{row['surface']} ({row['model'] or 'unlabelled'})   {row['outcome']} "
                      f"{row['observed_at'][:10]}, search {controls['ui_search_shown']}, "
                      f"reasoning {controls['ui_reasoning_shown']}"))
    if files:
        lines.append(("Catalog", f"{len(files)} snapshots, {size:,} bytes"))
        lines.extend(("Snapshot", f"{item['file']}   {item['bytes']:,} bytes") for item in files)
    return details, lines


def run(args):
    action = args.action
    report = dict(version=1, command="knowledge", action=action)
    if action == "show":
        details, lines = _show(args.provider, args.model)
        report.update(details)
    elif action == "recover-controls":
        from .recovery import recover_controls

        report.update(recover_controls(args.campaign))
        lines = [("Verified", report["verified"]), ("Recovered", report["recovered"])]
    elif action == "forget":
        filtered = args.provider is not None or args.model is not None
        if filtered == args.all or args.model == "":
            raise StudyError("Select --provider and/or --model, or use --all alone to forget every observation")
        count = ledger.forget(args.provider, args.model)
        report.update(removed=count)
        lines = [("Removed", count)]
    else:
        count = ledger.import_file(args.file) if action == "import" else ledger.export_file(args.file)
        report.update(observations=count, file=str(args.file))
        lines = [("Imported" if action == "import" else "Exported", count), ("File", args.file)]
    if args.json:
        print(json_text(report))
    else:
        summary(f"Knowledge {action}", lines)
    return 0
