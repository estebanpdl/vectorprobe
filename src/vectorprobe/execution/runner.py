"""Schedule admitted provider calls under one campaign lock."""

from collections import Counter, defaultdict, deque
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
import json
import random
import sqlite3
import time

from . import attempts, rate_limits
from .adapter import capture
from ..auth.commands import required_credentials
from .campaign import admit, compare, locate, pin_legacy_prices, read_campaign, verify_cell
from .forecasts import freeze
from .forecast_accuracy import publish_accuracy, record_stops
from .journal import DRAFT_JOURNAL, connect, enable_wal, timestamp, upgrade, writer_lock
from .results import project
from ..configuration.schema import StudyError
from ..accounting.spend import CapStop, balance, outstanding


class Clock:
    now = staticmethod(time.time)
    monotonic = staticmethod(time.monotonic)
    sleep = staticmethod(time.sleep)
    jitter = staticmethod(random.uniform)


def no_fault(point):
    pass


def _record_call(directory, attempt_id, transport, wire, clock, fault, handoff, journal_filename="journal.sqlite"):
    try:
        started, start = clock.now(), clock.monotonic()
    except BaseException as exc:
        handoff.set_exception(exc)
        raise
    handoff.set_result(started)
    observed = capture(wire, transport)
    received, latency = clock.now(), clock.monotonic() - start
    fault("before_receipt_commit")
    # Keep the captured observation through writer contention. Reopen the local
    # transaction on BUSY (including BUSY_SNAPSHOT) without replaying transport.
    while True:
        try:
            with connect(directory, filename=journal_filename) as db:
                attempts.receive(db, attempt_id, observed, received, latency, started)
            break
        except sqlite3.OperationalError as exc:
            if getattr(exc, "sqlite_errorcode", 0) & 0xFF != sqlite3.SQLITE_BUSY:
                raise
            time.sleep(0.05)
    fault("after_receipt")


def _timing(progress, event, *values):
    # Only the interactive queue opts in. All calculations run on its consumer.
    if getattr(progress, "timing", False):
        progress.put_nowait(("timing", event, *values))


class Scheduler:
    def __init__(self, db, directory, campaign, transport, clock, fault, dispatch, on_stop, credentials,
                 *, journal_filename="journal.sqlite", on_finish=None, forecast_id=None):
        self.db, self.campaign, self.transport = db, campaign, transport
        self.directory = directory
        self.clock, self.fault = clock, fault
        self.policy = campaign.manifest["policy"]
        self.budget = self.policy["budget"]
        self.mode = campaign.manifest["transport_mode"]
        self.dispatch, self.on_stop = dispatch, on_stop
        self.credentials = credentials
        self.journal_filename = journal_filename
        if journal_filename != DRAFT_JOURNAL and forecast_id is None:
            raise StudyError("Dispatch requires a frozen forecast")
        self.forecast_id = forecast_id
        self.on_finish = on_finish
        self.maximum = self.policy["operations"]["max_in_flight"]
        self.active = Counter()
        self.running = {}
        self.starts = defaultdict(deque)
        self.started = clock.now()
        rows = db.execute("""SELECT job_id, coalesce(transport_started_at, dispatched_at) AS start
                             FROM attempts WHERE coalesce(transport_started_at, dispatched_at) > ?
                             ORDER BY start""", (self.started - 60,))
        for row in rows:
            self.starts[campaign.jobs[row["job_id"]].provider].append(row["start"])
        self.cooldowns = dict(db.execute("SELECT provider, until_time FROM cooldowns"))
        self.route_limits = {r["route"]: r for r in db.execute("SELECT * FROM route_limits")}
        self.paused_routes = set()

    def check_route(self, job, now):
        key = rate_limits.route_key(job.cell.request)
        if key in self.paused_routes:
            return False
        row = self.route_limits.get(key)
        if row and row["paused_until"] > now:
            self.paused_routes.add(key)
            if self.on_stop:
                route = job.cell.request.get("route") or job.cell.request["model"]
                self.on_stop(job.id, f"Route paused | {job.provider}/{route} | consecutive rate limits | "
                                     f"resume at or after {timestamp(row['paused_until'])}")
            return False
        return True

    def due(self, work, now):
        job = self.campaign.jobs[work.job_id]
        limit = self.policy["providers"][job.provider]
        starts = self.starts[job.provider]
        while starts and starts[0] <= now - 60:
            starts.popleft()
        route = self.route_limits.get(rate_limits.route_key(job.cell.request))
        due = max(work.due, self.cooldowns.get(job.provider, 0), route["retry_at"] if route else 0)
        if len(starts) >= limit["requests_per_minute"]:
            due = max(due, starts[-limit["requests_per_minute"]] + 60)
        return due

    def start(self, pool, work, queued):
        job = self.campaign.jobs[work.job_id]
        attempt_id = attempts.prepare(self.db, job, work, self.clock.now(), self.budget,
                                      self.campaign.revision, self.mode)
        self.fault("after_prepared")
        marker = attempts.latest(self.db, job.id)
        wire = json.loads(marker["wire"])
        if marker["active_revision"] != job.active_revision or wire != job.cell.request["wire"]:
            raise StudyError("Prepared attempt differs from the saved request")
        transport = self.transport
        if self.mode == "direct":
            from ..providers.campaign_transport import direct_transport
            policy = job.cell.request.get("request_timeout")
            if policy is None:
                saved = self.db.execute("SELECT manifest FROM revisions WHERE revision=?", (job.active_revision,)).fetchone()
                seconds = json.loads(saved[0])["policy"]["operations"]["request_timeout_seconds"]
            else:
                seconds = policy["seconds"]
            transport = direct_transport(job.cell.request, seconds,
                                         self.dispatch, credential=self.credentials[job.provider])
        now = self.clock.now()
        attempts.mark_dispatched(self.db, attempt_id, now, max(0, self.clock.monotonic() - queued),
                                 forecast_id=self.forecast_id)
        self.fault("after_dispatch_marker")
        handoff = Future()
        future = pool.submit(_record_call, self.directory, attempt_id, transport, wire, self.clock, self.fault,
                             handoff, self.journal_filename)
        started = handoff.result()
        self.starts[job.provider].append(started)
        self.running[future] = (job, work)
        self.active[job.provider] += 1
        return started

    def collect(self, future, pending, progress):
        job, work = self.running.pop(future)
        self.active[job.provider] -= 1
        future.result()
        attempt = attempts.latest(self.db, job.id)
        status = attempts.finish(self.db, job, attempt, self.clock.jitter, self.mode,
                                 self.campaign.rejections,
                                 study_id=self.campaign.manifest["study_id"] if self.journal_filename == "journal.sqlite" else None)
        if self.on_finish:
            self.on_finish(job, status)
        key = rate_limits.route_key(job.cell.request)
        row = self.db.execute("SELECT * FROM route_limits WHERE route=?", (key,)).fetchone()
        if row:
            self.route_limits[key] = row
            self.check_route(job, self.clock.now())
        cooldown = self.db.execute("SELECT until_time FROM cooldowns WHERE provider=?", (job.provider,)).fetchone()
        if cooldown:
            self.cooldowns[job.provider] = cooldown[0]
        retry = None
        if work.resend_of is None:
            retry = attempts.eligible(self.db, job)
            if retry is not None:
                pending.append((retry, self.clock.monotonic()))

        if progress is not None:
            cost = self.db.execute("SELECT cost_usd FROM exposures WHERE attempt_id=? AND state='settled'",
                                   (attempt["attempt_id"],)).fetchone()
            _timing(progress, "observed", job.id, attempt["observed_at"], attempt["latency_seconds"],
                    retry.due if retry else None, self.cooldowns.get(job.provider),
                    (row["retry_at"], row["paused_until"]) if row else None)
            progress.put_nowait(("update", status, cost[0] if cost else None, retry is not None))

    def run(self, work_items, *, progress=None):
        # Only dispatch uses the retry window.
        if progress is not None:
            progress.put_nowait(("start", len(work_items), balance(self.db).settled))
            _timing(progress, "begin", self.started)
        deadline = self.clock.monotonic() + self.policy["operations"]["retry_window_seconds"]
        pending = deque((item, self.clock.monotonic()) for item in work_items)
        with ThreadPoolExecutor(max_workers=self.maximum) as pool:
            while pending or self.running:
                earliest = None
                blocked = []
                for _ in range(len(pending)):
                    if len(self.running) >= self.maximum:
                        break
                    work, queued = pending.popleft()
                    job = self.campaign.jobs[work.job_id]
                    if work.reason == "initial" and self.campaign.rejections.reason(job.cell):
                        if progress is not None:
                            _timing(progress, "removed", job.id, False)
                            progress.put_nowait(("held",))
                        continue
                    limit = self.policy["providers"][job.provider]["max_in_flight"]
                    now = self.clock.now()
                    if not self.check_route(job, now):
                        _timing(progress, "removed", job.id, True)
                        continue
                    due = self.due(work, now)
                    delay = max(0.0, due - now)
                    route = self.route_limits.get(rate_limits.route_key(job.cell.request))
                    route_wait = max(0, route["retry_at"] - now) if route else 0
                    if route_wait > rate_limits.MAX_WAIT_SECONDS:
                        _timing(progress, "removed", job.id, True)
                        continue
                    if ((work.reason != "initial" or self.cooldowns.get(job.provider, 0) > now or route_wait)
                            and self.clock.monotonic() + delay > deadline):
                        _timing(progress, "removed", job.id, True)
                        continue  # The saved attempt and its earliest retry survive this invocation.
                    if self.active[job.provider] >= limit or delay > 0:
                        pending.append((work, queued))
                        if self.active[job.provider] < limit:
                            earliest = delay if earliest is None else min(earliest, delay)
                        continue
                    try:
                        started = self.start(pool, work, queued)
                    except CapStop as exc:
                        blocked.append((work, queued, str(exc)))
                    else:
                        _timing(progress, "launched", job.id, started)
                if self.running:
                    pending.extend((work, queued) for work, queued, _ in blocked)
                    done, _ = wait(self.running, return_when=FIRST_COMPLETED, timeout=earliest)
                    for future in done:
                        self.collect(future, pending, progress)
                elif earliest is not None:
                    pending.extend((work, queued) for work, queued, _ in blocked)
                    self.clock.sleep(earliest)
                else:
                    record_stops(self.db, self.forecast_id, [work.job_id for work, _, _ in blocked])
                    for work, _, reason in blocked:
                        _timing(progress, "removed", work.job_id, True)
                        if self.on_stop:
                            self.on_stop(work.job_id, reason)


def _work(db, campaign, ids, *, resend=False, retry_unsupported=False):
    selected = []
    for job_id in ids:
        job = campaign.jobs[job_id]
        work = attempts.eligible(db, job, resend=resend)
        if work and work.prepared_id:
            # The intent and reservation are already durable, even for a forced replacement.
            selected.append(work)
        elif campaign.rejections.reason(job.cell):
            if retry_unsupported:
                selected.append(attempts.Work(job_id, "attempt_unsupported"))
        elif retry_unsupported and job_id in campaign.rejections.failed:
            selected.append(attempts.Work(job_id, "retry_unsupported",
                                          resend_of=campaign.rejections.failed[job_id]))
        elif work:
            selected.append(work)
    return selected


def _verify_work(campaign, selected):
    for work in selected:
        verify_cell(campaign.jobs[work.job_id].cell, active=True)


def _publish_results(db, directory, campaign, fault, on_balance, observer):
    if on_balance:
        on_balance(campaign.manifest["transport_mode"], balance(db))
    counts = project(db, directory, campaign, fault)
    accuracy = publish_accuracy(db, directory, campaign)
    if observer:
        observer.complete(directory, campaign.revision, counts, balance(db), accuracy=accuracy)
    return counts


def publish(plan, transport, preflight, *, clock=None, fault=no_fault, dispatch=None, on_stop=None,
            on_balance=None, observer=None):
    clock = clock or Clock()
    directory = plan.study.output / plan.run_id
    with writer_lock(directory), connect(directory, create=True) as db:
        campaign = read_campaign(db, plan.run_id)
        view = compare(plan, campaign, db)
        preflight(plan, view)
        credentials = {}
        if view.transport == "direct":
            credentials = required_credentials(c.request["provider"] for c in view.additions
                                               if view.dispatchable(c))
        enable_wal(db)
        upgrade(db, view.transport)
        admit(db, plan, campaign, view, clock.now(), fault)
        campaign = read_campaign(db, plan.run_id)
        attempts.recover(db, campaign, clock.now(), clock.jitter, study_id=campaign.manifest["study_id"])
        work = _work(db, campaign, (c.admission.job_id for c in view.additions))
        _verify_work(campaign, work)
        forecast = freeze(db, campaign, "run", work, clock, fault)
        if observer:
            view.balance, view.rejections = forecast.balance, campaign.rejections
            observer.forecast(forecast)
        scheduler = Scheduler(db, directory, campaign, transport, clock, fault, dispatch, on_stop, credentials,
                              on_finish=observer.finished if observer else None,
                              forecast_id=forecast.forecast_id)
        scheduler.run(work, progress=getattr(observer, "progress", None))
        return _publish_results(db, directory, campaign, fault, on_balance, observer)


def resume(locator, transport, preflight, *, resend=False, retry_unsupported=False, clock=None, fault=no_fault,
           dispatch=None, on_stop=None, on_cost=None, on_balance=None, observer=None):
    clock = clock or Clock()
    directory, expected_run = locate(locator)
    with writer_lock(directory, existing=True), connect(directory) as db:
        campaign = read_campaign(db, expected_run)
        if campaign.revision == 0:
            raise StudyError("No admitted revision. Run the study to finish initial admission.")
        enable_wal(db)
        upgrade(db, campaign.manifest["transport_mode"])
        campaign = pin_legacy_prices(db, campaign)
        attempts.recover(db, campaign, clock.now(), clock.jitter, study_id=campaign.manifest["study_id"])
        candidates = _work(db, campaign, campaign.jobs, resend=True, retry_unsupported=retry_unsupported)
        uncertain = Counter(w.reason for w in candidates if w.resend_of is not None)
        preflight(campaign, uncertain, resend, outstanding(db))
        work = [w for w in candidates if w.resend_of is None or resend or w.reason == "retry_unsupported"]
        _verify_work(campaign, work)
        credentials = {}
        if campaign.manifest["transport_mode"] == "direct":
            credentials = required_credentials(campaign.jobs[item.job_id].provider for item in work)
        forecast = freeze(db, campaign, "resume", work, clock, fault, resend=resend, retry_unsupported=retry_unsupported)
        if observer:
            observer.forecast(forecast)
        if on_cost:
            on_cost(forecast.items, campaign.manifest["policy"]["budget"], forecast.balance)
        scheduler = Scheduler(db, directory, campaign, transport, clock, fault, dispatch, on_stop, credentials,
                              on_finish=observer.finished if observer else None,
                              forecast_id=forecast.forecast_id)
        scheduler.run(work, progress=getattr(observer, "progress", None))
        counts = _publish_results(db, directory, campaign, fault, on_balance, observer)
        return directory / "results.jsonl", counts
