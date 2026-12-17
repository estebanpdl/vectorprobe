"""Terminal formatting and the non-overlapping setup and dispatch displays."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from decimal import Decimal
from math import ceil, isfinite
import json
import os
from queue import SimpleQueue
import sys

from rich import box
from rich.cells import cell_len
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


def print_rejections(out, table):
    """Keep each rejected field and its JSON value on one line in plain output."""
    if not out.is_terminal:
        for column in table.columns:
            column.min_width = max(map(cell_len, column.cells), default=0)
    out.print(table, soft_wrap=not out.is_terminal)


def provider_quote(value):
    """Keep provider values valid JSON when one_line sanitizes the surrounding text."""
    quoted = json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))
    return "".join(char if char.isprintable() else json.dumps(char)[1:-1] for char in quoted)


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


def duration_label(seconds):
    if seconds is None:
        return "—"
    minutes, seconds = divmod(ceil(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}h {minutes:02}m {seconds:02}s"
    return f"{minutes}m {seconds:02}s" if minutes else f"{seconds}s"


class _TimingQueue(SimpleQueue):
    timing = True


class DispatchProgress:
    """Render ordered progress events on a single stream."""

    def __init__(self):
        self.live = interactive(sys.stdout) and interactive(sys.stderr)
        self.spinner = self.bar = self.eta = None
        self.stream = sys.stderr if self.live else sys.stdout

    def setup(self, message):
        if self.live:
            if self.spinner is None:
                self.spinner = console(self.stream).status(message)
                self.spinner.start()
            else:
                self.spinner.update(message)

    def stop_setup(self):
        if self.spinner:
            spinner, self.spinner = self.spinner, None
            spinner.stop()

    def attach(self, prediction):
        from .execution.remaining import Remaining

        self.eta = Remaining(prediction)

    def timing(self, event, *values):
        getattr(self.eta, event)(*values)
        if self.bar is not None:
            self.bar.postfix[1] = duration_label(self.eta.seconds)

    def start(self, total, settled):
        self.stop_setup()
        self.done = self.answered = self.failed = self.refused = self.decile = 0
        self.total = total
        self.spent = Decimal(settled)
        if self.live and total:
            # tqdm inspects the environment on import. Keep it out of all offline previews and pipes.
            from tqdm import tqdm

            # A long-lived process can change the setting after tqdm's first import.
            interval = float(os.environ.get("TQDM_MININTERVAL", "0.1"))
            if interval < 0 or not isfinite(interval):
                raise ValueError("Invalid progress refresh interval")
            width = console(self.stream).width
            remaining = duration_label(self.eta.seconds if self.eta else None)
            timing = " [{elapsed} • ETA {postfix[1]}]" if width >= 74 else ""
            if width >= 100:
                timing = " [{elapsed} • ETA {postfix[1]}, {rate_fmt}]"
            fmt = "Calls {percentage:3.0f}%|{bar}| {n_fmt}/{total_fmt}" + timing + "  {postfix[0]}"
            if width < 55:
                fmt = "{n_fmt}/{total_fmt} |{bar}| {postfix[0]}"
            self.bar = tqdm(total=total, file=self.stream, unit="call", ncols=width, disable=False,
                            bar_format=fmt, postfix=[self._counts(), remaining], mininterval=interval, miniters=1)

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
            print(f"Calls {self.done}/{self.total} ({percentage}%)  {self._counts()}",
                  file=self.stream, flush=True)

    def close(self):
        self.stop_setup()
        if self.bar is not None:
            bar, self.bar = self.bar, None
            bar.close()


def warn_display(message):
    # A broken stderr must not replace an execution or publication error.
    with suppress(Exception):
        print(f"Warning: {message}", file=sys.stderr, flush=True)


class ProgressSession:
    """Own the renderer from preflight until after the campaign writer has finished."""

    def __init__(self):
        self.renderer = self.pool = self.worker = self.events = None
        self.failed = False

    def _disable(self):
        if not self.failed:
            self.failed = True
            warn_display("Progress display disabled after a terminal error.")

    def setup(self, message):
        if self.failed:
            return
        try:
            if self.renderer is None:
                self.renderer = DispatchProgress()
            self.renderer.setup(message)
        except Exception:
            self._disable()

    def preflight(self, show):
        try:
            if self.renderer:
                self.renderer.stop_setup()
            show()
        except Exception:
            self._disable()

    def begin(self, duration=None):
        if self.failed:
            return None
        try:
            timed = duration is not None and duration.schedule is not None and self.renderer.live
            self.events = _TimingQueue() if timed else SimpleQueue()
            if timed:
                self.events.put_nowait(("attach", duration))
            self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="progress")
            self.worker = self.pool.submit(self._render)
            return self.events
        except Exception:
            self._disable()
            return None

    def _render(self):
        try:
            while (event := self.events.get()) is not None:
                # Keep draining the queue after a failure so a long run cannot retain every event.
                if self.failed:
                    continue
                name, *args = event
                try:
                    getattr(self.renderer, name)(*args)
                except Exception:
                    self._disable()
                    self._close()
        finally:
            self._close()

    def _close(self):
        if self.renderer is not None:
            try:
                self.renderer.close()
            except Exception:
                self._disable()
            self.renderer = None

    def finish(self):
        # Wait only outside the writer lock. A worker interrupt must reach the CLI.
        if self.worker is None:
            self._close()
        try:
            if self.pool is not None:
                with self.pool:
                    if self.worker is not None:
                        self.events.put_nowait(None)
                        self.worker.result()
        except Exception:
            self._disable()
