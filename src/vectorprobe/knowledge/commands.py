"""Inspect and exchange received evidence without exposing campaign text."""

from pathlib import Path

from . import catalog, ledger
from .evidence import rebuild
from ..cli_output import json_text, summary
from ..configuration.schema import StudyError
from ..configuration.settings import ENDPOINTS


def configure(commands):
    group = commands.add_parser("knowledge", help="Manage saved evidence from direct campaigns", allow_abbrev=False)
    actions = group.add_subparsers(dest="action", required=True)
    for action in ("show", "export", "import", "forget", "recover-controls", "backfill"):
        sub = actions.add_parser(action, allow_abbrev=False)
        sub.add_argument("--json", action="store_true", help="Print a JSON report")
        if action == "backfill":
            sub.add_argument("campaigns", type=Path, metavar="CAMPAIGN", nargs="+",
                             help="Study TOML or campaign directory with the saved journal")
            sub.add_argument("--dry-run", action="store_true", help="Preview changes without writing knowledge")
            sub.add_argument("--exclude-attempt", metavar="ID", action="append", default=[],
                             help="Keep a previously deleted attempt out of this and future backfills. Repeat as needed.")
        elif action == "recover-controls":
            sub.add_argument("campaign", type=Path, metavar="CAMPAIGN",
                             help="Study TOML or direct campaign directory with the saved journal")
        elif action in ("import", "export"):
            sub.add_argument("file", type=Path, metavar="FILE")
        else:
            sub.add_argument("--provider", choices=sorted(ENDPOINTS))
            sub.add_argument("--model", help="Match an exact model ID")
        if action == "forget":
            sub.add_argument("--all", action="store_true", help="Remove all observations")


def _show(provider, model, *, include_reliability):
    records, recovered, attempts = ledger.read_for_display(include_attempts=True)
    rows = [r for r in records if ledger.matches(r, provider, model)]
    files = catalog.inventory() if provider in (None, "openrouter") else []
    groups = rebuild(rows, for_display=True)
    details = dict(observations=len(rows), capabilities=list(groups.values()), snapshots=files,
                   snapshot_bytes=sum(item["bytes"] for item in files), recovered_incomplete_record=recovered)
    if include_reliability:
        from .reliability import report

        measured = report(r for r in attempts if ledger.matches(r, provider, model))
        if measured["attempts"]:
            details["reliability"] = measured
    return details, rows


def run(args):
    action = args.action
    report = dict(version=1, command="knowledge", action=action)
    if action == "show":
        details, rows = _show(args.provider, args.model, include_reliability=args.json or args.model is not None)
        report.update(details)
        if not args.json:
            from .display import show

            show(report, rows, detailed=args.model is not None or args.provider is not None,
                 include_routing=args.model is not None)
            return 0
    elif action == "backfill":
        from .backfill import backfill, lines as backfill_lines

        report.update(backfill(args.campaigns, dry_run=args.dry_run, excluded=args.exclude_attempt))
        lines = backfill_lines(report)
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
    return 2 if report.get("conflicts") else 0
