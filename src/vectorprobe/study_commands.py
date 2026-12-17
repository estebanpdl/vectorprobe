"""Study CLI orchestration and versioned planning and campaign reports."""

import json
from textwrap import shorten
from time import monotonic

from .auth.schema import AuthError
from .cli_output import json_text, one_line, save_summary
from .configuration.schema import StudyError
from .configuration.study import load_study
from .execution.campaign import preview
from .execution.journal import check_directory
from .execution.rejections import rejected_control, rejection_diagnostic
from .execution.runner import publish, resume
from .planning.conditions import UNAVAILABLE
from .planning.planner import compile_plan
from .preflight import balance_record, group_issue, groups_by_cause, proposal_report, resume_report, run_preview
from .terminal_display import ProgressSession, warn_display
from .terminal_plan import _plan_summary
from .terminal_results import CampaignResults


INCOMPLETE = {"received_error", "outcome_unknown", "parse_error", "truncated", "incomplete",
              "pending", "prepared", "unsent", "tool_error", "route_mismatch"}


def _failure_reason(row):
    for field in ("error_message", "reason", "error_code", "raw_issue"):
        value = row.get(field)
        if isinstance(value, str) and value.strip() and not value.lstrip().startswith(("{", "[")):
            return shorten(one_line(value), width=100, placeholder="...")
    return {"pending": "not dispatched", "prepared": "prepared but not dispatched",
            "outcome_unknown": "no durable receipt"}.get(row["status"], "see the attempt receipt")


class CampaignReport:
    """Observe the same locked campaign as the scheduler and projections."""

    def __init__(self, as_json):
        self.as_json = as_json
        self.calls = 0
        self.unverified_attempted = 0
        self.rejected_controls = 0
        self.stops = []
        self.issues = {}
        self.started = monotonic()
        self.display = None if as_json else ProgressSession()
        self.progress = None
        self.proposal = ()

    def setup(self, message):
        if self.display:
            self.display.setup(message)

    def _start(self, data, plan=None, view=None):
        self.data = data
        if self.display is None:
            return
        self.display.preflight(lambda: self._preview(data, plan, view))
        if data["eligible_calls"]:
            self.setup("Preparing calls…")
            self.progress = self.display.begin()

    @staticmethod
    def _preview(data, plan, view):
        pricing = data["pricing"]
        changed_cap = pricing.get("previous_cap_usd", pricing["cap_usd"]) != pricing["cap_usd"]
        if (data["eligible_calls"] or any(data.get("replacements", {}).values())
                or data.get("unavailable") or pricing["later_resume"] or changed_cap):
            _plan_summary(run_preview(data, plan, view) if plan else data)
            print(flush=True)

    def plan(self, plan, view):
        self.proposal = plan, view

    def recovery(self, campaign, counts, resend, outstanding):
        self.selection = campaign, counts, resend, outstanding

    def forecast(self, forecast):
        if self.proposal:
            data = proposal_report("run", *self.proposal, forecast=forecast)
        else:
            data = resume_report(*self.selection, forecast)
        data["forecast"] = forecast.reference
        if not forecast.summary["history_available"] and not any(
                warning.startswith("Shared observations") for warning in data["warnings"]):
            data["warnings"].append("Shared observations could not be read. Forecasting without learned evidence.")
        self._start(data, *self.proposal)

    def finished(self, job, status):
        self.calls += 1

    def stopped(self, job_id, reason):
        self.stops.append(dict(job_id=job_id, reason=reason))

    def record(self, row):
        if row.get("capability") == "unverified" and row.get("dispatch_order") is not None:
            self.unverified_attempted += 1
        if row["status"] == "answered":
            return ()
        raw = row.get("raw_response")
        error = raw.get("error") if isinstance(raw, dict) else None
        if not isinstance(error, dict):
            error = raw
        request, language, status = row["effective_request"], row["language"], row["status"]
        control = row["rejected_control"] if "rejected_control" in row else rejected_control(request, row, raw)
        if control:
            self.rejected_controls += 1
        reason = row["capability_reason"] if status in UNAVAILABLE else _failure_reason(row)
        # Use the original reason to identify the condition, but keep provider prose
        # out of both the saved summary and stdout JSON.
        diagnostic = None
        if control:
            diagnostic = rejection_diagnostic(request, control)
        elif status in {"received_error", "refused", "filtered"}:
            diagnostic = {"received_error": "Provider returned an error", "refused": "Provider refused the request",
                          "filtered": "Provider filtered the response"}[status]
        fields = dict(code=row.get("error_code"), parameter=error.get("param") if isinstance(error, dict) else None,
                      terminal=row.get("error_class") == "terminal")
        issue = group_issue(self.issues, request, language, status, reason, report_reason=diagnostic, **fields)
        return control, issue, reason

    def complete(self, directory, revision, counts, balance):
        # Read the published rows under the writer lock. Keep only the diagnostics,
        # never the whole campaign's requests and response bodies, in memory.
        diagnostics = {}
        with (directory / "results.jsonl").open(encoding="utf-8") as stream:
            for line in stream:
                row = json.loads(line)
                details = self.record(row)
                if details and not self.as_json:
                    diagnostics[row["job_id"]] = details
        issues = list(self.issues.values())
        if self.data["command"] == "resume":
            self.data["unavailable"] = [item for item in issues if item["status"] in UNAVAILABLE]
            self.data["groups_by_cause"] = groups_by_cause(self.data["unavailable"])
        files = {name: str(directory / name) for name in
                 ("results.jsonl", "attempts.jsonl", "study.snapshot.json", "journal.sqlite")}
        self.data["results"] = dict(revision=revision, calls=self.calls, counts=dict(sorted(counts.items())),
                                    rejected_controls=self.rejected_controls,
                                    unverified_attempted=self.unverified_attempted,
                                    balance=balance_record(balance), stops=self.stops, issues=issues, files=files)
        self.directory = directory
        self.warning = None
        self.detail = directory / (self.data["command"] + ".summary.json")
        if self.as_json:
            return
        try:
            save_summary(self.detail, self.data)
        except (AuthError, StudyError, OSError) as exc:
            # The journal and projections have already been committed. Never suggest a repeat dispatch.
            self.warning = f"Results saved. Could not write {self.detail.name} ({exc})."
            self.detail = None
        # Display failures must not invalidate a saved report or leak partial totals.
        try:
            self.results = CampaignResults(self.started)
            self.results.load(directory, diagnostics)
        except Exception:
            self.results = None

    def show(self):
        if self.as_json:
            print(json_text(self.data))
            return
        if self.results is not None:
            try:
                if self.calls:
                    print()
                self.results.show(self.data, self.directory, self.detail, self.warning)
                return
            except Exception:
                pass
        warn_display(f"Terminal cost summary unavailable. See results.jsonl and attempts.jsonl in {one_line(self.directory)}.")
        if self.warning:
            warn_display(self.warning)


def run(args, transport, dispatch):
    report = CampaignReport(args.json)
    try:
        status = _execute(args, transport, dispatch, report)
    finally:
        if report.display:
            report.display.finish()
    if args.command in {"run", "resume"}:
        report.show()
    return status


def _execute(args, transport, dispatch, report):
    if args.command == "resume":
        report.setup("Reading the saved campaign…")
        _, counts = resume(args.campaign, transport, report.recovery, resend=args.resend_unknown,
                           retry_unsupported=args.retry_unsupported, dispatch=dispatch, on_stop=report.stopped,
                           observer=report)
    else:
        if args.command == "run":
            report.setup("Reading the study…")
        if args.study.is_dir():
            check_directory(args.study)
        study = load_study(args.study, runs=args.runs, query=args.query, language=args.language)
        if args.command == "run":
            gateway = any(t.provider == "openrouter" for t in study.targets)
            report.setup("Resolving OpenRouter routes…" if gateway else "Resolving model settings…")
        plan = compile_plan(study)
        if args.command in ("validate", "estimate"):
            data = proposal_report(args.command, plan, preview(plan))
            if args.json:
                print(json_text(data))
            else:
                path = study.output / f"{plan.run_id[:16]}.{args.command}.summary.json"
                save_summary(path, data)
                _plan_summary(data, path, by_model=getattr(args, "by_model", False))
            return 0
        report.setup("Checking the campaign and prices…")
        counts = publish(plan, transport, report.plan, dispatch=dispatch, on_stop=report.stopped, observer=report)
    return int(any(counts[status] for status in INCOMPLETE))
