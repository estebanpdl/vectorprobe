"""Plan model studies, estimate costs and run durable campaigns."""

import argparse
import sqlite3
import sys
import warnings
from pathlib import Path

from .execution.adapter import Transport, fake_transport
from .auth.schema import AuthError
from .configuration.schema import StudyError
from .configuration.settings import ENDPOINTS


class _AuthParser(argparse.ArgumentParser):
    def error(self, message):
        # argparse ordinarily echoes invalid positional values.
        super().error("expected auth {set,status,remove} PROVIDER")


def _parser(auth=False) -> argparse.ArgumentParser:
    parser_class = _AuthParser if auth else argparse.ArgumentParser
    parser = parser_class(prog="vectorprobe", description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    from .knowledge.commands import configure
    configure(commands)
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
        if name == "estimate":
            cmd.add_argument("--by-model", action="store_true", help="List models by decreasing cost within each provider")
    manual = commands.add_parser("manual", help="Record observations collected in a browser", allow_abbrev=False)
    manual.add_argument("--json", action="store_true", help="Print the complete JSON report")
    actions = manual.add_subparsers(dest="action", required=True)
    for name, description in (("template", "Write starter rows for the study queries"),
                              ("import", "Validate and journal manual observations and their declared evidence")):
        command = actions.add_parser(name, help=description, allow_abbrev=False)
        command.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Print the complete JSON report")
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
    recovery.add_argument("--retry-unsupported", action="store_true",
                          help="Retry explicit capability rejections and attempt cells held by those receipts")
    receipts = commands.add_parser("reconcile", help="Recalculate search evidence and price saved receipts offline", allow_abbrev=False)
    receipts.add_argument("campaign", type=Path, metavar="CAMPAIGN")
    receipts.add_argument("--billing-evidence", type=Path, metavar="FILE.toml",
                          help="Apply dated Mistral billing evidence to the named attempts")
    refresh_cmd = commands.add_parser("refresh-models", help="Update the shared OpenRouter endpoint catalog")
    refresh_cmd.add_argument("study", type=Path, nargs="?", metavar="STUDY.toml",
                             help="Fetch only the OpenRouter models in this study")
    keys = commands.add_parser("auth", help="Manage local provider keys", allow_abbrev=False)
    for subcommand in (export, project, receipts, refresh_cmd, keys):
        subcommand.add_argument("--json", action="store_true", help="Print the complete JSON report without progress")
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
        if args.command == "knowledge":
            from .knowledge.commands import run
            return run(args)
        if args.command == "blueprint":
            from .blueprint.commands import run
            return run(args, dispatch=dispatch)
        if args.command == "app":
            from .app import launch
            return launch(args.study)
        if args.command in {"manual", "export", "reproject", "reconcile", "refresh-models", "auth"}:
            from .utility_commands import run
            return run(args)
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
