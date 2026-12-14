"""Plain terminal summaries and the JSON representation used by the CLI."""

import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

from .auth import protection
from .configuration.schema import StudyError


def json_text(value) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2)


def save_summary(path: Path, report: dict) -> None:
    """Publish the latest report atomically without replacing inputs or following links."""
    if protection.inspect_path(path.parent) is None:
        protection.ensure_home(path.parent)
    if protection.inspect_path(path) is not None:
        with os.fdopen(protection.open_private(path), "rb") as source:
            try:
                prior = json.load(source)
            except (ValueError, RecursionError):
                prior = None
        if not isinstance(prior, dict) or any(prior.get(k) != report[k] for k in ("command", "run_id", "version")):
            raise StudyError(f"Existing file is not a matching summary: {path}")
    with TemporaryDirectory(dir=path.parent, prefix=".summary-") as staging:
        staged = Path(staging) / path.name
        with os.fdopen(protection.open_private(staged, create=True, writable=True), "wb") as target:
            target.write((json_text(report) + "\n").encode("utf-8"))
            target.flush()
            os.fsync(target.fileno())
        staged.replace(path)
        protection.sync_directory(path.parent)


def display_path(path: Path) -> str:
    """Keep paths usable from the invoking directory."""
    return str(path.relative_to(Path.cwd()) if path.is_relative_to(Path.cwd()) else path)


def one_line(value) -> str:
    """Keep source and provider text from adding lines or control sequences."""
    return "".join(c if c.isprintable() else ascii(c)[1:-1] for c in str(value))


def balance_rows(current):
    rows = [("Settled", "USD " + current["settled_usd"])]
    if current["known_subtotal_usd"] != current["settled_usd"]:
        rows.append(("Known subtotal", "USD " + current["known_subtotal_usd"]))
    reserved = current["outstanding_bounded_usd"]
    unknown = current["outstanding_unbounded"]
    if reserved != "0" or unknown:
        rows.append(("Outstanding", f"USD {reserved} bounded, {unknown} unbounded"))
    return rows


def summary(title: str, *sections, file=None) -> None:
    """Each nonempty section is a sequence of label/value pairs."""
    width = max((len(label) for section in sections for label, _ in section), default=0)
    lines = [one_line(title)]
    for section in sections:
        if section:
            lines.append("")
            lines.extend(f"  {label:<{width}}  {one_line(value)}" for label, value in section)
    print("\n".join(lines), file=file, flush=True)


def progress(unit: str, index: int, total: int | None, status: str, subject: str) -> None:
    count = f"{index:>3}" if total is None else f"{index}/{total}"
    try:
        print(f"  {unit} {count}  {one_line(status):<12}  {one_line(subject)}", file=sys.stderr, flush=True)
    except (OSError, ValueError):
        # A closed progress pipe must not interrupt work after dispatch.
        pass
