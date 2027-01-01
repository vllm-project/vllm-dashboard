"""Records of the ROCm alert path (pure, frozen dataclasses).

Inputs (`Observations`) are what one evaluation read; `EngineState` is what
Postgres holds; the engine returns a `StateDelta` and typed `Action`s. Text
that Buildkite or a pull request controls only ever reaches Slack through
the `Segment` types, which `render` escapes.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from enum import Enum, StrEnum
from typing import Any

from alerting.rocm import config

JsonObject = Mapping[str, Any]


class Tier(StrEnum):
    P2 = "P2"
    P1 = "P1"
    P0 = "P0"

    @property
    def rank(self) -> int:
        return {"P2": 0, "P1": 1, "P0": 2}[self.value]


def highest(*tiers: Tier | None) -> Tier | None:
    present = [tier for tier in tiers if tier is not None]
    return max(present, key=lambda tier: tier.rank) if present else None


class JobState(StrEnum):
    """One vocabulary for the job states of OTel, GraphQL and Fivetran."""

    WAITING = "waiting"
    RUNNING = "running"
    PASSED = "passed"
    FAILED = "failed"
    TIMED_OUT = "timed_out"
    CANCELED = "canceled"
    BROKEN = "broken"
    EXPIRED = "expired"
    SKIPPED = "skipped"
    UNKNOWN = "unknown"

    @property
    def terminal(self) -> bool:
        return self not in (JobState.WAITING, JobState.RUNNING, JobState.UNKNOWN)


class AttemptSource(StrEnum):
    OTEL = "otel"
    GRAPHQL = "graphql"
    FIVETRAN = "fivetran"


class ReadStatus(StrEnum):
    NONE = "none"
    PENDING = "pending"
    READ = "read"
    NOT_READ = "not_read"
    SKIPPED = "skipped"


@dataclass(frozen=True)
class RetryRule:
    """One automatic retry rule of a job (Buildkite `retryRules.automatic`).

    `exit_status` is Buildkite's text: a number or `*`.
    """

    exit_status: str | None
    signal_reason: str | None
    limit: int | None


@dataclass(frozen=True)
class JobAttempt:
    """One attempt (Buildkite job id) of a command job, from any source.

    GraphQL fills every field; OTel spans and Fivetran rows leave the
    GraphQL-only ones (signal reason, retry rules, pull request, ...) unset.
    """

    job_uuid: str
    pipeline: str
    build_number: int
    branch: str
    queue: str
    label: str
    step_key: str | None
    state: JobState
    source: AttemptSource
    soft_failed: bool = False
    exit_status: int | None = None
    signal_reason: str | None = None
    created_at: datetime | None = None
    runnable_at: datetime | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    retried: bool | None = None
    retries_count: int | None = None
    retry_type: str | None = None
    retry_source: str | None = None
    retry_rules: tuple[RetryRule, ...] | None = None
    pull_request: int | None = None
    node: str | None = None
    agent_name: str | None = None

    @property
    def failed(self) -> bool:
        """Hard-failed: failed or timed out, not soft-failed."""
        return (
            self.state in (JobState.FAILED, JobState.TIMED_OUT) and not self.soft_failed
        )

    @property
    def never_started(self) -> bool:
        return (
            self.state.terminal
            and self.started_at is None
            and self.state in (JobState.FAILED, JobState.TIMED_OUT, JobState.EXPIRED)
            and not self.soft_failed
        )


@dataclass(frozen=True)
class JobStart:
    """A job of any pipeline started on a ROCm queue (rule S per pool)."""

    queue: str
    pipeline: str
    started_at: datetime
    job_uuid: str | None = None


@dataclass(frozen=True)
class WaitingJob:
    """A command job that has not started: scheduled, reserved or assigned."""

    job_uuid: str
    pipeline: str
    queue: str
    state: str
    build_number: int
    branch: str
    step_key: str | None
    label: str
    created_at: datetime | None
    runnable_at: datetime | None


@dataclass(frozen=True)
class WaitingScan:
    """The waiting jobs of one queue; `complete` is false when the page cap
    cut the list."""

    queue: str
    scanned_at: datetime
    jobs: tuple[WaitingJob, ...]
    complete: bool


@dataclass(frozen=True)
class PoolAgents:
    """Peak agent counts of one queue over the look-back (queue_snapshots)."""

    queue: str
    agents_total_peak: int
    agents_busy_peak: int
    jobs_running_peak: int
    samples: int
    newest_polled_at: datetime | None


@dataclass(frozen=True)
class RunningAgent:
    """A busy agent on a ROCm queue (buildkite_agent_snapshots). Its first
    sighting is its job's start, give or take one poll."""

    agent_name: str
    queues: tuple[str, ...]
    pipeline: str | None
    build_number: int | None
    job_label: str | None
    first_seen: datetime
    last_seen: datetime


@dataclass(frozen=True)
class JobEvents:
    """Agent-stack texts of one job (`JobEventStackError.errorDetail`,
    `JobEventStackNotification.message`), newest last."""

    job_uuid: str
    texts: tuple[str, ...]


@dataclass(frozen=True)
class LogExcerpt:
    """What the streaming log reader keeps of one job log.

    Lines are cleaned (no ANSI codes or Buildkite timestamps, the last
    carriage-return segment, blank lines dropped) and numbered from 0 in that
    cleaned sequence, so signature regions can be rebuilt: `head` runs from
    line 0 through `~~~ Running commands` (bootstrap and checkout; complete
    unless its cap cut it), `pre_test` from that marker through `--- Test
    log` or the end marker (the runner's own checks), `tail` is the last
    lines, and `kept` holds lines from anywhere that matched a keep pattern.
    """

    head: tuple[str, ...]
    checkout_complete: bool
    pre_test: tuple[str, ...]
    tail: tuple[str, ...]
    tail_start: int
    kept: tuple[tuple[int, str], ...]
    line_count: int
    cmd_index: int | None
    test_index: int | None
    end_index: int | None
    last_section: str | None
    last_line_at: datetime | None

    def numbered(self) -> tuple[tuple[int, str], ...]:
        """Every kept line once, in log order."""
        lines = dict(enumerate(self.head))
        if self.cmd_index is not None:
            lines.update(
                (self.cmd_index + offset, line)
                for offset, line in enumerate(self.pre_test)
            )
        lines.update(
            (self.tail_start + offset, line) for offset, line in enumerate(self.tail)
        )
        lines.update(self.kept)
        return tuple(sorted(lines.items()))


@dataclass(frozen=True)
class LogRead:
    job_uuid: str
    build_number: int
    ok: bool
    excerpt: LogExcerpt | None = None
    error: str | None = None
    bytes_read: int = 0


@dataclass(frozen=True)
class PassCheck:
    """Every job of the asked steps on one build: the latest attempts and
    the attempts they retried (`retried` True)."""

    build_number: int
    step_keys: tuple[str, ...]
    jobs: tuple[JobAttempt, ...]


@dataclass(frozen=True)
class BuildState:
    """A build's state; `finished_at` is set once it finished or was
    canceled."""

    build_number: int
    state: str
    finished_at: datetime | None = None


@dataclass(frozen=True)
class GateStats:
    """Durations of passed jobs of one gate step over 30 days, in seconds."""

    step_key: str
    passes: int
    median_seconds: float | None
    p95_seconds: float | None
    longest_seconds: float | None
    computed_at: datetime


@dataclass(frozen=True)
class SourceHealth:
    """How one read went. A required read that is not ok makes the
    evaluation not good; `deferred` reads (budget) carry to the next one."""

    name: str
    ok: bool
    required: bool
    rows: int = 0
    newest_at: datetime | None = None
    points: int = 0
    deferred: bool = False
    error: str | None = None


@dataclass(frozen=True)
class Budget:
    """GraphQL points spent: (time, points) entries inside the window."""

    spent: tuple[tuple[datetime, int], ...] = ()


# ---------------------------------------------------------------------------
# Read plans
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LogRequest:
    job_uuid: str
    build_number: int
    gate: bool = False


@dataclass(frozen=True)
class PassCheckRequest:
    """A check of one build's steps. Not `required` once it has failed
    to load 3 times: a missing check is then no pass yet."""

    build_number: int
    step_keys: tuple[str, ...]
    required: bool = True


@dataclass(frozen=True)
class ReadPlan:
    """The first-phase reads of one evaluation."""

    now: datetime
    otel_since: datetime
    fivetran_since: datetime
    scan_queues: tuple[str, ...]
    gate_stats: bool
    agents_since: datetime
    running_since: datetime


@dataclass(frozen=True)
class FollowupPlan:
    """Reads that depend on what the first phase found."""

    enrich: tuple[str, ...] = ()
    logs: tuple[LogRequest, ...] = ()
    events: tuple[str, ...] = ()
    pass_checks: tuple[PassCheckRequest, ...] = ()
    gate_log: LogRequest | None = None
    builds: tuple[int, ...] = ()


@dataclass(frozen=True)
class ReadHints:
    """What the rules ask the follow-up phase to read: pass checks, the
    running gate job's log, and the state of builds whose jobs wait for an
    automatic retry that has not shown."""

    pass_checks: tuple[PassCheckRequest, ...] = ()
    gate_log: LogRequest | None = None
    builds: tuple[int, ...] = ()


@dataclass(frozen=True)
class Observations:
    """Everything one evaluation read. `now` is the engine's only clock."""

    now: datetime
    attempts: tuple[JobAttempt, ...] = ()
    passes: tuple[JobAttempt, ...] = ()
    starts: tuple[JobStart, ...] = ()
    gate_jobs: tuple[JobAttempt, ...] = ()
    waiting: tuple[WaitingScan, ...] = ()
    agents: tuple[PoolAgents, ...] = ()
    running: tuple[RunningAgent, ...] = ()
    gate_stats: tuple[GateStats, ...] = ()
    enrichments: tuple[JobAttempt, ...] = ()
    logs: tuple[LogRead, ...] = ()
    events: tuple[JobEvents, ...] = ()
    pass_checks: tuple[PassCheck, ...] = ()
    gate_log: LogRead | None = None
    build_states: tuple[BuildState, ...] = ()
    health: tuple[SourceHealth, ...] = ()
    otel_through: datetime | None = None
    fivetran_through: datetime | None = None
    budget: Budget = Budget()


# ---------------------------------------------------------------------------
# Persistent state (migration 0054)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AttemptRow:
    """Ledger row of one failed or never-started ROCm attempt of `ci`, or of
    perf-eval on a perf-eval queue (its pool says which)."""

    attempt: JobAttempt
    unit: str
    is_main: bool
    grp: str
    pool: str
    stays_failed: bool | None = None
    enriched_at: datetime | None = None
    read_status: ReadStatus = ReadStatus.NONE
    read_attempts: int = 0
    events_read: bool = False
    signature: str | None = None
    signature_class: str | None = None
    line: str | None = None
    event_text: str | None = None
    # When a later attempt of the same job passed.
    recovered_at: datetime | None = None
    observed_at: datetime | None = None

    @property
    def job_uuid(self) -> str:
        return self.attempt.job_uuid


@dataclass(frozen=True)
class GroupResultRow:
    grp: str
    build_number: int
    unit: str
    is_main: bool
    result: str
    tests_ran: bool
    at: datetime


class ThreadStatus(StrEnum):
    OPEN = "open"
    RESOLVED = "resolved"


@dataclass(frozen=True)
class ThreadRow:
    """One Slack thread: one problem. Its Slack ts is the root outbox row's."""

    thread_uid: str
    thread_key: str
    subject: str
    status: ThreadStatus
    tier: Tier
    peak_tier: Tier
    opened_at: datetime
    root_delivery_id: str
    root_mode: str
    cls: str | None = None
    resolved_at: datetime | None = None
    reopened_at: datetime | None = None
    paged_at: datetime | None = None
    re_mentioned_at: datetime | None = None
    reply_seq: int = 0
    edit_seq: int = 0
    members: JsonObject = field(default_factory=dict)
    details: JsonObject = field(default_factory=dict)


@dataclass(frozen=True)
class EpisodeRow:
    episode_uid: str
    rule: str
    subject: str
    status: str
    started_at: datetime
    last_evidence_at: datetime
    thread_uid: str | None = None
    tier: Tier | None = None
    ended_at: datetime | None = None
    details: JsonObject = field(default_factory=dict)


@dataclass(frozen=True)
class DayMessageRow:
    """One UTC day's message. Each line starts with the time it was first
    written (`Text("HH:MM ")`); rows written before lines had segments hold
    plain strings, which load as one `Text`."""

    day: date
    root_delivery_id: str
    root_mode: str
    lines: tuple[Line, ...] = ()
    summary: JsonObject | None = None
    edit_seq: int = 0


@dataclass(frozen=True)
class StateRow:
    """The singleton state row. `version` fences overlapping evaluations."""

    version: int = 0
    otel_cursor: datetime | None = None
    fivetran_cursor: datetime | None = None
    waiting: JsonObject = field(default_factory=dict)
    gate_stats: JsonObject | None = None
    budget: JsonObject = field(default_factory=dict)
    bootstrap_done_at: datetime | None = None
    last_eval_at: datetime | None = None
    last_good_at: datetime | None = None
    last_log_read_ok_at: datetime | None = None
    delivery_mode: str = "shadow"
    health: JsonObject = field(default_factory=dict)


@dataclass(frozen=True)
class EngineState:
    """What the store loads for one evaluation: the ledgers inside the
    look-back, open and recent threads and episodes, and recent days."""

    state: StateRow = StateRow()
    attempts: tuple[AttemptRow, ...] = ()
    group_results: tuple[GroupResultRow, ...] = ()
    threads: tuple[ThreadRow, ...] = ()
    episodes: tuple[EpisodeRow, ...] = ()
    days: tuple[DayMessageRow, ...] = ()


@dataclass(frozen=True)
class StateDelta:
    """Upserts by primary key, committed in one transaction."""

    state: StateRow
    attempts: tuple[AttemptRow, ...] = ()
    group_results: tuple[GroupResultRow, ...] = ()
    threads: tuple[ThreadRow, ...] = ()
    episodes: tuple[EpisodeRow, ...] = ()
    days: tuple[DayMessageRow, ...] = ()


# ---------------------------------------------------------------------------
# Messages and actions
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Text:
    """Plain text; escaped on render."""

    text: str


@dataclass(frozen=True)
class Strong:
    text: str


@dataclass(frozen=True)
class Code:
    """A log line, event text or other untrusted value, shown as one line of
    code."""

    text: str


@dataclass(frozen=True)
class BuildLink:
    """A link to a build of `ci` (or of `perf-eval`), or to one job of it."""

    build_number: int
    label: str
    job_uuid: str | None = None
    pipeline: str = config.PIPELINE


@dataclass(frozen=True)
class PullLink:
    number: int
    label: str | None = None


Segment = Text | Strong | Code | BuildLink | PullLink
Line = tuple[Segment, ...]


class Mention(Enum):
    NONE = "none"
    # The ROCm CI maintainers user group: the first P0 of a thread.
    GROUP = "group"
    # The configured owner (rule M), never the group.
    OWNER = "owner"


@dataclass(frozen=True)
class Message:
    """One Slack message. `title` is the first line after the tier:
    `ROCM P1 · look at <where>: <what>`."""

    title: str
    tier: Tier | None = None
    lines: tuple[Line, ...] = ()
    mention: Mention = Mention.NONE
    resolved: bool = False


@dataclass(frozen=True)
class Post:
    """A new top-level message: a thread's root or a day message."""

    delivery_id: str
    alert_ref: str
    message: Message


@dataclass(frozen=True)
class Reply:
    """A reply in the thread of `parent`; `broadcast` also sends it to the
    channel."""

    delivery_id: str
    alert_ref: str
    parent: str
    message: Message
    broadcast: bool = False


@dataclass(frozen=True)
class Edit:
    """An in-place edit of `target`'s message."""

    delivery_id: str
    alert_ref: str
    target: str
    message: Message


Action = Post | Reply | Edit


def root_delivery_id(thread_uid: str, generation: int = 0) -> str:
    """A thread's root; a later generation re-posts a shadow-born root live."""
    suffix = "root" if generation == 0 else f"root{generation}"
    return f"rocm:{thread_uid}:{suffix}"


def reply_delivery_id(thread_uid: str, seq: int) -> str:
    # Zero-padded so outbox order (delivery_id) follows reply order.
    return f"rocm:{thread_uid}:r{seq:05d}"


def edit_delivery_id(thread_uid: str, seq: int) -> str:
    return f"rocm:{thread_uid}:e{seq:05d}"


def day_root_delivery_id(day: date, generation: int = 0) -> str:
    return root_delivery_id(f"day:{day.isoformat()}", generation)


def day_edit_delivery_id(day: date, seq: int) -> str:
    return f"rocm:day:{day.isoformat()}:e{seq:05d}"
