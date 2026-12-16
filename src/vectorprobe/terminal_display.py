"""Terminal formatting and the non-overlapping setup and dispatch displays."""

from contextlib import suppress
from decimal import Decimal
import os
import sys

from rich import box
from rich.console import Console
from rich.table import Table
from rich.text import Text

from .accounting.pricing import total_usd
from .cli_output import one_line


def interactive(stream):
    try:
        return stream.isatty() and "NO_COLOR" not in os.environ and os.getenv("TERM") != "dumb"
    except (AttributeError, ValueError, OSError):
        return False


def console(stream=None):
    stream = sys.stdout if stream is None else stream
    live = interactive(stream)
    # Windows pipe encodings can lack the symbols and even the study's own alphabet.
    if (stream is sys.__stdout__ or stream is sys.__stderr__) and not live and hasattr(stream, "reconfigure"):
        with suppress(ValueError, OSError):
            stream.reconfigure(encoding="utf-8")
    return Console(file=stream, force_terminal=live, color_system="auto" if live else None,
                   width=None if live else 120, markup=False, highlight=False, emoji=False)


def line(out, text="", *, style=""):
    out.print(Text(one_line(text), style=style), soft_wrap=not out.is_terminal)


def rows(out, items):
    if items:
        line(out)
        width = max(len(key) for key, _ in items)
        for key, value in items:
            out.print(Text(f"  {key:<{width}}  {one_line(value)}"),
                      soft_wrap=not out.is_terminal or "vectorprobe resume " in str(value))


def amount(value):
    return f"{Decimal(value):,.2f}"


def count(n, unit):
    plural = "queries" if unit == "query" else unit + "s"
    return f"{n:,} {unit if n == 1 else plural}"


def totals_table(headers, totals, *, compact=False):
    table = Table(box=box.SIMPLE, show_edge=False, show_footer=True, footer_style="bold",
                  padding=(0, 1), pad_edge=False, collapse_padding=compact)
    for index, (header, total) in enumerate(zip(headers, totals, strict=True)):
        table.add_column(header, footer=total, justify="right" if index else "left",
                         header_style="yellow" if header == "unpriced" else "",
                         style="dim" if not index else "", overflow="fold")
    return table


class DispatchProgress:
    """Keep live output off pipes. A closed progress stream cannot cancel a dispatch."""

    def __init__(self):
        self.live = interactive(sys.stdout) and interactive(sys.stderr)
        self.spinner = self.bar = None
        self.stream = sys.stderr if self.live else sys.stdout

    def setup(self, message):
        if self.live:
            with suppress(OSError, ValueError):
                if self.spinner is None:
                    self.spinner = console(self.stream).status(message)
                    self.spinner.start()
                else:
                    self.spinner.update(message)

    def stop_setup(self):
        if self.spinner:
            with suppress(OSError, ValueError):
                self.spinner.stop()
            self.spinner = None

    def start(self, total, settled):
        self.stop_setup()
        self.done = self.answered = self.failed = self.refused = self.decile = 0
        self.total = total
        self.spent = Decimal(settled)
        if self.live and total:
            # tqdm inspects the environment on import. Keep it out of all offline previews and pipes.
            from tqdm import tqdm

            width = console(self.stream).width
            timing = " [{elapsed}<{remaining}]" if width >= 74 else ""
            if width >= 92:
                timing = " [{elapsed}<{remaining}, {rate_fmt}]"
            fmt = "Calls {percentage:3.0f}%|{bar}| {n_fmt}/{total_fmt}" + timing + "  {postfix[0]}"
            if width < 55:
                fmt = "{n_fmt}/{total_fmt} |{bar}| {postfix[0]}"
            with suppress(OSError, ValueError):
                self.bar = tqdm(total=total, file=self.stream, unit="call", ncols=width, disable=False,
                                bar_format=fmt, postfix=[self._counts()], mininterval=0.1, miniters=1)

    def _counts(self):
        return f"✓ {self.answered}  ✗ {self.failed}  ⚠ {self.refused}  USD {amount(self.spent)}"

    def update(self, status, cost, retry):
        self.done += 1
        self.total += int(retry)
        if status == "answered":
            self.answered += 1
        elif status in {"refused", "filtered"}:
            self.refused += 1
        else:
            self.failed += 1
        self.spent = total_usd((self.spent, Decimal(cost or 0)))
        with suppress(OSError, ValueError):
            if self.bar is not None:
                self.bar.total = self.total
                self.bar.postfix[0] = self._counts()
                self.bar.update()
            elif not self.live:
                self._checkpoint()

    def held(self):
        self.total -= 1
        if self.bar is not None:
            self.bar.total = self.total
        elif not self.live and self.done:
            self._checkpoint()

    def _checkpoint(self):
        percentage = self.done * 100 // self.total
        if percentage // 10 > self.decile:
            self.decile = percentage // 10
            with suppress(OSError, ValueError):
                print(f"Calls {self.done}/{self.total} ({percentage}%)  {self._counts()}",
                      file=self.stream, flush=True)

    def close(self):
        self.stop_setup()
        if self.bar is not None:
            with suppress(OSError, ValueError):
                self.bar.close()
            self.bar = None
