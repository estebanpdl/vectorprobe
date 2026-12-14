"""Terminal and JSON reports for study planning, dispatch and recovery."""

from collections import Counter
import json
from textwrap import shorten

from .auth.schema import AuthError
from .cli_output import balance_rows, display_path, json_text, one_line, progress, save_summary, summary
from .configuration.schema import StudyError
from .configuration.study import load_study
from .execution.campaign import preview
from .execution.journal import check_directory, encode
from .execution.runner import publish, resume
from .planning.conditions import UNAVAILABLE, condition_label, requested_condition
from .planning.planner import compile_plan
from .preflight import balance_record, group_issue, proposal_report, resume_report


INCOMPLETE = {"received_error", "outcome_unknown", "parse_error", "truncated", "incomplete",
              "pending", "prepared", "unsent", "tool_error", "route_mismatch"}


def _calls(n):
    return f"{n} call" if n == 1 else f"{n} calls"


def _status(value, count=1):
    labels = {"outcome_unknown": "unknown outcome", "received_error": "provider error"}
    name = labels.get(value, value.replace("_", " "))
    if count != 1 and value in {"outcome_unknown", "received_error", "tool_error", "parse_error", "route_mismatch"}:
        name += "es" if value == "route_mismatch" else "s"
    return name


def _cost_rows(data, rows, attention):
    pricing = data["pricing"]
    costs = pricing["selected"]
    cap = pricing["cap_usd"]
    if data["command"] == "estimate" or data["transport"] == "direct":
        if costs["incomplete_calls"]:
            rows.append(("Known estimate", f"USD {costs['known_subtotal_usd']} (partial)"))
            attention.append(("Unpriced", f"{_calls(costs['incomplete_calls'])} with missing prices"))
        else:
            rows.append(("List estimate", "USD " + costs["estimated_usd"]))
        if costs["unbounded_calls"]:
            rows.append(("Upper bound", f"Unbounded for {_calls(costs['unbounded_calls'])}"))
        else:
            rows.append(("Upper bound", "USD " + costs["upper_usd"]))
        if costs["prepared_calls"]:
            upper = costs["additional_upper_usd"]
            rows.append(("Prepared", f"{_calls(costs['prepared_calls'])} already reserved"))
            rows.append(("Additional max", f"USD {upper}" if upper is not None else "Unbounded"))
    if data["transport"] == "fake":
        rows.append(("Fixture spend", "USD 0"))
    else:
        rows.append(("Spend cap", "unlimited" if cap is None else "USD " + cap))
        rows.extend(balance_rows(pricing["balance"]))
    previous = pricing.get("previous_cap_usd", cap)
    if previous != cap:
        attention.append(("Cap change", f"USD {previous or 'unlimited'} -> {cap or 'unlimited'}"))
    if costs["individually_blocked"]:
        additional = costs["calls"] - costs["prepared_calls"]
        attention.append(("Cap", f"Cannot reserve {costs['individually_blocked']} of {_calls(additional)} individually."))
    if later := pricing["later_resume"]:
        amount = later["estimated_usd"]
        estimate = "partial estimate" if amount is None else f"USD {amount} estimated"
        attention.append(("Later resume", f"{_calls(later['calls'])}, {estimate}"))
    for rate in pricing["zero_rates"]:
        attention.append(("Zero rates", f"{rate['provider']}/{rate['model']} - {', '.join(rate['components'])}"))


def _condition_row(item, groups):
    status, count = item["status"], item["count"]
    label = "Skipped" if status in UNAVAILABLE else _status(status).capitalize()
    condition, axes = item["condition"], item["cause_axis"]
    description = condition_label(condition, axes)
    # Distinguish groups without attributing a failure to every requested setting.
    related = [g["condition"] for g in groups if g["provider"] == item["provider"] and g["model"] == item["model"]]
    context = [key for key, value in condition.items() if key not in axes and value is not None
               and ((not axes and value not in ("none", "provider_default"))
                    or len({c.get(key) for c in related if c.get(key) is not None}) > 1)]
    if context:
        description += f"  [{condition_label(condition, context)}]"
    if status == "unverified":
        description += "  (unverified)"
    reason = item["reason"].removeprefix(item["model"] + ": ")
    return label, (f"{count} {'cell' if count == 1 else 'cells'}   {item['provider']}/{item['model']}   "
                   f"{description}   provider: {json.dumps(reason, ensure_ascii=False)}")


def _condition_rows(groups, report, *, shown=()):
    visible = [item for item in groups if encode(item) not in shown] if shown else groups
    rows = [_condition_row(item, groups) for item in visible[:5]]
    if len(visible) > 5:
        more = len(visible) - 5
        target = f"the report at {display_path(report)}" if report else "results.jsonl"
        rows.append(("Details", f"{more} more {'group' if more == 1 else 'groups'} in {target}"))
    return rows


def _plan_summary(data, path=None, *, run_report=None):
    command = data["command"]
    title = {"validate": "Validation", "estimate": "Estimate",
             "run": "Run preflight", "resume": "Resume preflight"}[command]
    rows, attention = [], []
    if command == "validate":
        matrix = data["matrix"]
        dimensions = [f"{matrix[key]} {singular if matrix[key] == 1 else key}"
                      for key, singular in (("cells", "cell"), ("queries", "query"), ("models", "model"))]
        rows.append(("Plan", ", ".join(dimensions)))
    if command == "resume":
        replacements = data["replacements"]
        rows.append(("Selected", _calls(data["eligible_calls"])))
        rows.append(("Replacements", f"{replacements['selected']} selected, "
                     f"{replacements['outcome_unknown']} unknown, {replacements['transient_received_error']} transient"))
    else:
        rows.append(("New work", _calls(data["eligible_calls"])))
        change = data["comparison"]
        if change["matched"] or change["kept"] or change["upgrades"]:
            rows.append(("Cells", f"{change['matched']} matched, {change['kept']} kept, {change['new']} new, "
                         f"{change['upgrades']} upgrades"))
        if change["upgrades"]:
            attention.append(("Upgrades", "Newly qualified cells are eligible on resume."))
        elif not change["new"]:
            attention.append(("Existing", "All proposed cells are already present."))
    rows.append(("Transport", "offline fixture" if data["transport"] == "fake" else "direct"))
    unavailable = data.get("unavailable", [])
    if unavailable:
        rows.append(("Coverage", ", ".join(f"{n} {s}" for s, n in data["capabilities"].items() if n)))
    attention.extend(_condition_rows(unavailable, path or run_report))
    if "pricing" in data:
        _cost_rows(data, rows, attention)
    attention.extend(("Warning", message) for message in data["warnings"])
    files = [("Details", display_path(path))] if path and len(unavailable) <= 5 else []
    summary(f"{title} | {data['study_id']}", rows, attention, files)


def _failure_reason(row):
    for field in ("error_message", "reason", "error_code", "raw_issue"):
        value = row.get(field)
        if isinstance(value, str) and value.strip() and not value.lstrip().startswith(("{", "[")):
            return shorten(one_line(value), width=100, placeholder="...")
    return {"pending": "not dispatched", "prepared": "prepared but not dispatched",
            "outcome_unknown": "no durable receipt"}.get(row["status"], "see the attempt receipt")


def _result_summary(data, directory, detail, warning):
    result = data["results"]
    counts = result["counts"]
    rows = [("Cells", ", ".join(f"{n} {_status(s, n)}" for s, n in counts.items())),
            ("This command", _calls(result["calls"]))]
    if data["transport"] == "fake":
        rows.append(("Fixture spend", "USD 0"))
    else:
        rows.extend(balance_rows(result["balance"]))
    attention = []
    stops = Counter(entry["reason"] for entry in result["stops"])
    for reason, count in stops.most_common(5):
        if reason.startswith("Route paused |"):
            attention.append(("Route paused", reason.partition("|")[2].strip()))
        else:
            attention.append(("Cap stop", f"{_calls(count)} - {reason}"))
    if len(stops) > 5:
        attention.append(("Stops", f"{len(stops) - 5} more reasons in the report."))
    # Run preflight already showed proposed skips. The campaign can also contain retained cells.
    shown = {encode(item) for item in data["unavailable"]} if data["command"] == "run" else set()
    conditions = [item for item in result["issues"] if "condition" in item]
    condition_rows = _condition_rows(conditions, detail, shown=shown)
    attention.extend(condition_rows)
    failures = [item for item in result["issues"] if "condition" not in item]
    for issue in failures[:5]:
        attention.append(("Check", f"{issue['count']} {_status(issue['status'], issue['count'])} on "
                          f"{issue['provider']}/{issue['model']} - {issue['reason']}"))
    if len(failures) > 5:
        attention.append(("Check", f"{len(failures) - 5} more groups in results.jsonl."))
    if counts.get("outcome_unknown"):
        attention.append(("Next", "Check attempts.jsonl before considering --resend-unknown. A resend can duplicate work."))
    elif any(counts.get(s) for s in ("pending", "prepared", "unsent")):
        attention.append(("Next", "Check the pending work and limits before using resume."))
    if warning:
        attention.append(("Warning", warning))
    files = [("Directory", display_path(directory)),
             ("Records", "results.jsonl, attempts.jsonl, journal.sqlite")]
    if detail and len(condition_rows) <= 5:
        files.append(("Details", detail.name))
    title = "Run" if data["command"] == "run" else "Resume"
    summary(f"{title} | {data['study_id']}", rows, attention, files)


class CampaignReport:
    """Observe the same locked campaign as the scheduler and projections."""

    def __init__(self, as_json):
        self.as_json = as_json
        self.calls = 0
        self.stops = []
        self.issues = {}

    def _start(self, data, run_report=None):
        self.data = data
        pricing = data["pricing"]
        changed_cap = pricing.get("previous_cap_usd", pricing["cap_usd"]) != pricing["cap_usd"]
        if not self.as_json and (data["eligible_calls"] or any(data.get("replacements", {}).values())
                                 or data.get("unavailable") or pricing["later_resume"] or changed_cap):
            _plan_summary(data, run_report=run_report)
            print(flush=True)

    def plan(self, plan, view):
        self._start(proposal_report("run", plan, view), plan.study.output / plan.run_id / "run.summary.json")

    def recovery(self, campaign, counts, resend, outstanding):
        self.selection = campaign, counts, resend, outstanding

    def costs(self, items, budget, balance):
        self._start(resume_report(*self.selection, items, budget, balance))

    def finished(self, job, status):
        self.calls += 1
        if not self.as_json:
            coord = job.cell.admission.coordinate
            query = coord.query_id if len(coord.query_id) <= 28 else coord.query_id[:25] + "..."
            if status in {"refused", "filtered"}:
                condition = requested_condition(job.cell.request, job.cell.admission.language)
                keys = [key for key, value in condition.items() if value not in (None, "none", "provider_default")]
                subject = f"{coord.provider}/{coord.requested_model}  {query} #{coord.repetition_index}"
                progress("Call", self.calls, None, status, f"{subject}  {condition_label(condition, keys)}")
                return
            search = "on" if coord.search_requested else "off"
            location = (job.cell.request.get("search_location") or {}).get("profile")
            if location and location != "none":
                search += f"/{location}"
            subject = f"{coord.provider}/{coord.requested_model}  {query} #{coord.repetition_index}  search {search}"
            reasoning = getattr(coord, "reasoning_requested", None)
            if reasoning is not None:
                subject += "  reasoning " + ("on" if reasoning else "off")
            progress("Call", self.calls, None, _status(status), subject)

    def stopped(self, job_id, reason):
        self.stops.append(dict(job_id=job_id, reason=reason))

    def record(self, row):
        if row["status"] != "answered":
            raw = row.get("raw_response")
            error = raw.get("error") if isinstance(raw, dict) else None
            reason = row["capability_reason"] if row["status"] in UNAVAILABLE else _failure_reason(row)
            group_issue(self.issues, row["effective_request"], row["language"], row["status"], reason,
                        code=row.get("error_code"), parameter=error.get("param") if isinstance(error, dict) else None,
                        terminal=row.get("error_class") == "terminal")

    def complete(self, directory, revision, counts, balance):
        issues = list(self.issues.values())
        if self.data["command"] == "resume":
            self.data["unavailable"] = [item for item in issues if item["status"] in UNAVAILABLE]
        files = {name: str(directory / name) for name in
                 ("results.jsonl", "attempts.jsonl", "study.snapshot.json", "journal.sqlite")}
        self.data["results"] = dict(revision=revision, calls=self.calls, counts=dict(sorted(counts.items())),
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

    def show(self):
        if self.as_json:
            print(json_text(self.data))
        else:
            if self.calls:
                print()
            _result_summary(self.data, self.directory, self.detail, self.warning)


def run(args, transport, dispatch):
    report = CampaignReport(args.json)
    if args.command == "resume":
        _, counts = resume(args.campaign, transport, report.recovery, resend=args.resend_unknown,
                           dispatch=dispatch, on_stop=report.stopped, on_cost=report.costs, observer=report)
    else:
        if args.study.is_dir():
            check_directory(args.study)
        study = load_study(args.study, runs=args.runs, query=args.query, language=args.language)
        plan = compile_plan(study)
        if args.command in ("validate", "estimate"):
            data = proposal_report(args.command, plan, preview(plan))
            if args.json:
                print(json_text(data))
            else:
                path = study.output / f"{plan.run_id[:16]}.{args.command}.summary.json"
                save_summary(path, data)
                _plan_summary(data, path)
            return 0
        counts = publish(plan, transport, report.plan, dispatch=dispatch, on_stop=report.stopped, observer=report)
    report.show()
    return int(any(counts[status] for status in INCOMPLETE))
