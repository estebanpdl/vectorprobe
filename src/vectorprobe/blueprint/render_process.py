"""Bound the browser process lifetime while the parent owns every network request."""

import multiprocessing
import time

from .transport import FetchError


class _Resources:
    def __init__(self, pipe, limits):
        self.pipe = pipe
        self.limits = limits

    def get(self, url, scope, budget):
        self.pipe.send(("get", url))
        kind, data = self.pipe.recv()
        if kind == "failed":
            raise FetchError(*data)
        return data

    def remaining(self, budget):
        seconds = budget - time.monotonic()
        if seconds <= 0:
            raise FetchError("timeout", "browser visit timed out")
        return seconds


def _worker(pipe, main, limits, seconds):
    # A busy page can prevent Playwright from servicing a timeout or a close call.
    # The parent owns the absolute deadline and can stop this process in either case.
    from .browser import render_document
    try:
        html = render_document(_Resources(pipe, limits), main, (), time.monotonic() + seconds)
        pipe.send(("rendered", html))
    except ImportError:
        pipe.send(("failed", ("browser_unavailable", "Playwright is unavailable")))
    except FetchError as exc:
        pipe.send(("failed", (exc.outcome, str(exc))))
    except Exception as exc:
        pipe.send(("failed", ("browser_error", f"browser worker failed ({type(exc).__name__})")))
    finally:
        pipe.close()


def _serve(pipe, client, scope, budget, visit):
    while pipe.poll(client.remaining(budget)):
        kind, data = pipe.recv()
        if kind == "rendered" and isinstance(data, bytes):
            if len(data) > client.limits.max_bytes:
                raise FetchError("size_limit", "rendered document exceeds the byte limit")
            return data
        if kind == "failed":
            raise FetchError(*data)
        if kind != "get" or not isinstance(data, str):
            raise FetchError("browser_error", "unexpected browser worker response")
        if len(visit.resources) >= client.limits.max_subresources:
            raise FetchError("resource_limit", "browser subresource limit reached")
        row = dict(url=data)
        visit.resources.append(row)
        try:
            response = client.get(data, scope, budget)
        except FetchError as exc:
            row.update(outcome=exc.outcome, history=exc.history)
            pipe.send(("failed", (exc.outcome, str(exc), exc.history)))
        else:
            row.update(outcome="received", history=response.history)
            pipe.send(("received", response))
    raise FetchError("timeout", "browser visit exceeded its deadline")


def render(client, scope, budget, visit):
    ctx = multiprocessing.get_context("spawn")
    parent, child = ctx.Pipe()
    process = ctx.Process(target=_worker, args=(child, visit.main, client.limits, client.remaining(budget)),
                          daemon=True)
    try:
        process.start()
        child.close()
        return _serve(parent, client, scope, budget, visit)
    except FetchError as exc:
        exc.history = visit.main.history + exc.history
        exc.resources = visit.resources
        raise
    except (EOFError, OSError) as exc:
        raise FetchError("browser_error", "browser worker stopped before returning the page",
                         visit.main.history) from exc
    finally:
        child.close()
        parent.close()
        if process.pid is not None:
            if process.is_alive():
                process.terminate()
            process.join(1)
            if process.is_alive():
                process.kill()
                process.join(1)
            if not process.is_alive():
                process.close()
