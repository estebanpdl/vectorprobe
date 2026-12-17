"""Project dispatch time offline. No scheduler calls, sleeps or journal writes."""

from collections import Counter, defaultdict, deque
from dataclasses import dataclass, field, replace
from heapq import heappop, heappush
from random import Random
from statistics import fmean

from .rate_limits import MAX_WAIT_SECONDS


@dataclass(frozen=True)
class Stage:
    seconds: float | None
    repeat: float = 0
    wait: float | None = None


@dataclass(frozen=True)
class Call:
    job_id: str
    provider: str
    route: str
    setup: str
    limit: int
    ordinal: int = 1
    due: float = 0
    reason: str = "initial"
    blocked: bool = False


@dataclass
class Traffic:
    starts: dict = field(default_factory=dict)
    cooldowns: dict = field(default_factory=dict)
    routes: dict = field(default_factory=dict)
    ordinals: dict = field(default_factory=dict)


@dataclass
class Schedule:
    operations: dict
    providers: dict
    traffic: Traffic
    calls: list
    profiles: dict
    origin: float

    def estimate(self, now=None, running=None):
        """Average deterministic retry scenarios, each with its own queue and slot occupancy."""
        now = self.origin if now is None else now
        uncertain = any(0 < stage.repeat < 1 for profile in self.profiles.values() for stage in profile.values())
        draws = 32 if uncertain and any(c.ordinal < c.limit for c in self.calls) else 1
        rng = Random(0)
        offsets = [rng.random() for _ in self.calls]
        samples = [self._project(now, running or {}, offsets, i / draws) for i in range(draws)]
        gaps = Counter()
        for *_, missing in samples:
            gaps.update(missing)
        measures = [sample[:-1] for sample in samples]
        elapsed, request, idle, count, retries = (round(fmean(column), 4) for column in zip(*measures))
        timed = count > 0 or not self.calls
        deferred = {key: n / draws for key, n in sorted(gaps.items()) if key != "timing"}
        status = "complete" if not gaps else "partial" if timed or deferred else "unavailable"
        return dict(version=1, status=status, calls=len(self.calls), scenarios=draws,
                    seconds=elapsed if status == "complete" else None,
                    scheduled_attempts=count, scheduled_seconds=elapsed if timed else None,
                    request_seconds=request if timed else None, scheduler_wait_seconds=idle if timed else None,
                    expected_retries=retries, deferred=deferred, missing_timing=gaps["timing"] / draws)

    def _project(self, now, running, offsets, quantile):
        deadline = self.origin + self.operations["retry_window_seconds"]
        limit = self.operations["max_in_flight"]
        starts = {p: deque(times) for p, times in self.traffic.starts.items()}
        gaps, queues, active = Counter(), defaultdict(list), defaultdict(list)
        slots = []
        latest = now
        request = idle = 0.0
        count = retries = 0
        sequence = len(self.calls)

        def enqueue(call, order, sample, ready):
            cooldown = self.traffic.cooldowns.get(call.provider, 0)
            route, pause = self.traffic.routes.get(call.route, (0, 0))
            if call.blocked:
                gaps["cap"] += 1
            elif pause is None or pause > ready:
                gaps["route_pause"] += 1
            elif route - ready > MAX_WAIT_SECONDS:
                gaps["route_wait"] += 1
            else:
                due = max(ready, call.due, cooldown, route)
                windowed = call.reason != "initial" or max(cooldown, route) > ready
                heappush(queues[call.provider], (due, order, call, sample, windowed))

        def measured(call):
            stage = self.profiles.get(call.setup, {}).get(call.ordinal)
            if stage is None or stage.seconds is None:
                gaps["timing"] += 1
                return None
            return stage

        def occupy(call, stage, sample, start):
            nonlocal request, latest, sequence, count, retries
            count += 1
            retries += call.reason == "retry"
            finish = max(now, start + stage.seconds)
            request += finish - max(now, start)
            latest = max(latest, finish)
            heappush(slots, finish)
            heappush(active[call.provider], finish)
            if call.ordinal < call.limit and sample < stage.repeat:
                if stage.wait is None:
                    gaps["timing"] += 1
                    return
                retry = replace(call, ordinal=call.ordinal + 1, due=finish + stage.wait, reason="retry")
                enqueue(retry, sequence, sample / stage.repeat, finish)
                sequence += 1

        for order, call in enumerate(self.calls):
            sample = (offsets[order] + quantile) % 1
            if call.job_id in running:
                if stage := measured(call):
                    occupy(call, stage, sample, running[call.job_id])
            else:
                enqueue(call, order, sample, now)

        # Only the earliest eligible request for each provider competes for the
        # next global slot. A waiting retry never holds a transport slot.
        cursor = now
        while queues:
            if len(slots) >= limit:
                cursor = max(cursor, heappop(slots))
            candidates = []
            for provider, queue in queues.items():
                rule = self.providers[provider]
                rpm = rule["requests_per_minute"]
                recent = starts.setdefault(provider, deque())
                while recent and recent[0] <= cursor - 60:
                    recent.popleft()
                due, order = queue[0][:2]
                if len(recent) >= rpm:
                    due = max(due, recent[-rpm] + 60)
                if len(active[provider]) >= rule["max_in_flight"]:
                    due = max(due, active[provider][0])
                candidates.append((max(cursor, due), order, provider))
            begin, _, provider = min(candidates)
            _, _, call, sample, windowed = heappop(queues[provider])
            if not queues[provider]:
                del queues[provider]
            if windowed and begin > deadline:
                gaps["retry_window"] += 1
                continue
            stage = measured(call)
            if stage is None:
                continue
            if len(active[provider]) >= self.providers[provider]["max_in_flight"]:
                heappop(active[provider])
            starts[provider].append(begin)
            cursor = begin
            idle += max(0, begin - latest)
            occupy(call, stage, sample, begin)
        return latest - now, request, idle, count, retries, gaps
