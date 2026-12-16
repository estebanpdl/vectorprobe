"""Render final campaign outcomes and settled charges from the locked projections."""

from collections import Counter, defaultdict
from decimal import Decimal
import json
import os
import re
import shlex
from time import monotonic

from rich.text import Text

from .accounting.pricing import total_usd
from .cli_output import display_path, one_line
from .evidence.provider_errors import reported_error_fields
from .planning.conditions import UNAVAILABLE, condition_label
from .terminal_costs import balance_notes
from .terminal_display import amount, console, count, line, rows, totals_table
from .terminal_plan import GROUP_LIMIT, _condition_row, _condition_rows, _retained_skips, settings


def _provider_quote(message):
    """Escape non-printing characters before one_line can introduce non-JSON escapes."""
    quoted = json.dumps(message, ensure_ascii=False)
    return "".join(char if char.isprintable() else json.dumps(char)[1:-1] for char in quoted)


def _response_message(row):
    """Keep the exact provider response separate from the local diagnostic."""
    if "provider_error_message" in row:
        return row["provider_error_message"]
    # Older projections predate the separate provider error fields.
    fields = reported_error_fields(row["effective_request"]["provider"], row.get("raw_response"), {})
    return fields["provider_error_message"]


def _resume_command(directory):
    path = display_path(directory)
    if os.name != "nt":
        path = shlex.quote(path)
    elif re.search(r"[^a-zA-Z0-9_./:\\-]", path):
        path = "'" + path.replace("'", "''") + "'"
    return "vectorprobe resume " + path


def _error_cause(row, issue, reason):
    status = row["status"]
    if status == "outcome_unknown":
        return "unknown outcome"
    if status != "received_error":
        return status.replace("_", " ") + " — " + reason
    http = row.get("http_status")
    labels = {429: "rate limit", 503: "service unavailable", 529: "overloaded"}
    if http in labels:
        return f"{http} ({labels[http]})"
    if row.get("grpc_status"):
        return "gRPC " + str(row["grpc_status"])
    label = f"HTTP {http}" if http and http >= 400 else "provider error"
    if issue.get("cause_axis"):
        label += " " + condition_label(issue["condition"], issue["cause_axis"])
    if message := _response_message(row):
        return f"{label} (provider said: {_provider_quote(message)})"
    return label


def _result_cells(values, spent):
    numbers = [values[key] for key in ("answered", "rejected", "errors", "refused")]
    return [f"{n:,}" for n in (sum(numbers), *numbers)] + [amount(spent)]


class CampaignResults:
    """Count each final dispatched cell once, and include charges for every attempt."""

    def __init__(self, started=None):
        self.started = monotonic() if started is None else started
        self.providers = defaultdict(Counter)
        self.charges = defaultdict(Decimal)
        self.rejections = defaultdict(list)
        self.errors = Counter()
        self.searched = set()

    def load(self, directory, diagnostics):
        """Stream the committed files in their shared cell order after saving the summary."""
        with (directory / "results.jsonl").open(encoding="utf-8") as results, \
                (directory / "attempts.jsonl").open(encoding="utf-8") as attempts:
            for line in results:
                row = json.loads(line)
                for _ in range(row["attempt_count"]):
                    attempt = json.loads(next(attempts))
                    if attempt["job_id"] != row["job_id"]:
                        raise ValueError("Attempt does not match the projected cell")
                    self.charge(row["provider"], attempt)
                self.record(row, *diagnostics.get(row["job_id"], ()))
            if next(attempts, None) is not None:
                raise ValueError("Unexpected attempts after the final cell")

    def charge(self, provider, attempt):
        if attempt["exposure"] == "settled" and attempt["cost_usd"] is not None:
            self.charges[provider] = total_usd((self.charges[provider], Decimal(attempt["cost_usd"])))

    def record(self, row, control=None, issue=None, reason=None):
        status = row["status"]
        if status in UNAVAILABLE or status in {"pending", "prepared", "unsent"}:
            return
        request = row["effective_request"]
        provider, model = request["provider"], request["model"]
        if request["web_search"]:
            self.searched.add((provider, model))
        counts = self.providers[provider]
        if status == "answered":
            counts["answered"] += 1
        elif status in {"refused", "filtered"}:
            counts["refused"] += 1
        elif control:
            counts["rejected"] += 1
            condition = issue["condition"]
            key = provider, model, control, condition["reasoning"], _response_message(row)
            self.rejections[key].append(dict(control=control, condition=dict(
                reasoning=condition["reasoning"], web_search=condition["search"] == "on",
                location=condition["location"])))
        else:
            counts["errors"] += 1
            self.errors[provider, _error_cause(row, issue, reason)] += 1

    def table(self, out, result):
        totals = Counter()
        for counts in self.providers.values():
            totals.update(counts)
        paid = result["balance"]["settled_usd"]
        table = totals_table(["provider", "calls", "answered", "rejected", "errors", "refused", "USD"],
                             ["total", *_result_cells(totals, paid)], compact=out.width < 82)
        for provider in dict.fromkeys([*self.providers, *self.charges]):
            table.add_row(one_line(provider), *_result_cells(self.providers[provider], self.charges[provider]))
        line(out)
        line(out, " Results by provider", style="bold")
        out.print(table)

    def show(self, data, directory, detail, warning):
        out = console()
        result = data["results"]
        minutes, seconds = divmod(int(monotonic() - self.started), 60)
        title = data["command"].capitalize()
        line(out, f" {title} · {data['study_id']} · finished in {minutes:02}:{seconds:02}", style="bold")
        self.table(out, result)
        sent = sum(sum(c.values()) for c in self.providers.values())
        if result["calls"] != sent or data["command"] == "resume":
            line(out, f" This command   {count(result['calls'], 'call')}")
        if self.rejections:
            line(out)
            line(out, " Rejected settings", style="bold red")
            for (provider, model, _, _, message), records in self.rejections.items():
                quote = _provider_quote(message) if message else "No provider message"
                label = settings(records, show_search_off=(provider, model) in self.searched)
                text = f"   {provider}/{model}   {label}   {len(records):,}   {quote}"
                out.print(Text(one_line(text)), no_wrap=True, overflow="ellipsis", soft_wrap=not out.is_terminal)
        command = _resume_command(directory)
        if self.errors:
            causes = ", ".join(f"{n:,} {provider} {cause}" for (provider, cause), n in self.errors.most_common())
            line(out)
            total = f"{sum(self.errors.values()):,} — " if len(self.errors) > 1 else ""
            line(out, f" Errors   {total}{causes}", style="red")
            out.print(Text("          Resume eligible work with " + one_line(command)), soft_wrap=True)
        notes = _campaign_notes(data, detail, command, command_shown=bool(self.errors))
        if warning:
            notes.append(("Warning", warning))
        rows(out, notes)
        line(out)
        files = ["results.jsonl", "attempts.jsonl", "journal.sqlite"]
        if detail:
            files.append(detail.name)
        line(out, f" Files  {display_path(directory)}  ({', '.join(files)})", style="dim")


def _campaign_notes(data, detail, command, *, command_shown):
    result = data["results"]
    counts = result["counts"]
    attention = balance_notes(result["balance"])
    stops = Counter(entry["reason"] for entry in result["stops"])
    for reason, n in stops.most_common(5):
        if reason.startswith("Route paused |"):
            attention.append(("Route paused", reason.partition("|")[2].strip()))
        else:
            attention.append(("Cap stop", f"{count(n, 'call')} - {reason}"))
    if len(stops) > 5:
        attention.append(("Stops", f"{len(stops) - 5} more reasons in the report."))
    groups = data["groups_by_cause"]
    if data["command"] == "run":
        if not detail:
            for status in ("unsupported", "unverified", "skipped"):
                omitted = [g for g in groups if g["status"] == status][GROUP_LIMIT:]
                attention.extend(_condition_row(g) for g in omitted)
        retained = _retained_skips(data["unavailable"], result["issues"])
        label = "Campaign" if counts.get("unsupported") else "Retained"
        attention.extend(_condition_rows(retained, label=label, truncate=bool(detail)))
    else:
        attention.extend(_condition_rows(groups, truncate=bool(detail)))
    if n := counts.get("outcome_unknown"):
        attention.append(("Check", f"{count(n, 'unknown outcome')} — inspect attempts.jsonl before considering "
                          "--resend-unknown. A resend can duplicate work."))
    pending = [f"{counts[s]:,} {s}" for s in ("pending", "prepared", "unsent") if counts.get(s)]
    if pending:
        attention.append(("Not sent", ", ".join(pending) + f". Check limits before using {command}"))
    if result["rejected_controls"] or any("unsupported in campaign attempt " in (g["reason"] or "")
                                         for g in result["issues"]):
        retry = "Add --retry-unsupported to the resume command." if command_shown else command + " --retry-unsupported"
        attention.append(("Retry settings", retry))
    return attention
