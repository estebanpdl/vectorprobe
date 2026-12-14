"""Plain terminal summaries and the JSON representation used by the CLI."""

import json
from pathlib import Path
import sys


def json_text(value) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2)


def display_path(path: Path) -> str:
    """Keep paths usable from the invoking directory."""
    return str(path.relative_to(Path.cwd()) if path.is_relative_to(Path.cwd()) else path)


def one_line(value) -> str:
    """Keep source and provider text from adding lines or control sequences."""
    return "".join(c if c.isprintable() else ascii(c)[1:-1] for c in str(value))


def summary(title: str, *sections, file=None) -> None:
    """Each nonempty section is a sequence of label/value pairs."""
    width = max((len(label) for section in sections for label, _ in section), default=0)
    lines = [one_line(title)]
    for section in sections:
        if section:
            lines.append("")
            lines.extend(f"  {label:<{width}}  {one_line(value)}" for label, value in section)
    print("\n".join(lines), file=file, flush=True)


def progress(unit: str, index: int, total: int, status: str, subject: str) -> None:
    print(f"  {unit} {index}/{total}  {one_line(status):<12}  {one_line(subject)}",
          file=sys.stderr, flush=True)
