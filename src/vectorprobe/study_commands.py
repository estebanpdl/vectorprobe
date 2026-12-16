"""Terminal and JSON reports for study planning, dispatch and recovery."""

from collections import Counter
import json
from textwrap import shorten

from .auth.schema import AuthError
from .cli_output import balance_rows, display_path, json_text, one_line, progress, save_summary, summary
from .configuration.schema import StudyError
from .configuration.study import load_study
from .knowledge.commands import prediction_rows
from .evidence.provider_errors import reported_error_fields
from .execution.campaign import preview
from .execution.journal import check_directory, encode
from .execution.rejections import rejected_control, rejection_diagnostic
from .execution.runner import publish, resume
from .planning.conditions import UNAVAILABLE, condition_label, requested_condition
from .planning.planner import compile_plan
from .preflight import balance_record, group_issue, groups_by_cause, proposal_report, resume_report


INCOMPLETE = {"received_error", "outcome_unknown", "parse_error", "truncated", "incomplete",
              "pending", "prepared", "unsent", "tool_error", "route_mismatch"}
GROUP_LIMIT = 5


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


def _skip_sentence(group):
    names = {"search": "web search", "location": "search location", "engine": "search engine",
             "api_version": "API version", "zdr": "ZDR"}
    settings = [f"{names.get(axis, axis.replace('_', ' '))} {value}" for axis, value in group["cause"].items()]
    if group["status"] == "skipped":
        return (" and ".join(settings) + "   " if settings else "") + "skipped by study TOML"
    if any("unsupported in campaign attempt " in reason for reason in group["reasons"] if reason):
        return (" and ".join(settings) + "   " if settings else "") + "rejected earlier in this campaign"
    outcome = "not yet verified" if group["status"] == "unverified" else "not supported"
    if not settings:
        # Groups without a setting share a single offline diagnostic.
        for reason in group["reasons"]:
            if reason and reason.strip():
                return f"{outcome}: {reason}"
        return f"{outcome} (condition not identified)"
    if len(settings) == 1:
        return f"{settings[0]} is {outcome}"
    return f"{', '.join(settings[:-1])} and {settings[-1]} are {outcome}"


def _provider_quote(message):
    """Escape non-printing characters before one_line can introduce non-JSON escapes."""
    quoted = json.dumps(message, ensure_ascii=False)
    return "".join(char if char.isprintable() else json.dumps(char)[1:-1] for char in quoted)


def _condition_row(item):
    count = item["count"]
    model = f"{item['provider']}/{item['model']}"
    if item["status"] in UNAVAILABLE:
        label, description = "Skipped", _skip_sentence(item)
    else:
        label = _status(item["status"]).capitalize()
        description = condition_label(item["condition"], item["cause_axis"])
        if message := item.get("provider_message"):
            description += f"   (provider said: {_provider_quote(message)})"
    return label, f"{count} {'cell' if count == 1 else 'cells'}   {model}   {description}"


def _group_total(status, groups, *, more=False):
    cells = sum(group["count"] for group in groups)
    unit = "group" if len(groups) == 1 else "groups"
    return (f"{cells} {status} {'cell' if cells == 1 else 'cells'} in "
            f"{len(groups)} {'more ' if more else ''}{unit}")


def _condition_rows(groups, *, label="Skipped", truncate=True):
    rows = []
    for status in ("unsupported", "unverified", "skipped"):
        matching = [g for g in groups if g["status"] == status]
        if not matching:
            continue
        visible = matching[:GROUP_LIMIT] if truncate else matching
        more = matching[len(visible):]
        scope = f"largest {GROUP_LIMIT} shown" if more else "all shown"
        rows.append((label, f"{_group_total(status, matching)} ({scope})"))
        rows.extend(_condition_row(g) for g in visible)
        if more:
            rows.append(("More", _group_total(status, more, more=True)))
    return rows


def _plan_summary(data, path=None):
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
    if command in ("validate", "estimate"):
        attention.extend(prediction_rows(data))
    groups = data.get("groups_by_cause", [])
    if groups or data.get("unconfirmed"):
        rows.append(("Coverage", ", ".join(f"{n} {s}" for s, n in data["capabilities"].items() if n)))
        attention.extend(_condition_rows(groups))
    if n := data.get("unverified_calls"):
        attention.append(("Planned", f"{n} {'cell' if n == 1 else 'cells'} will be attempted (capability not confirmed)"))
    if data.get("unconfirmed"):
        predictions = groups_by_cause(data["unconfirmed"])
        for group in predictions[:GROUP_LIMIT]:
            model = f"{group['provider']}/{group['model']}"
            reason = group["reasons"][0].removeprefix(group["model"] + ": ")
            if source := group.get("source_kind"):
                date = f" {group['date']}" if group.get("date") else ""
                citation = f" / {group['source']}" if source == "learned" else ""
                reason += f" ({source}{date}{citation})"
                url = group.get("source")
                if isinstance(url, str) and url.startswith(("https://", "http://")):
                    reason += " " + one_line(url)
            attention.append(("Warning", f"Vectorprobe expects: {model}   {reason}"))
        if len(predictions) > GROUP_LIMIT:
            attention.append(("More", f"{len(predictions) - GROUP_LIMIT} more predictions in the report"))
    if data.get("retry_unsupported"):
        attention.append(("Retry", f"{_calls(data['retry_unsupported'])} after earlier capability rejections"))
    if "pricing" in data:
        _cost_rows(data, rows, attention)
    attention.extend(("Warning", message) for message in data["warnings"])
    files = [("Details", ("all groups: " if groups else "") + display_path(path))] if path else []
    summary(f"{title} | {data['study_id']}", rows, attention, files)


def _failure_reason(row):
    for field in ("error_message", "reason", "error_code", "raw_issue"):
        value = row.get(field)
        if isinstance(value, str) and value.strip() and not value.lstrip().startswith(("{", "[")):
            return shorten(one_line(value), width=100, placeholder="...")
    return {"pending": "not dispatched", "prepared": "prepared but not dispatched",
            "outcome_unknown": "no durable receipt"}.get(row["status"], "see the attempt receipt")


def _contains_text(value, message):
    if isinstance(value, dict):
        value = list(value.values())
    if isinstance(value, list):
        return any(_contains_text(item, message) for item in value)
    return value == message


def _response_message(row):
    """Only quote text from a response, never a local fallback or shortened summary."""
    if row["status"] != "received_error":
        message = row.get("reason")
        return message if message and _contains_text(row.get("raw_response"), message) else None
    if "provider_error_message" in row:
        return row["provider_error_message"]
    # Older projections predate the separate provider error fields.
    fields = reported_error_fields(row["effective_request"]["provider"], row.get("raw_response"), {})
    return fields["provider_error_message"]


def _retained_skips(proposed, issues):
    """A campaign group can include both proposed and previously admitted cells."""
    def key(item):
        return encode({k: v for k, v in item.items() if k != "count"})

    shown = {key(item): item["count"] for item in proposed}
    retained = []
    for item in issues:
        if item["status"] in UNAVAILABLE:
            count = item["count"] - shown.get(key(item), 0)
            if count > 0:
                retained.append(dict(item, count=count))
    return groups_by_cause(retained)


def _result_summary(data, directory, detail, warning, rejections=(), failures=None):
    result = data["results"]
    counts = result["counts"]
    rows = [("Cells", ", ".join(f"{n} {_status(s, n)}" for s, n in counts.items())),
            ("This command", _calls(result["calls"]))]
    if n := result.get("unverified_attempted"):
        rows.append(("Unverified", f"{n} {'cell' if n == 1 else 'cells'} attempted in this campaign"))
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
    groups = data["groups_by_cause"]
    retained = []
    if data["command"] == "run":
        # If saving failed, show the rest of the preflight groups instead of a broken link.
        if not detail:
            for status in ("unsupported", "unverified", "skipped"):
                omitted = [g for g in groups if g["status"] == status][GROUP_LIMIT:]
                attention.extend(_condition_row(g) for g in omitted)
        retained = _retained_skips(data["unavailable"], result["issues"])
        label = "Campaign" if counts.get("unsupported") else "Retained"
        attention.extend(_condition_rows(retained, label=label, truncate=bool(detail)))
    else:
        attention.extend(_condition_rows(groups, truncate=bool(detail)))
    attention.extend(_condition_row(item) for item in rejections[:GROUP_LIMIT])
    if len(rejections) > GROUP_LIMIT:
        attention.append(("Check", f"{len(rejections) - GROUP_LIMIT} more rejection groups in results.jsonl."))
    if failures is None:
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
    if result.get("rejected_controls") or any("unsupported in campaign attempt " in (g["reason"] or "")
                                               for g in result["issues"]):
        attention.append(("Next", "Use resume --retry-unsupported to retry rejected controls and matching skipped cells."))
    if warning:
        attention.append(("Warning", warning))
    files = [("Directory", display_path(directory)),
             ("Records", "results.jsonl, attempts.jsonl, journal.sqlite")]
    if detail:
        if groups or retained:
            files.append(("Details", f"all groups: {display_path(detail)}"))
        else:
            files.append(("Details", detail.name))
    title = "Run" if data["command"] == "run" else "Resume"
    summary(f"{title} | {data['study_id']}", rows, attention, files)


class CampaignReport:
    """Observe the same locked campaign as the scheduler and projections."""

    def __init__(self, as_json):
        self.as_json = as_json
        self.calls = 0
        self.unverified_attempted = 0
        self.rejected_controls = 0
        self.stops = []
        self.issues = {}
        self.rejections = {}
        self.terminal_failures = {}

    def _start(self, data):
        self.data = data
        pricing = data["pricing"]
        changed_cap = pricing.get("previous_cap_usd", pricing["cap_usd"]) != pricing["cap_usd"]
        if not self.as_json and (data["eligible_calls"] or any(data.get("replacements", {}).values())
                                 or data.get("unavailable") or pricing["later_resume"] or changed_cap):
            _plan_summary(data)
            print(flush=True)

    def plan(self, plan, view):
        self._start(proposal_report("run", plan, view))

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
        if row.get("capability") == "unverified" and row.get("dispatch_order") is not None:
            self.unverified_attempted += 1
        if row["status"] != "answered":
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
            elif status in {"received_error", "refused", "filtered"} and (row.get("error_message") or row.get("reason")):
                diagnostic = {"received_error": "Provider returned an error", "refused": "Provider refused the request",
                              "filtered": "Provider filtered the response"}[status]
            fields = dict(code=row.get("error_code"), parameter=error.get("param") if isinstance(error, dict) else None,
                          terminal=row.get("error_class") == "terminal")
            issue = group_issue(self.issues, request, language, status, reason, report_reason=diagnostic, **fields)
            if self.as_json:
                return
            if "condition" not in issue:
                group_issue(self.terminal_failures, request, language, status, reason, **fields)
            elif status in {"received_error", "refused", "filtered"}:
                # Distinct replies can have the same shortened reason in the report.
                replies = self.rejections.setdefault(_response_message(row), {})
                group_issue(replies, request, language, status, reason, **fields)

    def complete(self, directory, revision, counts, balance):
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

    def show(self):
        if self.as_json:
            print(json_text(self.data))
        else:
            if self.calls:
                print()
            rejections = [dict(item, provider_message=message) for message, groups in self.rejections.items()
                          for item in groups.values() if "condition" in item]
            _result_summary(self.data, self.directory, self.detail, self.warning, rejections,
                            list(self.terminal_failures.values()))


def run(args, transport, dispatch):
    report = CampaignReport(args.json)
    if args.command == "resume":
        _, counts = resume(args.campaign, transport, report.recovery, resend=args.resend_unknown,
                           retry_unsupported=args.retry_unsupported, dispatch=dispatch, on_stop=report.stopped,
                           on_cost=report.costs, observer=report)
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
