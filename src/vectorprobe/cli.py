"""Command-line interface for local study validation and synthetic runs."""

import argparse
import sys
from collections import Counter
from pathlib import Path

from .adapter import Transport, fake_transport
from .auth.commands import manage
from .auth.schema import AuthError, ENVIRONMENT
from .planner import Plan, compile_plan
from .results import Preview, preview, publish, results_path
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
    keys = commands.add_parser("auth", help="Manage local provider keys", allow_abbrev=False)
    keys.add_argument("action", choices=("set", "status", "remove"))
    keys.add_argument("provider", choices=sorted(ENVIRONMENT))
    return parser


def _preflight(plan: Plan, view: Preview) -> None:
    print(f"Study {plan.study.id} | campaign {plan.run_id}")
    print(f"{len(plan.cells)} cells | {len(plan.study.queries)} queries | {len(plan.study.targets)} models"
          f" | {len(plan.study.search)} search conditions | {plan.study.repetitions} repetitions")
    print(f"Matched {view.comparison.matched} | kept {view.comparison.kept} | new {len(view.additions)}")
    coverage = Counter(c.admission.capability for c in plan.cells)
    print("Offline capability: " + ", ".join(f"{s}={coverage[s]}" for s in ("supported", "unsupported", "unverified")))
    eligible = sum(c.admission.capability == "supported" for c in view.additions)
    print(f"Offline transport: {eligible} eligible new calls")
    unavailable = Counter(c.admission.coordinate.provider for c in plan.cells if c.admission.capability != "supported")
    for provider, count in unavailable.items():
        print(f"  {provider}: {count} unverified (no offline adapter)")
    if not view.additions:
        print("All proposed cells are already present.")


def main(argv: list[str] | None = None, *, transport: Transport = fake_transport) -> int:
    argv = sys.argv[1:] if argv is None else argv
    args = _parser(auth=argv[:1] == ["auth"]).parse_args(argv)
    try:
        if args.command == "auth":
            manage(args.action, args.provider)
            return 0
        study = load_study(args.study, runs=args.runs, query=args.query, language=args.language)
        plan = compile_plan(study)
        if args.command == "validate":
            _preflight(plan, preview(plan))
            return 0
        counts = publish(plan, transport, _preflight)
        print("Results: " + ", ".join(f"{status}={count}" for status, count in sorted(counts.items())))
        print(results_path(plan))
        incomplete = ("received_error", "outcome_unknown", "parse_error", "truncated", "incomplete")
        return int(any(counts[status] for status in incomplete))
    except (AuthError, StudyError, OSError, UnicodeError) as exc:
        print(f"vectorprobe: {exc}", file=sys.stderr)
        return 2
