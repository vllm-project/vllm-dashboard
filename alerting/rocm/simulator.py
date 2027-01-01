"""A pure simulator of the ROCm path for tests and replays: timelines of jobs,
passes, starts, waits and gate jobs fed to the real engine (`engine.step`
with `RocmRules`) every 2 minutes, with the store's load windows, keeping the
actions it produced. No I/O: logs are given as lines."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from itertools import count

from alerting.rocm import config, logscan, render, signatures
from alerting.rocm.config import Config, Params
from alerting.rocm.engine import step
from alerting.rocm.model import (
    Action,
    AttemptSource,
    BuildState,
    DayMessageRow,
    Edit,
    EngineState,
    GateStats,
    JobAttempt,
    JobEvents,
    JobStart,
    JobState,
    LogRead,
    Mention,
    Observations,
    PassCheck,
    PoolAgents,
    Post,
    ReadStatus,
    Reply,
    RetryRule,
    SourceHealth,
    StateDelta,
    ThreadStatus,
    WaitingJob,
    WaitingScan,
)
from alerting.rocm.rules import RocmRules

UTC = timezone.utc
END = "🚨 Error: The command exited with status {}"
PLAIN = ("~~~ Running commands", "--- Test log", "FAILED tests/test_x.py::test_y - AssertionError")
_ids = count(1)


def uuid() -> str:
    return f"00000000-0000-4000-8000-{next(_ids):012d}"


def at(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


def job(
    finished: datetime,
    *,
    group: str = ":amd: (MI300) LoRA",
    queue: str = "amd_mi300_1",
    branch: str = "main",
    build: int | None = None,
    pr: int | None = None,
    exit_status: int | None = 1,
    signal: str | None = None,
    seconds: float | None = 600,
    retried: bool = False,
    retry_type: str | None = None,
    step_key: str | None = None,
    node: str | None = "node-01",
    state: JobState = JobState.FAILED,
    rules: tuple[RetryRule, ...] | None = None,
    job_uuid: str | None = None,
    runnable: datetime | None = None,
    pipeline: str = "ci",
) -> JobAttempt:
    started = None if seconds is None else finished - timedelta(seconds=seconds)
    return JobAttempt(
        job_uuid=job_uuid or uuid(),
        pipeline=pipeline,
        build_number=build if build is not None else 100000 + next(_ids),
        branch=branch,
        queue=queue,
        label=group,
        step_key=step_key or group.lower().replace(" ", "-")[:40],
        state=state,
        source=AttemptSource.GRAPHQL,
        exit_status=exit_status,
        signal_reason=signal,
        created_at=(started or finished) - timedelta(minutes=5),
        runnable_at=runnable or (started or finished) - timedelta(minutes=1),
        started_at=started,
        finished_at=finished,
        retried=retried,
        retry_type=retry_type,
        retry_rules=rules if rules is not None else (),
        pull_request=pr,
        node=node,
    )


def gate(finished: datetime, **kw: object) -> JobAttempt:
    kw.setdefault("group", ":docker: Ensure ROCm stack + runtime")
    kw.setdefault("queue", "amd-cpu")
    kw.setdefault("step_key", "refresh-rocm-base-amd")
    kw.setdefault("seconds", 120)
    return job(finished, **kw)  # type: ignore[arg-type]


def passed(of: JobAttempt, finished: datetime, *, retry_of: bool = False, build: int | None = None, branch: str | None = None) -> JobAttempt:
    return replace(
        of,
        job_uuid=uuid(),
        build_number=build if build is not None else of.build_number,
        branch=branch if branch is not None else of.branch,
        state=JobState.PASSED,
        exit_status=0,
        signal_reason=None,
        started_at=finished - timedelta(minutes=5),
        finished_at=finished,
        retried=False,
        retry_type=None,
        retry_source=of.job_uuid if retry_of else None,
        source=AttemptSource.OTEL,
    )


def pr_branch(n: int) -> str:
    return f"author-{n:02d}:topic"


@dataclass
class Waiter:
    job: WaitingJob
    until: datetime


@dataclass
class World:
    """Feeds timelines to the engine every 2 minutes from `now`."""

    now: datetime
    params: Params = field(default_factory=Params)
    live: bool = True
    cfg: Config = field(default_factory=Config)
    state: EngineState = field(default_factory=EngineState)
    attempts: list[JobAttempt] = field(default_factory=list)
    passes: list[JobAttempt] = field(default_factory=list)
    starts: list[JobStart] = field(default_factory=list)
    logs: dict[str, tuple[str, ...]] = field(default_factory=dict)
    events: dict[str, tuple[str, ...]] = field(default_factory=dict)
    waiting: list[Waiter] = field(default_factory=list)
    gate_jobs: list[JobAttempt] = field(default_factory=list)
    agents: list[PoolAgents] = field(default_factory=list)
    gate_stats: tuple[GateStats, ...] = ()
    unreadable: set[str] = field(default_factory=set)
    # When an attempt reaches the reads, if later than its finish (Fivetran
    # lag): job uuid -> time.
    arrivals: dict[str, datetime] = field(default_factory=dict)
    # Answer the pass checks, the gate log and the build states the rules ask
    # for, as the handler's follow-up phase does.
    followups: bool = False
    # Builds whose pass check fails to load on every try.
    failing_checks: set[int] = field(default_factory=set)
    # Builds that finished or were canceled: build number -> time.
    builds_done: dict[int, datetime] = field(default_factory=dict)
    # Queues whose waiting scan fails, or is deferred for the point budget
    # (required unless perf-eval, as in `sources.gather`).
    failed_scans: set[str] = field(default_factory=set)
    deferred_scans: set[str] = field(default_factory=set)
    # Read the logs still pending on every tick, as the follow-up phase
    # does (else a log is read once, when its attempt arrives).
    reread: bool = False
    bad: bool = False
    actions: list[tuple[datetime, Action]] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.rules = RocmRules(self.params)
        self._fed = self.now - timedelta(minutes=2)

    def add(self, *attempts: JobAttempt, log: Sequence[str] | None = None) -> None:
        for a in attempts:
            self.attempts.append(a)
            if log is not None:
                self.logs[a.job_uuid] = tuple(log)

    def wait(self, job: WaitingJob, until: datetime) -> None:
        self.waiting.append(Waiter(job, until))

    def run(self, until: datetime) -> None:
        while self.now <= until:
            self.tick()
            self.now += timedelta(minutes=2)

    def tick(self) -> None:
        now, since = self.now, self._fed
        new = [
            a
            for a in self.attempts
            if a.finished_at and since < self.arrivals.get(a.job_uuid, a.finished_at) <= now
        ]
        logs = []
        pending = [
            row.attempt
            for row in self.state.attempts
            if self.reread and row.read_status is ReadStatus.PENDING and row.job_uuid not in {a.job_uuid for a in new}
        ]
        for a in [*new, *pending]:
            if a.started_at is None or not a.failed or a.signal_reason == "PROCESS_RUN_ERROR":
                continue
            if a.job_uuid in self.unreadable:
                logs.append(LogRead(a.job_uuid, a.build_number, False, error="503"))
                continue
            lines = self.logs.get(a.job_uuid, PLAIN + (END.format(a.exit_status),))
            logs.append(LogRead(a.job_uuid, a.build_number, True, logscan.scan(["\n".join(lines).encode() + b"\n"], keep=signatures.KEEP_PATTERNS)))
        events = [JobEvents(a.job_uuid, self.events[a.job_uuid]) for a in new if a.job_uuid in self.events]
        scans = []
        health = [SourceHealth("otel", not self.bad, True, newest_at=now, error="down" if self.bad else None)]
        for q in sorted({w.job.queue for w in self.waiting} | {"amd-cpu"}):
            required = not config.is_perf_queue(q)
            if q in self.failed_scans:
                health.append(SourceHealth(f"waiting:{q}", False, required, error="SourceError: 502"))
                continue
            if q in self.deferred_scans:
                error = "GraphQL budget: 1900 of 2000 points spent this evaluation"
                health.append(SourceHealth(f"waiting:{q}", not required, required, deferred=True, error=error))
                continue
            jobs = tuple(w.job for w in self.waiting if w.job.queue == q and w.job.runnable_at and w.job.runnable_at <= now < w.until)
            scans.append(WaitingScan(q, now, jobs, True))
        obs = Observations(
            now=now,
            attempts=tuple(new),
            enrichments=tuple(new),
            passes=tuple(p for p in self.passes if p.finished_at and since < p.finished_at <= now),
            starts=tuple(s for s in self.starts if since < s.started_at <= now),
            gate_jobs=tuple(self._gate_view(now)),
            waiting=tuple(scans),
            agents=tuple(self.agents),
            logs=tuple(logs),
            events=tuple(events),
            gate_stats=self.gate_stats,
            health=tuple(health),
            otel_through=now,
        )
        state = self._load()
        if self.followups:
            obs = self._follow_up(state, obs)
        result = step(state, obs, self.cfg, self.rules, live=self.live)
        self._commit(result.delta)
        self.actions += [(now, a) for a in result.actions]
        self._fed = now

    def _as_of(self, a: JobAttempt, now: datetime) -> JobAttempt | None:
        """An attempt as Buildkite shows it at `now`: running until it
        finishes, absent before it starts, and not retried before it ends."""
        if a.finished_at is not None and a.finished_at <= now:
            return a
        if a.started_at is not None and a.started_at <= now:
            return replace(
                a, state=JobState.RUNNING, finished_at=None, exit_status=None, retried=False, retry_type=None
            )
        if a.created_at is not None and a.created_at <= now:
            return replace(
                a,
                state=JobState.WAITING,
                started_at=None,
                finished_at=None,
                exit_status=None,
                retried=False,
                retry_type=None,
            )
        return None

    def _follow_up(self, state: EngineState, obs: Observations) -> Observations:
        hints = self.rules.hints(state, obs, self.cfg)
        checks = []
        health = list(obs.health)
        for request in hints.pass_checks:
            name = f"pass_check:{request.build_number}"
            if request.build_number in self.failing_checks:
                health.append(SourceHealth(name, False, request.required, error="SourceError: GraphQL returned no build"))
                continue
            health.append(SourceHealth(name, True, request.required))
            jobs = [
                shown
                for a in (*self.attempts, *self.passes)
                if a.build_number == request.build_number and a.step_key in request.step_keys
                and (shown := self._as_of(a, obs.now)) is not None
            ]
            checks.append(PassCheck(request.build_number, request.step_keys, tuple(jobs)))
        gate_log = None
        wanted = hints.gate_log
        if wanted is not None and wanted.job_uuid in self.logs:
            lines = self.logs[wanted.job_uuid]
            gate_log = LogRead(
                wanted.job_uuid,
                wanted.build_number,
                True,
                logscan.scan(["\n".join(lines).encode() + b"\n"], keep=()),
            )
        builds = tuple(
            BuildState(number, "CANCELED", self.builds_done[number])
            for number in hints.builds
            if number in self.builds_done and self.builds_done[number] <= obs.now
        )
        return replace(obs, pass_checks=tuple(checks), gate_log=gate_log, build_states=builds, health=tuple(health))

    def _gate_view(self, now: datetime) -> Iterable[JobAttempt]:
        for g in self.gate_jobs:
            if g.created_at is not None and g.created_at > now:
                continue
            started = g.started_at if g.started_at and g.started_at <= now else None
            finished = g.finished_at if g.finished_at and g.finished_at <= now else None
            state = g.state if finished else (JobState.RUNNING if started else JobState.WAITING)
            yield replace(g, started_at=started, finished_at=finished, state=state)

    def _load(self) -> EngineState:
        now, s = self.now, self.state
        since, hist = now - self.cfg.lookback, now - self.cfg.history
        return EngineState(
            state=s.state,
            attempts=tuple(r for r in s.attempts if r.attempt.finished_at and r.attempt.finished_at >= since),
            group_results=tuple(r for r in s.group_results if r.at >= since),
            threads=tuple(
                t for t in s.threads if t.status is ThreadStatus.OPEN or (t.resolved_at and t.resolved_at >= now - self.cfg.thread_history)
            ),
            episodes=tuple(e for e in s.episodes if e.status == "open" or (e.ended_at and e.ended_at >= hist)),
            days=tuple(d for d in s.days if d.day >= (now - timedelta(days=1)).date()),
        )

    def _commit(self, d: StateDelta) -> None:
        def merge(old: Iterable[object], new: Iterable[object], key: object) -> tuple:  # type: ignore[type-arg]
            out = {key(x): x for x in old}  # type: ignore[operator]
            out.update({key(x): x for x in new})  # type: ignore[operator]
            return tuple(out.values())

        s = self.state
        self.state = EngineState(
            state=d.state,
            attempts=merge(s.attempts, d.attempts, lambda r: r.job_uuid),
            group_results=merge(s.group_results, d.group_results, lambda g: (g.grp, g.build_number, g.result)),
            threads=merge(s.threads, d.threads, lambda t: t.thread_uid),
            episodes=merge(s.episodes, d.episodes, lambda e: e.episode_uid),
            days=merge(s.days, d.days, lambda x: x.day),
        )

    # -- views -------------------------------------------------------------

    def slack(self, *, days: bool = False, edits: bool = False) -> list[tuple[str, str, str, str, str | None, str]]:
        """(time, post|reply|update, thread key, flags, tier, title)."""
        out = []
        for t, a in self.actions:
            if not days and ":day:" in a.delivery_id:
                continue
            if isinstance(a, Edit) and not edits:
                continue
            kind = "post" if isinstance(a, Post) else "reply" if isinstance(a, Reply) else "update"
            flags = ("B" if isinstance(a, Reply) and a.broadcast else "") + ("@" if a.message.mention is Mention.GROUP else "")
            key = a.delivery_id.split(":", 1)[1].rsplit("#", 2)[0] if ":day:" not in a.delivery_id else "day"
            out.append((t.strftime("%m-%d %H:%M"), kind, key, flags, a.message.tier.value if a.message.tier else None, a.message.title))
        return out

    def pages(self) -> list[tuple[str, str]]:
        return [(t, key) for t, kind, key, flags, tier, title in self.slack() if "@" in flags]

    def day_lines(self) -> list[str]:
        """Every day line as it reads in Slack (`render.plain`)."""
        return [render.plain(line) for d in sorted(self.state.days, key=lambda d: d.day) for line in d.lines]

    def day_mrkdwn(self) -> list[str]:
        """Every day line as the mrkdwn Slack gets."""
        return [render.line(line) for d in sorted(self.state.days, key=lambda d: d.day) for line in d.lines]

    def thread(self, key: str) -> list[object]:
        return [t for t in self.state.threads if t.thread_key == key]


def scan_job(queue: str, runnable: datetime, *, build: int = 1, branch: str = "main", label: str = "job", pipeline: str = "ci") -> WaitingJob:
    return WaitingJob(uuid(), pipeline, queue, "scheduled", build, branch, None, label, runnable - timedelta(minutes=1), runnable)


def day_row(world: World) -> DayMessageRow | None:
    return next(iter(world.state.days), None)

