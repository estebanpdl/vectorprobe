"""Command-line interface for local study validation and synthetic runs."""

import argparse
import sqlite3
import sys
from collections import Counter
from pathlib import Path

from .adapter import Transport, fake_transport
from .auth.commands import manage
from .auth.schema import AuthError, ENVIRONMENT
from .campaign import Preview, preview
from .planner import Plan, compile_plan
from .results import results_path
from .runner import publish, resume
from .schema import StudyError
from .study import load_study


class _AuthParser(argparse.ArgumentParser):
    def error(self, message):
        # argparse ordinarily echoes invalid positional values.
        super().error("expected auth {set,status,remove} PROVIDER")


def _parser(auth=False) -> argparse.ArgumentParser:
    parser_class = _AuthParser if auth else argparse.ArgumentParser
    parser = parser_class(prog="vectorprobe", description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    for name, desc in (("validate", "Check study inputs and preview offline cells"),
                       ("run", "Write synthetic results with the offline transport")):
        cmd = commands.add_parser(name, help=desc, description=desc, allow_abbrev=False)
        cmd.add_argument("study", type=Path, metavar="STUDY.toml")
        cmd.add_argument("--runs", type=int, metavar="N", help="Override the repetition count")
        cmd.add_argument("--query", metavar="TEXT", help="Replace query inputs with one exact prompt")
        cmd.add_argument("--language", metavar="TAG", help="Select a language for a multilingual ad-hoc query")
    recovery = commands.add_parser("resume", help="Recover a saved offline campaign", allow_abbrev=False)
    recovery.add_argument("campaign", type=Path, metavar="CAMPAIGN")
    recovery.add_argument("--resend-unknown", action="store_true",
                          help="Allow one linked replacement for each eligible uncertain attempt")
    keys = commands.add_parser("auth", help="Manage local provider keys", allow_abbrev=False)
    keys.add_argument("action", choices=("set", "status", "remove"))
    keys.add_argument("provider", choices=sorted(ENVIRONMENT))
    return parser


def _preflight(plan: Plan, view: Preview) -> None:
    print(f"Study {plan.study.id} | campaign {plan.run_id}")
    print(f"{len(plan.cells)} cells | {len(plan.study.queries)} queries | {len(plan.study.targets)} models"
          f" | {len(plan.study.search)} search conditions | {plan.study.repetitions} repetitions")
    print(f"Matched {view.comparison.matched} | kept {view.comparison.kept} | new {len(view.additions)}"
          f" | adapter upgrades {len(view.upgrades)}")
    coordinates = {cell.admission.coordinate for cell in plan.cells}
    proposed = [cell for cell in view.cells if cell.admission.coordinate in coordinates]
    coverage = Counter(c.admission.capability for c in proposed)
    print("Offline capability: " + ", ".join(f"{s}={coverage[s]}" for s in ("supported", "unsupported", "unverified")))
    eligible = sum(c.admission.capability == "supported" for c in view.additions)
    print(f"Offline transport: {eligible} eligible new calls")
    unavailable = Counter((c.admission.coordinate.provider, c.admission.coordinate.requested_model,
                           c.admission.capability, c.request.get("capability_reason", "No offline mapping"))
                          for c in proposed if c.admission.capability != "supported")
    for (provider, model, capability, reason), count in unavailable.items():
        print(f"  {provider}/{model}: {count} {capability} ({reason})")
    if view.upgrades:
        print("Newly qualified mappings are eligible on resume.")
    elif not view.additions:
        print("All proposed cells are already present.")


def _resume_preflight(campaign, counts, resend, outstanding):
    print(f"Study {campaign.manifest['study_id']} | campaign {campaign.manifest['run_id']} | revision {campaign.revision}")
    print(f"Eligible replacements: outcome_unknown={counts['resend_outcome_unknown']}, "
          f"transient received_error={counts['resend_received_error']}")
    selected = sum(counts.values()) if resend else 0
    print(f"Selected replacements: {selected}. Offline provider spend: $0.")
    if selected:
        print("A replacement can duplicate an earlier dispatch. Prior billing exposure stays in attempts.jsonl.")
    for row in outstanding:
        amount = "unknown" if row["cost_usd"] is None else row["cost_usd"]
        print(f"Exposure {row['state']} | job {row['job_id']} | attempt {row['attempt_id']} | USD {amount}")


def main(argv: list[str] | None = None, *, transport: Transport = fake_transport) -> int:
    argv = sys.argv[1:] if argv is None else argv
    args = _parser(auth=argv[:1] == ["auth"]).parse_args(argv)
    try:
        if args.command == "auth":
            manage(args.action, args.provider)
            return 0
        if args.command == "resume":
            path, counts = resume(args.campaign, transport, _resume_preflight, resend=args.resend_unknown)
        else:
            study = load_study(args.study, runs=args.runs, query=args.query, language=args.language)
            plan = compile_plan(study)
            if args.command == "validate":
                _preflight(plan, preview(plan))
                return 0
            path = results_path(plan)
            counts = publish(plan, transport, _preflight)
        print("Results: " + ", ".join(f"{status}={count}" for status, count in sorted(counts.items())))
        print(path)
        incomplete = ("received_error", "outcome_unknown", "parse_error", "truncated", "incomplete",
                      "pending", "prepared", "unsent", "tool_error")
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
