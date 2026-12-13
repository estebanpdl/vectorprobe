"""Plan model studies, estimate costs and run durable campaigns."""

import argparse
import sqlite3
import sys
from collections import Counter
from pathlib import Path

from .execution.adapter import Transport, fake_transport
from .auth.commands import manage
from .auth.schema import AuthError
from .execution.campaign import Preview, preview
from .reporting.exports import export_campaign, reproject_campaign, sources_path
from .planning.planner import Plan, compile_plan
from .preflight import format_balance, proposal_costs, resume_costs, show_fixture_spend, show_gateway_pools
from .accounting.reconcile import reconcile
from .execution.results import results_path
from .execution.runner import publish, resume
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


def _preflight(plan: Plan, view: Preview) -> None:
    print(f"Study {plan.study.id} | campaign {plan.run_id}")
    print(f"{len(plan.cells)} cells | {len(plan.study.queries)} queries | {len(plan.study.targets)} models"
          f" | {len(plan.study.search)} search conditions | {plan.study.repetitions} repetitions"
          f" | {len(plan.study.reasoning)} reasoning conditions")
    print(f"Matched {view.comparison.matched} | kept {view.comparison.kept} | new {len(view.additions)}"
          f" | adapter upgrades {len(view.upgrades)}")
    coordinates = {cell.admission.coordinate for cell in plan.cells}
    proposed = [cell for cell in view.cells if cell.admission.coordinate in coordinates]
    show_gateway_pools(cell.request for cell in proposed)
    coverage = Counter(c.admission.capability for c in proposed)
    print("Offline capability: " + ", ".join(f"{s}={coverage[s]}" for s in ("supported", "unsupported", "unverified")))
    if plan.study.search_location is not None:
        profiles = Counter(((c.request.get("search_location") or {}).get("profile", "none") if c.request["web_search"]
                            else None, c.admission.capability) for c in proposed)
        for (profile, status), count in profiles.items():
            exposure = "" if status == "supported" else " | zero dispatch and exposure"
            print(f"  Search location {profile if profile is not None else '(search off)'} | {status}={count}{exposure}")
    eligible = sum(c.admission.capability == "supported" for c in view.additions)
    print(f"{view.transport} transport: {eligible} eligible new calls")
    new_ids = {c.admission.job_id for c in view.additions}
    existing = Counter(c.request["web_search"] for c in view.cells if c.admission.job_id not in new_ids)
    print(f"Existing cells: search-off={existing[False]}, search-on={existing[True]}")
    unavailable = Counter((c.admission.coordinate.provider, c.admission.coordinate.requested_model,
                           (c.request.get("search_location") or {}).get("profile"),
                           c.admission.capability, c.request.get("capability_reason", "No offline mapping"))
                          for c in proposed if c.admission.capability != "supported")
    for (provider, model, profile, capability, reason), count in unavailable.items():
        label = f" location={profile}" if profile is not None else ""
        print(f"  {provider}/{model}: {count} {capability}{label} ({reason})")
    if view.upgrades:
        print("Newly qualified mappings are eligible on resume.")
    elif not view.additions:
        print("All proposed cells are already present.")


def _run_preflight(plan, view):
    _preflight(plan, view)
    proposal_costs(view)


def _resume_preflight(campaign, counts, resend, outstanding):
    print(f"Study {campaign.manifest['study_id']} | campaign {campaign.manifest['run_id']} | revision {campaign.revision}")
    print(f"Eligible replacements: outcome_unknown={counts['resend_outcome_unknown']}, "
          f"transient received_error={counts['resend_received_error']}")
    selected = sum(counts.values()) if resend else 0
    print(f"Selected replacements: {selected}. Transport: {campaign.manifest['transport_mode']}.")
    show_fixture_spend(campaign.manifest["transport_mode"])
    if selected:
        print("A replacement can duplicate an earlier dispatch. Both attempts remain in attempts.jsonl.")
    for row in outstanding:
        amount = "unbounded" if row["upper_usd"] is None else row["upper_usd"]
        print(f"Exposure {row['state']} | job {row['job_id']} | attempt {row['attempt_id']} | USD {amount}")


def main(argv: list[str] | None = None, *, transport: Transport = fake_transport, dispatch=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    args = _parser(auth=argv[:1] == ["auth"]).parse_args(argv)
    def cap_stop(job_id, reason):
        if reason.startswith("Route paused |"):
            print(f"{reason} | job {job_id}", flush=True)
        else:
            print(f"Cap stop | job {job_id} | {reason}", flush=True)
    def report_balance(mode, current):
        print(f"{mode} campaign | {format_balance(current)}")
    try:
        if args.command == "blueprint":
            if args.approved_by is not None and not args.approve:
                raise StudyError("--approved-by requires --approve")
            if args.draft is not None:
                from .blueprint.draft_run import run as run_draft
                return run_draft(args.input, args.draft, args.template, args.approval, approve=args.approve,
                                 approved_by=args.approved_by, dispatch=dispatch)
            if args.approval is not None or args.approve:
                raise StudyError("--approve and --approval require --draft SETTINGS")
            from .blueprint.jobs import run
            return run(args.input, capture=args.capture_only, saved=args.saved_snapshots, template_path=args.template)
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
        if args.command == "resume":
            path, counts = resume(args.campaign, transport, _resume_preflight, resend=args.resend_unknown,
                                  dispatch=dispatch, on_stop=cap_stop, on_cost=resume_costs, on_balance=report_balance)
        else:
            if args.study.is_dir():
                from .execution.journal import check_directory
                check_directory(args.study)
            study = load_study(args.study, runs=args.runs, query=args.query, language=args.language)
            plan = compile_plan(study)
            if args.command in ("validate", "estimate"):
                view = preview(plan)
                _preflight(plan, view)
                if args.command == "estimate":
                    proposal_costs(view)
                return 0
            path = results_path(plan)
            counts = publish(plan, transport, _run_preflight, dispatch=dispatch, on_stop=cap_stop, on_balance=report_balance)
        print("Results: " + ", ".join(f"{status}={count}" for status, count in sorted(counts.items())))
        print(path)
        incomplete = ("received_error", "outcome_unknown", "parse_error", "truncated", "incomplete",
                      "pending", "prepared", "unsent", "tool_error", "route_mismatch")
        return int(any(counts[status] for status in incomplete))
    except KeyboardInterrupt:
        print("vectorprobe: interrupted", file=sys.stderr)
        if args.command in {"run", "resume"}:
            print("Use resume to recover admitted work. If initial admission was interrupted, run the study again.",
                  file=sys.stderr)
        return 130
    except (AuthError, StudyError, OSError, UnicodeError, sqlite3.Error) as exc:
        print(f"vectorprobe: {exc}", file=sys.stderr)
        return 2
