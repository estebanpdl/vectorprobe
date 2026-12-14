"""Summarize blueprint work and publish private, reproducible previews."""

from collections import Counter
from hashlib import sha256
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from textwrap import shorten

from ..accounting.pricing import money, total_usd, usd
from ..auth import protection
from ..cli_output import display_path, json_text, one_line, progress, summary
from ..configuration.schema import StudyError
from ..execution.journal import DRAFT_JOURNAL, writer_lock
from .jobs import _read, _write
from .review_workbook import WORKBOOK


def _preview(root, name, payload, *, identity=None, messages=None):
    """A changed template or proposal must never replace a file under review."""
    data = (json_text(payload) + "\n").encode("utf-8")
    key = identity or sha256(data).hexdigest()
    directory = root / "blueprint-previews" / key[:16]
    files = {name + ".summary.json": data}
    if messages is not None:
        files["preview.txt"] = messages.encode("utf-8")
    with writer_lock(directory):
        for filename, body in files.items():
            path = directory / filename
            if protection.inspect_path(path) is not None:
                if _read(path) != body:
                    raise StudyError(f"Preview differs from {path}. Move the existing file and preview again")
                continue
            with TemporaryDirectory(dir=directory, prefix=".preview-") as staging:
                staged = Path(staging) / filename
                _write(staged, body)
                staged.rename(path)
        protection.sync_directory(directory)
    return directory


def status_text(value):
    return value.replace("_", " ").replace("url", "URL")


def _pages(entries):
    # Repeated recipe entries share both a capture and a drafting call.
    return {e["named_url"]: e["outcome"] for e in entries}


def _counts(pages):
    captured = sum(v == "captured" for v in pages.values())
    return f"{len(pages)} total, {captured} captured, {len(pages) - captured} failed"


def _failures(pages):
    return [("Failed", f"{url or '(empty URL)'} - {status_text(status)}")
            for url, status in pages.items() if status != "captured"]


def show_recipe(recipe, preview):
    folder = _preview(recipe.path.parent, "recipe", preview)
    languages = dict.fromkeys(tag for source in recipe.sources for tag in source.languages)
    rows = [("Pages", f"{len(set(recipe.urls))} distinct, {len(recipe.urls)} entries"),
            ("Languages", ", ".join(languages)),
            ("Template", preview["draft_template"]["template_version"])]
    summary(f"Blueprint preview | {recipe.job}", rows,
            [("Next", "Check the URLs and scope before using --capture-only.")],
            [("Details", display_path(folder / "recipe.summary.json"))])


def show_pages(recipe, result, *, saved):
    pages = _pages(result["entries"])
    rows = [("Pages", _counts(pages))]
    files = [("Job", display_path(recipe.directory / "job.json")),
             ("Receipts", display_path(recipe.directory / "receipts"))]
    if "draft_inputs" in result:
        folder = _preview(recipe.path.parent, "template", result)
        rows.append(("Message pairs", len(result["draft_inputs"])))
        files.append(("Messages", display_path(folder / "template.summary.json")))
    attention = _failures(pages)
    if attention:
        attention.append(("Next", "Check the receipts. Use a new job name to retry capture."))
    elif not saved:
        attention.append(("Next", "Use --saved-snapshots to verify these pages offline."))
    title = "Blueprint replay" if saved else "Blueprint capture"
    summary(f"{title} | {recipe.job}", rows, attention, files)


def _sources(scope):
    return {e["snapshot_id"]: e["named_url"] for e in scope["entries"] if e["outcome"] == "captured"}


def _messages(preview, sources):
    lines = ["Blueprint draft messages", f"Job SHA-256 {preview['job_sha256']}"]
    for index, item in enumerate(preview["messages"], 1):
        lines.extend(("", f"Page {index}   {sources[item['snapshot_id']]}"))
        for message in item["messages"]:
            lines.extend(("", message["role"].upper(), "", message["content"]))
    return "\n".join(lines) + "\n"


def show_proposal(proposal, *, interactive=False, file=None):
    scope = proposal.scope
    pages = _pages(scope["entries"])
    sources = _sources(scope)
    preview = proposal.preview()
    folder = _preview(Path(scope["study_directory"]), "preview", preview, identity=proposal.identity,
                      messages=_messages(preview, sources))
    terms = {sources[t["snapshot_id"]]: t for t in scope["inputs"]}
    urls = []
    for url, outcome in pages.items():
        if url in terms:
            term = terms[url]
            urls.append(("Captured", f"{url} ({term['source_characters']} characters, {', '.join(term['languages'])})"))
        else:
            urls.append(("Failed", f"{url or '(empty URL)'} ({status_text(outcome)})"))
    fallback = "unresolved" if scope["provider"] == "openrouter" else "direct"
    routes = dict.fromkeys(term["route"] or fallback for term in terms.values())
    settings = [("Model", f"{scope['provider']}/{scope['model']}"),
                ("Route", ", ".join(routes) or "no calls"),
                ("Calls", f"{scope['planned_calls']} planned, limit {scope['max_calls']}"),
                ("Estimate", "USD " + (scope["expected_usd"] or "unknown")),
                ("Worst case", "USD " + (scope["upper_usd"] or "unknown")),
                ("Spend cap", "uncapped" if scope["max_usd"] is None else "USD " + scope["max_usd"]),
                ("Job SHA-256", proposal.identity[:16])]
    attention = [("Blocked", issue) for issue in proposal.issues]
    limits = dict.fromkeys(reason for term in terms.values() for reason in term["pricing_limits"])
    attention.extend(("Warning", reason) for reason in limits if reason not in proposal.issues)
    if not proposal.issues and terms:
        action = "before typing yes." if interactive else "before using --approve."
        attention.append(("Next", f"Review the full messages {action}"))
    summary(f"Blueprint draft review | {scope['capture_job']}", [("Pages", _counts(pages))], urls, settings,
            attention, [("Messages", display_path(folder / "preview.txt")),
                        ("Details", display_path(folder / "preview.summary.json"))], file=file)


def call_progress(proposal):
    sources = _sources(proposal.scope)
    terms = proposal.scope["inputs"]
    calls = {t["job_id"]: (i, sources[t["snapshot_id"]]) for i, t in enumerate(terms, 1)}

    def report(job_id, status, saved):
        index, url = calls[job_id]
        progress("Call", index, len(calls), ("saved " if saved else "") + status_text(status), url)

    return report


def show_result(proposal, result, approval):
    outcomes = result["outcomes"]
    counts = Counter(o["status"] for o in outcomes)
    calls = ", ".join(f"{n} {status_text(status)}" for status, n in sorted(counts.items()))
    costs = [money(o.get("cost_usd")) for o in outcomes if o["status"] != "pending"]
    total = usd(total_usd(c for c in costs if c is not None))
    unknown = costs.count(None)
    rows = [("Candidates", result["candidates"]), ("Calls", calls or "0"),
            ("Known cost", f"USD {total}" + (f", {unknown} unknown" if unknown else ""))]
    scope = proposal.scope
    sources = _sources(scope)
    attention = _failures(_pages(scope["entries"]))
    for outcome in outcomes:
        if outcome["status"] in {"accepted", "empty"}:
            continue
        reason = (outcome.get("reason") or "").strip()
        if reason.startswith(("{", "[")):
            reason = "see the provider receipt in the journal"
        else:
            reason = shorten(one_line(reason), width=110, placeholder="...")
        url = sources[outcome["snapshot_id"]]
        status = status_text(outcome["status"])
        attention.append(("Call", f"{url} - {status}" + (f" ({reason})" if reason else "")))
    if result["candidates"]:
        attention.append(("Next", "Review the questions and save the selected rows under a new name."))
    directory = Path(result["directory"])
    names = [Path(result["draft_csv"]).name, Path(result["manifest"]).name]
    if (directory / WORKBOOK).is_file():
        names.insert(1, WORKBOOK)
    else:
        attention.append(("Workbook", "Review exceeds Excel limits. Use the complete CSV and manifest."))
    files = [("Review", display_path(directory)),
             ("Files", ", ".join(names)),
             ("Journal", display_path(proposal.directory / DRAFT_JOURNAL)),
             ("Approval", display_path(approval))]
    if outcomes:
        print(file=sys.stderr)
    summary(f"Blueprint draft | {scope['capture_job']}", rows, attention, files)
