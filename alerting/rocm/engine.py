"""One ROCm evaluation as pure functions; the rules plug in as a `RuleSet`.

    state = store.load(now)
    plan = plan_reads(state, now, cfg)                  # first-phase reads
    obs = sources.gather(plan, budget=...)
    hints = rules.hints(state, obs, cfg)                # what the rules want read
    obs = sources.follow_up(plan_followups(state, obs, cfg, hints), obs)
    result = step(state, obs, cfg, rules, live=...)     # delta and actions
    store.commit(result.delta, render.intents(result.actions, ...))

`step` merges what was read into the attempts ledger, advances cursors and
the monitor's own health, decides whether the evaluation is good, and asks
the rules for their outcome: `monitor` on every evaluation, `evaluate` only
on a good one, so nothing but the monitor fires, rises or resolves on bad
data. Ids are deterministic, so a retried evaluation reproduces them.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, fields, replace
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol, TypeVar

from alerting.rocm import config
from alerting.rocm.config import Config
from alerting.rocm.model import (
    Action,
    AttemptRow,
    AttemptSource,
    Budget,
    DayMessageRow,
    Edit,
    EngineState,
    EpisodeRow,
    FollowupPlan,
    GroupResultRow,
    JobAttempt,
    LogRequest,
    Mention,
    Observations,
    Post,
    ReadHints,
    ReadPlan,
    ReadStatus,
    Reply,
    StateDelta,
    StateRow,
    ThreadRow,
    Tier,
)

# OTel spans reach ClickHouse 1 to 2 seconds after a job finishes.
_INGEST_SLACK = timedelta(minutes=2)
_VANISHED_MAX = 200
# A waiting job's branch and label are kept this long in the state row.
_WAITING_TEXT_MAX = 90
_EVENT_TEXT_MAX = 500
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


@dataclass(frozen=True)
class Evaluation:
    """What the rules see. `state.attempts` already holds this evaluation's
    reads. `bootstrap` is the first good evaluation on an empty state: the
    rules must not open threads for evidence older than 30 minutes."""

    now: datetime
    state: EngineState
    obs: Observations
    cfg: Config
    good: bool
    reasons: tuple[str, ...]
    live: bool
    bootstrap: bool


@dataclass(frozen=True)
class RuleOutcome:
    """Rows to upsert (by primary key) and actions to deliver."""

    attempts: tuple[AttemptRow, ...] = ()
    group_results: tuple[GroupResultRow, ...] = ()
    threads: tuple[ThreadRow, ...] = ()
    episodes: tuple[EpisodeRow, ...] = ()
    days: tuple[DayMessageRow, ...] = ()
    actions: tuple[Action, ...] = ()


class RuleSet(Protocol):
    """The alert rules. Pure: no clock but `Evaluation.now`, no I/O."""

    @property
    def log_keep(self) -> Sequence[re.Pattern[str]]:
        """Patterns of log lines to keep from anywhere in a log."""
        ...

    def hints(self, state: EngineState, obs: Observations, cfg: Config) -> ReadHints: ...

    def evaluate(self, evaluation: Evaluation) -> RuleOutcome:
        """Called on good evaluations only."""
        ...

    def monitor(self, evaluation: Evaluation) -> RuleOutcome:
        """Called on every evaluation (rule M)."""
        ...


class NoRules:
    """The rule set until the rules land: reads and records, alerts nothing."""

    @property
    def log_keep(self) -> Sequence[re.Pattern[str]]:
        return ()

    def hints(self, state: EngineState, obs: Observations, cfg: Config) -> ReadHints:
        return ReadHints()

    def evaluate(self, evaluation: Evaluation) -> RuleOutcome:
        return RuleOutcome()

    def monitor(self, evaluation: Evaluation) -> RuleOutcome:
        return RuleOutcome()


@dataclass(frozen=True)
class StepResult:
    delta: StateDelta
    actions: tuple[Action, ...]
    good: bool
    reasons: tuple[str, ...] = field(default_factory=tuple)


# ---------------------------------------------------------------------------
# JSON helpers for the state row
# ---------------------------------------------------------------------------


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _parse(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def budget_from_state(state: StateRow) -> Budget:
    entries = []
    for item in state.budget.get("spent", ()) if isinstance(state.budget, Mapping) else ():
        if isinstance(item, (list, tuple)) and len(item) == 2:
            at = _parse(item[0])
            if at is not None and isinstance(item[1], int):
                entries.append((at, item[1]))
    return Budget(spent=tuple(entries))


def _budget_json(budget: Budget) -> dict[str, Any]:
    return {"spent": [[at.isoformat(), points] for at, points in budget.spent]}


# ---------------------------------------------------------------------------
# Planning
# ---------------------------------------------------------------------------


def _gpu_queues(state: EngineState) -> tuple[str, ...]:
    """ci's GPU queues, then other `amd_` queues of ledger rows, then the
    perf-eval queues. Scans run in this order until the point budget ends, so
    the perf-eval scans, which are not required, are the first deferred."""
    seen = {
        row.attempt.queue
        for row in state.attempts
        if row.attempt.queue.startswith("amd_") and config.is_rocm_queue(row.attempt.queue)
    }
    return (*config.GPU_QUEUES, *sorted(seen - set(config.GPU_QUEUES)), *config.PERF_QUEUES)


def plan_reads(state: EngineState, now: datetime, cfg: Config) -> ReadPlan:
    row = state.state
    floor = now - cfg.lookback
    otel_since = max(row.otel_cursor - cfg.otel_overlap, floor) if row.otel_cursor else floor
    fivetran_since = (
        max(row.fivetran_cursor - cfg.fivetran_overlap, floor) if row.fivetran_cursor else floor
    )
    gpu_scanned = _parse(row.waiting.get("gpu_scanned_at"))
    queues: tuple[str, ...] = (config.GATE_QUEUE,)
    if gpu_scanned is None or now - gpu_scanned >= cfg.gpu_scan_interval - timedelta(seconds=30):
        queues = (config.GATE_QUEUE, *_gpu_queues(state))
    stats = row.gate_stats or {}
    stats_at = _parse(stats.get("computed_at")) if isinstance(stats, Mapping) else None
    return ReadPlan(
        now=now,
        otel_since=otel_since,
        fivetran_since=fivetran_since,
        scan_queues=queues,
        gate_stats=stats_at is None or now - stats_at >= cfg.gate_stats_interval,
        agents_since=now - timedelta(minutes=30),
        running_since=now - timedelta(minutes=135),
    )


def _candidate(attempt: JobAttempt) -> bool:
    """An attempt the ledger keeps: a ROCm job of `ci`, or a perf-eval job on
    a perf-eval queue, that failed or ended without starting."""
    return (
        (
            config.in_scope(
                pipeline=attempt.pipeline, queue=attempt.queue, step_key=attempt.step_key
            )
            or config.in_perf_scope(pipeline=attempt.pipeline, queue=attempt.queue)
        )
        and (attempt.failed or attempt.never_started)
        and attempt.finished_at is not None
    )


def _needs_read(attempt: JobAttempt) -> bool:
    """A started failure of ci the Buildkite fields alone do not decide.
    Perf-eval logs are not read: their rules need only fields and events."""
    return (
        attempt.started_at is not None
        and attempt.failed
        and attempt.signal_reason != "PROCESS_RUN_ERROR"
        and not config.is_perf_queue(attempt.queue)
    )


def _waiting_watched(obs: Observations) -> dict[str, tuple[str, str | None, int, str, str]]:
    """Waiting `ci` jobs and perf-eval jobs on perf-eval queues: queue,
    runnable time, build, branch and label (so a message can name and link
    a job from an earlier scan)."""
    return {
        job.job_uuid: (
            job.queue,
            _iso(job.runnable_at),
            job.build_number,
            job.branch[:_WAITING_TEXT_MAX],
            job.label[:_WAITING_TEXT_MAX],
        )
        for scan in obs.waiting
        for job in scan.jobs
        if config.watched(pipeline=job.pipeline, queue=job.queue)
    }


def scan_outcomes(obs: Observations) -> dict[str, bool]:
    """Whether each queue scanned on this evaluation was scanned completely.
    A failed or deferred scan shows only in `health`; a perf-eval one may on
    a good evaluation, so its kept jobs must not count as current."""
    out = {h.name.removeprefix("waiting:"): False for h in obs.health if h.name.startswith("waiting:")}
    out.update({scan.queue: scan.complete for scan in obs.waiting})
    return out


def vanished_waiting(state: EngineState, obs: Observations) -> tuple[str, ...]:
    """Watched jobs that left a scanned queue's waiting set with no span:
    they started (and are still running) or ended without starting."""
    previous = state.state.waiting.get("jobs", {})
    if not isinstance(previous, Mapping):
        return ()
    scanned = {scan.queue for scan in obs.waiting if scan.complete}
    current = _waiting_watched(obs)
    seen = {attempt.job_uuid for attempt in (*obs.attempts, *obs.passes)}
    seen |= {row.job_uuid for row in state.attempts}
    gone = [
        uuid
        for uuid, entry in previous.items()
        if isinstance(entry, (list, tuple))
        and entry
        and entry[0] in scanned
        and uuid not in current
        and uuid not in seen
    ]
    return tuple(sorted(gone)[:_VANISHED_MAX])


def plan_followups(
    state: EngineState, obs: Observations, cfg: Config, hints: ReadHints
) -> FollowupPlan:
    now = obs.now
    ledger = {row.job_uuid: row for row in state.attempts}
    graphql = {a.job_uuid for a in obs.gate_jobs}
    new = {
        a.job_uuid: a
        for a in (*obs.attempts, *obs.gate_jobs)
        if _candidate(a) and a.job_uuid not in ledger and _recent(a, now, cfg)
    }
    enrich = [
        uuid
        for uuid, attempt in sorted(new.items(), key=lambda item: _finish_key(item[1]))
        if uuid not in graphql
    ]
    enrich += [
        row.job_uuid
        for row in sorted(state.attempts, key=lambda row: _finish_key(row.attempt))
        if row.enriched_at is None
        and row.job_uuid not in graphql
        and _recent(row.attempt, now, cfg)
    ]
    enrich += [uuid for uuid in vanished_waiting(state, obs) if uuid not in graphql]
    logs: list[tuple[bool, datetime, LogRequest]] = []
    for uuid, attempt in new.items():
        if _needs_read(attempt):
            logs.append(_log_entry(attempt))
    for row in state.attempts:
        if row.read_status is ReadStatus.PENDING and row.job_uuid not in new:
            logs.append(_log_entry(row.attempt))
    # Gate jobs first, then the oldest.
    logs.sort(key=lambda entry: (not entry[0], entry[1]))
    events: list[str] = []
    per_pool: dict[str, int] = {}
    pending_events = [
        a
        for a in (*new.values(), *(row.attempt for row in state.attempts if not row.events_read))
        if a.never_started and _recent(a, now, cfg)
    ]
    for attempt in sorted(pending_events, key=_finish_key):
        pool = config.pool_of(attempt.queue)
        if per_pool.get(pool, 0) < cfg.events_per_pool and attempt.job_uuid not in events:
            per_pool[pool] = per_pool.get(pool, 0) + 1
            events.append(attempt.job_uuid)
    return FollowupPlan(
        enrich=tuple(dict.fromkeys(enrich))[: cfg.enrich_per_evaluation],
        logs=tuple(entry[2] for entry in logs[: cfg.logs_per_evaluation]),
        events=tuple(events),
        pass_checks=hints.pass_checks,
        gate_log=hints.gate_log,
        builds=hints.builds,
    )


def _finish_key(attempt: JobAttempt) -> datetime:
    return attempt.finished_at or attempt.started_at or _EPOCH


def _recent(attempt: JobAttempt, now: datetime, cfg: Config) -> bool:
    """Inside the read horizon: older failures (a backfill, a long outage)
    are recorded but neither enriched nor read."""
    return _finish_key(attempt) >= now - cfg.read_horizon


def _log_entry(attempt: JobAttempt) -> tuple[bool, datetime, LogRequest]:
    gate = attempt.queue == config.GATE_QUEUE
    return (
        gate,
        _finish_key(attempt),
        LogRequest(job_uuid=attempt.job_uuid, build_number=attempt.build_number, gate=gate),
    )


# ---------------------------------------------------------------------------
# Ingestion
# ---------------------------------------------------------------------------

_SOURCE_RANK = {AttemptSource.FIVETRAN: 0, AttemptSource.OTEL: 1, AttemptSource.GRAPHQL: 2}


def merge_attempt(old: JobAttempt, new: JobAttempt) -> JobAttempt:
    """Field by field: a value from a better source wins, a missing value
    never erases one. GraphQL > OTel > Fivetran."""
    better = _SOURCE_RANK[new.source] >= _SOURCE_RANK[old.source]
    values: dict[str, Any] = {}
    for item in fields(JobAttempt):
        name = item.name
        if name == "job_uuid":
            continue
        old_value, new_value = getattr(old, name), getattr(new, name)
        if name == "source":
            values[name] = new_value if better else old_value
        elif new_value is not None and new_value != "" and (better or old_value in (None, "")):
            values[name] = new_value
        else:
            values[name] = old_value
    return replace(old, **values)


def _row_for(
    attempt: JobAttempt, now: datetime, previous: AttemptRow | None, cfg: Config
) -> AttemptRow:
    grp = config.group_of(label=attempt.label, queue=attempt.queue, step_key=attempt.step_key)
    due = _needs_read(attempt) and _recent(attempt, now, cfg)
    row = previous or AttemptRow(
        attempt=attempt,
        unit="",
        is_main=False,
        grp=grp,
        pool="",
        read_status=(
            ReadStatus.PENDING
            if due
            else ReadStatus.SKIPPED if _needs_read(attempt) else ReadStatus.NONE
        ),
        observed_at=now,
    )
    if row.read_status is ReadStatus.NONE and due:
        row = replace(row, read_status=ReadStatus.PENDING)
    return replace(
        row,
        attempt=attempt,
        unit=config.unit_of(
            branch=attempt.branch,
            build_number=attempt.build_number,
            pull_request=attempt.pull_request,
        ),
        is_main=config.is_main(attempt.branch),
        grp=grp,
        pool=config.pool_of(attempt.queue),
    )


def ingest(state: EngineState, obs: Observations, cfg: Config) -> dict[str, AttemptRow]:
    """Ledger rows this evaluation adds or changes, by job uuid."""
    now = obs.now
    rows = {row.job_uuid: row for row in state.attempts}
    changed: dict[str, AttemptRow] = {}

    def put(attempt: JobAttempt, *, enriched: bool) -> None:
        previous = changed.get(attempt.job_uuid) or rows.get(attempt.job_uuid)
        merged = merge_attempt(previous.attempt, attempt) if previous else attempt
        if _candidate(merged):
            row = _row_for(merged, now, previous, cfg)
        elif previous is not None:
            # A later source shows the attempt passed, was canceled, or is
            # soft-failed; the row stays as evidence with no read due.
            row = replace(previous, attempt=merged, read_status=ReadStatus.SKIPPED)
        else:
            return
        if enriched:
            row = replace(row, enriched_at=now)
        changed[attempt.job_uuid] = row

    for attempt in obs.attempts:
        put(attempt, enriched=False)
    for attempt in obs.gate_jobs:
        if attempt.job_uuid in rows or _candidate(attempt):
            put(attempt, enriched=True)
    for attempt in obs.enrichments:
        put(attempt, enriched=True)
    for read in obs.logs:
        row = changed.get(read.job_uuid) or rows.get(read.job_uuid)
        if row is None:
            continue
        if read.ok:
            row = replace(row, read_status=ReadStatus.READ, read_attempts=row.read_attempts + 1)
        else:
            tries = row.read_attempts + 1
            row = replace(
                row,
                read_attempts=tries,
                read_status=(
                    ReadStatus.NOT_READ if tries >= cfg.log_read_attempts else ReadStatus.PENDING
                ),
            )
        changed[read.job_uuid] = row
    for events in obs.events:
        row = changed.get(events.job_uuid) or rows.get(events.job_uuid)
        if row is None:
            continue
        text = events.texts[-1][:_EVENT_TEXT_MAX] if events.texts else row.event_text
        changed[events.job_uuid] = replace(row, events_read=True, event_text=text)
    return changed


# ---------------------------------------------------------------------------
# Good evaluation
# ---------------------------------------------------------------------------


def assess(
    state: EngineState, obs: Observations, cfg: Config
) -> tuple[bool, tuple[str, ...], datetime | None]:
    """Whether the evaluation is good, why not, and the newest finish time
    OTel has shown so far."""
    now = obs.now
    reasons = [
        f"{health.name}: {health.error or 'not read'}"
        for health in obs.health
        if health.required and not health.ok
    ]
    otel = next((h for h in obs.health if h.name == "otel"), None)
    if otel is None:
        reasons.append("otel: not read")
    known = _parse(state.state.health.get("otel_newest_finished"))
    newest = max(
        (t for t in (known, otel.newest_at if otel else None) if t is not None), default=None
    )
    # Fresh: OTel shows a job finish under 15 minutes old, or Buildkite knows
    # of no ROCm job that finished after OTel's newest and should be there.
    buildkite_finishes = [
        a.finished_at
        for a in (*obs.gate_jobs, *obs.enrichments)
        if a.finished_at is not None
        and a.finished_at <= now - _INGEST_SLACK
        and not config.is_perf_queue(a.queue)
    ]
    if newest is None or newest < now - cfg.max_data_age:
        missing = [t for t in buildkite_finishes if newest is None or t > newest]
        if missing:
            reasons.append(
                "otel: no job span since "
                + (newest.isoformat() if newest else "the start")
                + f", but Buildkite shows a ROCm job finished at {max(missing).isoformat()}"
            )
    agents = next((h for h in obs.health if h.name == "agents"), None)
    if agents is not None and agents.ok:
        if agents.newest_at is None or agents.newest_at < now - cfg.max_data_age:
            reasons.append("agents: queue snapshots older than 15 minutes")
    return not reasons, tuple(reasons), newest


# ---------------------------------------------------------------------------
# The step
# ---------------------------------------------------------------------------

_V = TypeVar("_V")


def _last_by(items: Iterable[_V], key: Any) -> tuple[_V, ...]:
    out: dict[Any, _V] = {}
    for item in items:
        out[key(item)] = item
    return tuple(out.values())


def _check_actions(actions: Sequence[Action]) -> None:
    """The group mention only on a P0, and delivery ids never reused in one step."""
    seen: set[str] = set()
    for action in actions:
        if action.message.mention is Mention.GROUP and action.message.tier is not Tier.P0:
            raise ValueError(f"{action.delivery_id}: group mention on a message below P0")
        if action.delivery_id in seen:
            raise ValueError(f"{action.delivery_id}: delivery id used twice")
        seen.add(action.delivery_id)
        if isinstance(action, (Reply, Edit)):
            target = action.parent if isinstance(action, Reply) else action.target
            if target == action.delivery_id:
                raise ValueError(f"{action.delivery_id}: refers to itself")
        elif not isinstance(action, Post):
            raise TypeError(f"unknown action {type(action).__name__}")


def step(
    state: EngineState,
    obs: Observations,
    cfg: Config,
    rules: RuleSet,
    *,
    live: bool,
) -> StepResult:
    now = obs.now
    changed = ingest(state, obs, cfg)
    good, reasons, otel_newest = assess(state, obs, cfg)
    merged = {row.job_uuid: row for row in state.attempts}
    merged.update(changed)
    view = replace(state, attempts=tuple(merged.values()))
    evaluation = Evaluation(
        now=now,
        state=view,
        obs=obs,
        cfg=cfg,
        good=good,
        reasons=reasons,
        live=live,
        bootstrap=good and state.state.bootstrap_done_at is None,
    )
    outcomes = [rules.monitor(evaluation)]
    if good:
        outcomes.append(rules.evaluate(evaluation))
    actions = tuple(action for outcome in outcomes for action in outcome.actions)
    _check_actions(actions)

    health = obs.health
    otel_ok = any(h.name == "otel" and h.ok for h in health)
    fivetran_ok = any(h.name == "fivetran" and h.ok for h in health)
    row = state.state
    otel_cursor = row.otel_cursor
    if otel_ok and obs.otel_through is not None:
        otel_cursor = max(t for t in (otel_cursor, obs.otel_through) if t is not None)
    fivetran_cursor = row.fivetran_cursor
    if fivetran_ok:
        # Fivetran lags under 25 minutes; the query re-reads 40 behind this.
        candidates = [t for t in (fivetran_cursor, obs.fivetran_through) if t is not None]
        fivetran_cursor = max([*candidates, now - cfg.fivetran_overlap])
    waiting = dict(row.waiting)
    previous_jobs = waiting.get("jobs", {})
    jobs = {
        uuid: list(entry)
        for uuid, entry in (previous_jobs.items() if isinstance(previous_jobs, Mapping) else ())
        if isinstance(entry, (list, tuple))
        and entry
        and entry[0] not in {scan.queue for scan in obs.waiting}
    }
    jobs.update({uuid: list(entry) for uuid, entry in _waiting_watched(obs).items()})
    waiting["jobs"] = jobs
    if any(scan.queue != config.GATE_QUEUE for scan in obs.waiting):
        waiting["gpu_scanned_at"] = now.isoformat()
    complete = waiting.get("complete")
    complete = dict(complete) if isinstance(complete, Mapping) else {}
    complete.update(scan_outcomes(obs))
    waiting["complete"] = complete
    log_reads = [read for read in obs.logs if read.ok]
    pending_logs = any(r.read_status is ReadStatus.PENDING for r in merged.values())
    stats = row.gate_stats
    if obs.gate_stats:
        stats = {
            "computed_at": now.isoformat(),
            "steps": {
                s.step_key: {
                    "passes": s.passes,
                    "median_seconds": s.median_seconds,
                    "p95_seconds": s.p95_seconds,
                    "longest_seconds": s.longest_seconds,
                }
                for s in obs.gate_stats
            },
        }
    new_row = replace(
        row,
        version=row.version + 1,
        otel_cursor=otel_cursor,
        fivetran_cursor=fivetran_cursor,
        waiting=waiting,
        gate_stats=stats,
        budget=_budget_json(obs.budget),
        bootstrap_done_at=row.bootstrap_done_at or (now if good else None),
        last_eval_at=now,
        last_good_at=now if good else row.last_good_at,
        last_log_read_ok_at=(
            now if log_reads or not pending_logs else row.last_log_read_ok_at
        ),
        delivery_mode="live" if live else "shadow",
        health={
            "good": good,
            "reasons": list(reasons),
            "otel_newest_finished": _iso(otel_newest),
            "sources": {
                h.name: {
                    "ok": h.ok,
                    "required": h.required,
                    "rows": h.rows,
                    "points": h.points,
                    "deferred": h.deferred,
                    "error": h.error,
                }
                for h in health
            },
        },
    )
    rule_attempts = [a for outcome in outcomes for a in outcome.attempts]
    delta = StateDelta(
        state=new_row,
        attempts=_last_by([*changed.values(), *rule_attempts], lambda r: r.job_uuid),
        group_results=_last_by(
            (g for o in outcomes for g in o.group_results), lambda g: (g.grp, g.build_number, g.result)
        ),
        threads=_last_by((t for o in outcomes for t in o.threads), lambda t: t.thread_uid),
        episodes=_last_by((e for o in outcomes for e in o.episodes), lambda e: e.episode_uid),
        days=_last_by((d for o in outcomes for d in o.days), lambda d: d.day),
    )
    return StepResult(delta=delta, actions=actions, good=good, reasons=reasons)
