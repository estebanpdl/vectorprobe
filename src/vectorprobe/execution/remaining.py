"""Display-side state for the remaining duration. Consumes immutable event values only."""

from collections import defaultdict
from dataclasses import replace
from math import isfinite
from statistics import fmean

from .duration_schedule import Stage, Traffic


class Remaining:
    def __init__(self, prediction):
        plan = prediction.schedule
        traffic = plan.traffic
        self.traffic = Traffic({p: list(starts) for p, starts in traffic.starts.items()},
                               dict(traffic.cooldowns), dict(traffic.routes))
        self.plan = replace(plan, traffic=self.traffic, profiles={k: dict(v) for k, v in plan.profiles.items()})
        self.pending = {c.job_id: c for c in plan.calls}
        self.running = {}
        self.samples = defaultdict(list)
        self.cold = set()
        self.now = plan.origin
        self.seconds = prediction.report["seconds"]
        self.deferred = False
        self.last = None

    def begin(self, now):
        # The dispatch retry window opens after the preview has been printed.
        self.plan.origin = self.now = now

    def launched(self, job_id, start):
        call = self.pending[job_id]
        self.running[job_id] = start
        self.traffic.starts.setdefault(call.provider, []).append(start)
        self.now = max(self.now, start)

    def observed(self, job_id, now, latency, retry_at, cooldown, route):
        self.now = max(self.now, now)
        self.running.pop(job_id)
        call = self.pending.pop(job_id)
        if cooldown is not None:
            self.traffic.cooldowns[call.provider] = cooldown
        if route is not None:
            self.traffic.routes[call.route] = route
        profile = self.plan.profiles.setdefault(call.setup, {})
        stage = profile.get(call.ordinal, Stage(None))
        key = (call.setup, call.ordinal)
        if latency is not None and isfinite(latency) and latency >= 0:
            self.samples[key].append(latency)
            if stage.seconds is None:
                self.cold.add(key)
            if key in self.cold:
                profile[call.ordinal] = replace(stage, seconds=fmean(self.samples[key]))
        if retry_at is not None:
            next_call = replace(call, ordinal=call.ordinal + 1, reason="retry", due=retry_at)
            self.pending[job_id] = next_call
            # An unexpected retry can use the just-measured latency until
            # the display has its own observation at that ordinal.
            following = profile.get(next_call.ordinal, Stage(None))
            if following.seconds is None and self.samples[key]:
                self.cold.add((call.setup, next_call.ordinal))
                profile[next_call.ordinal] = replace(following, seconds=fmean(self.samples[key]))
        self._refresh(force=retry_at is not None or route is not None or cooldown is not None)

    def removed(self, job_id, deferred):
        self.pending.pop(job_id, None)
        self.deferred |= deferred
        self._refresh(force=True)

    def _refresh(self, *, force):
        if self.deferred:
            self.seconds = None
        elif not self.pending:
            self.seconds = 0
        elif force or self.last is None or self.now - self.last >= 0.2:
            self.last = self.now
            self.plan.calls = list(self.pending.values())
            self.seconds = self.plan.estimate(self.now, self.running)["seconds"]
