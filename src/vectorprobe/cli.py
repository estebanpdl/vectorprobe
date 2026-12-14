"""Plan model studies, estimate costs and run durable campaigns."""

import argparse
import sqlite3
import sys
import warnings
from pathlib import Path

from .execution.adapter import Transport, fake_transport
from .auth.commands import manage
from .auth.schema import AuthError
from .reporting.exports import export_campaign, reproject_campaign, sources_path
from .preflight import format_balance
from .accounting.reconcile import reconcile
from .configuration.schema import StudyError
from .configuration.settings import ENDPOINTS
from .configuration.study import load_study
from .providers.openrouter.catalog import refresh


class _AuthParser(argparse.ArgumentParser):
    def error(self, message):
        # argparse ordinarily echoes invalid positional values.
        super().error("expected auth {set,status,remove} PROVIDER")


def _parser(auth=False) -> argparse.ArgumentParser:
    parser_class = _AuthParser if auth else argparse.ArgumentParser
    parser = parser_class(prog="vectorprobe", description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    blueprint = commands.add_parser("blueprint", help="Preview, capture or verify named public sources",
                                    allow_abbrev=False)
    blueprint.add_argument("input", type=Path, metavar="INPUT")
    blueprint.add_argument("--json", action="store_true", help="Print the complete JSON result without progress")
    blueprint.add_argument("--template", type=Path, metavar="PATH",
                           help="Preview an edited study-prompt template, optionally with saved sources")
    approval = blueprint.add_mutually_exclusive_group()
    approval.add_argument("--approval", type=Path, metavar="FILE",
                          help="Run or recover the exact drafting job authorized by this approval")
    approval.add_argument("--approve", action="store_true",
                          help="Review the drafting job in a terminal, confirm, save approval.toml and run")
    blueprint.add_argument("--approved-by", metavar="NAME", help="Name for --approve (defaults to the OS user)")
    modes = blueprint.add_mutually_exclusive_group()
    modes.add_argument("--capture-only", action="store_true", help="Fetch the recipe's named pages in a fresh job")
    modes.add_argument("--saved-snapshots", action="store_true", help="Verify the existing job offline")
    modes.add_argument("--draft", type=Path, metavar="SETTINGS",
                       help="Preview drafting costs and messages for a saved capture")
    for name, desc in (("validate", "Check study inputs and compare campaign cells"),
                       ("estimate", "Estimate newly eligible work locally"),
                       ("run", "Admit new work and run the study's configured transport")):
        cmd = commands.add_parser(name, help=desc, description=desc, allow_abbrev=False)
        cmd.add_argument("study", type=Path, metavar="STUDY.toml")
        cmd.add_argument("--json", action="store_true", help="Print the complete JSON report without progress")
        cmd.add_argument("--runs", type=int, metavar="N", help="Override the repetition count")
        cmd.add_argument("--query", metavar="TEXT", help="Replace query inputs with one exact prompt")
        cmd.add_argument("--language", metavar="TAG", help="Select a language for a multilingual ad-hoc query")
    manual = commands.add_parser("manual", help="Record observations collected in a browser", allow_abbrev=False)
    actions = manual.add_subparsers(dest="action", required=True)
    for name, description in (("template", "Write starter rows for the study queries"),
                              ("import", "Validate and journal manual observations and their declared evidence")):
        command = actions.add_parser(name, help=description, allow_abbrev=False)
        command.add_argument("study", type=Path, metavar="STUDY")
        command.add_argument("file", type=Path, metavar="FILE")
    app = commands.add_parser("app", help="Open the local reader for a study's Parquet exports", allow_abbrev=False)
    app.add_argument("study", type=Path, metavar="STUDY_FOLDER")
    export = commands.add_parser("export", help="Write cell and source tables as CSV, XLSX or Parquet", allow_abbrev=False)
    export.add_argument("campaign", type=Path, metavar="CAMPAIGN_OR_STUDY_DIRECTORY",
                        help="Campaign directory, dispatch study TOML, or study directory for a combined export")
    export.add_argument("output", type=Path, metavar="OUTPUT")
    export.add_argument("--latest-schema", action="store_true", help="Use the current schema for a saved campaign")
    project = commands.add_parser("reproject", help="Refresh JSONL from a read-only journal using the current schema",
                                  allow_abbrev=False)
    project.add_argument("campaign", type=Path, metavar="CAMPAIGN")
    recovery = commands.add_parser("resume", help="Recover a campaign using its saved policy", allow_abbrev=False)
    recovery.add_argument("campaign", type=Path, metavar="CAMPAIGN")
    recovery.add_argument("--json", action="store_true", help="Print the complete JSON report without progress")
    recovery.add_argument("--resend-unknown", action="store_true",
                          help="Allow one linked replacement for each eligible uncertain attempt")
    receipts = commands.add_parser("reconcile", help="Recalculate search evidence and price saved receipts offline", allow_abbrev=False)
    receipts.add_argument("campaign", type=Path, metavar="CAMPAIGN")
    receipts.add_argument("--billing-evidence", type=Path, metavar="FILE.toml",
                          help="Apply dated Mistral billing evidence to the named attempts")
    refresh_cmd = commands.add_parser("refresh-models", help="Save public OpenRouter endpoint facts beside the study")
    refresh_cmd.add_argument("study", type=Path, metavar="STUDY.toml")
    keys = commands.add_parser("auth", help="Manage local provider keys", allow_abbrev=False)
    keys.add_argument("action", choices=("set", "status", "remove"))
    keys.add_argument("provider", choices=sorted(ENDPOINTS))
    return parser


def main(argv: list[str] | None = None, *, transport: Transport = fake_transport, dispatch=None) -> int:
    # The page extractor imports urllib3's optional SOCKS adapter even for direct requests.
    from urllib3.exceptions import DependencyWarning
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", category=DependencyWarning, module=r"^urllib3\.contrib\.socks$",
                                message=r"^SOCKS support in urllib3 requires .*?\bPySocks\b")
        return _dispatch(argv, transport, dispatch)


def _dispatch(argv, transport, dispatch):
    argv = sys.argv[1:] if argv is None else argv
    args = _parser(auth=argv[:1] == ["auth"]).parse_args(argv)
    try:
        if args.command == "blueprint":
            from .blueprint.commands import run
            return run(args, dispatch=dispatch)
        if args.command == "manual":
            from .manual.publication import import_observations
            from .manual.tabular import write_template

            if args.action == "template":
                study = load_study(args.study)
                count = write_template(study, args.file)
                print(f"Wrote {count} starter row(s) to {args.file} | Evidence folder {study.source_path.parent / 'ev'}")
            else:
                result = import_observations(args.study, args.file)
                for message in result.plan_warnings:
                    print(f"Warning: {message}", file=sys.stderr)
                if result.directory is None:
                    print("0 observation(s) to import.")
                    return 0
                action = "Already imported" if result.replay else "Published"
                attachments = sum(len(r.record["evidence_files"]) for r in result.revisions)
                print(f"{action} {len(result.revisions)} observation(s) and verified {attachments} attachment(s).")
                print(f"Manual campaign {result.directory.name}")
                print(result.directory)
                for r in result.revisions:
                    print(f"Original row {r.source_row} | observation {r.observation_id} | revision {r.revision_id}")
                if result.unavailable:
                    print(f"Retained evidence unavailable: {result.unavailable} reference(s)")
            return 0
        if args.command == "app":
            from .app import launch
            return launch(args.study)
        if args.command == "export":
            count = export_campaign(args.campaign, args.output, latest_schema=args.latest_schema)
            print(f"Exported {count} row(s) to {args.output}")
            print(f"Sources: {sources_path(args.output)}")
            return 0
        if args.command == "reproject":
            counts = reproject_campaign(args.campaign)
            print(f"Reprojected {sum(counts.values())} admitted cell(s) from saved receipts")
            return 0
        if args.command == "refresh-models":
            study = load_study(args.study)
            models = [target.model for target in study.targets if target.provider == "openrouter"]
            path, data = refresh(args.study, models)
            print(f"Saved {len(data['models'])} public OpenRouter model(s) at {data['retrieved_at']} to {path}")
            return 0
        if args.command == "auth":
            manage(args.action, args.provider)
            return 0
        if args.command == "reconcile":
            directory, changed, current = reconcile(args.campaign, billing_evidence=args.billing_evidence)
            print(f"Reconciled {changed} changed attempt(s) from saved receipts | {format_balance(current)}")
            print(directory / "results.jsonl")
            return 0
        from .study_commands import run
        return run(args, transport, dispatch)
    except KeyboardInterrupt:
        print("vectorprobe: interrupted", file=sys.stderr)
        if args.command in {"run", "resume"}:
            print("Use resume to recover admitted work. If initial admission was interrupted, run the study again.",
                  file=sys.stderr)
        return 130
    except (AuthError, StudyError, OSError, UnicodeError, sqlite3.Error) as exc:
        print(f"vectorprobe: {exc}", file=sys.stderr)
        return 2
