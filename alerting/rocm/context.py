"""The facts every rule reads on one good evaluation, plus ledger lines for
messages (pure)."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from alerting.rocm import config, signatures
from alerting.rocm.config import Params
from alerting.rocm.facts import GroupFailure, Job, Result, duration_seconds, field_signature
from alerting.rocm.findings import parse, plural, text
from alerting.rocm.model import (
    AttemptRow,
    BuildLink,
    Code,
    EngineState,
    EpisodeRow,
    JobAttempt,
    JobState,
    Line,
    Observations,
    PullLink,
    Segment,
    Strong,
    Text,
    ThreadRow,
    ThreadStatus,
)

# Untrusted text in a line (labels, branches, nodes) and log lines are cut
# here, so a stored line is what Slack shows.
LABEL_LIMIT = 90
CODE_LIMIT = 200
# Jobs linked in one daily line.
LINKED_JOBS = 3
# Retry links are kept this long after the retry passed.
_RETRY_KEEP = timedelta(hours=26)
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


@dataclass
class Context:
    now: datetime
    p: Params
    rows: Mapping[str, AttemptRow]
    jobs: Mapping[tuple[int, str], Job]
    failures: Mapping[tuple[str, int], GroupFailure]
    results: Mapping[str, list[Result]]
    open: Mapping[tuple[str, str], EpisodeRow]
    episodes: tuple[EpisodeRow, ...]
    threads: tuple[ThreadRow, ...]
    obs: Observations
    state: EngineState
    # Rule memory that is not an episode (P2 repeat windows, last starts).
    track: dict[str, Any]
    # Pass checks that keep failing to load, by group: (build, failed tries).
    unreadable_checks: Mapping[str, list[tuple[int, int]]] = field(default_factory=dict)
    # Ledger rows and jobs of the perf-eval pools. `rows` and `jobs` hold
    # only ci's, so K, F, R, W, N and the P2 lines never see these; rules I
    # (with its pods lines) and U read both (`all_rows`, `job_of`).
    perf_rows: Mapping[str, AttemptRow] = field(default_factory=dict)
    perf_jobs: Mapping[tuple[int, str], Job] = field(default_factory=dict)
    # When the pass memory began (`facts.remember_passes`): before then no
    # pass was seen, so "none" can only be said since then.
    passes_since: datetime | None = None

    def check_lines(self, grp: str) -> list[Line]:
        return [
            text(f"Pass check of build {build} failed to load repeatedly: counted as no pass yet")
            for build, _tries in self.unreadable_checks.get(grp, ())
        ]

    def all_rows(self) -> list[AttemptRow]:
        return [*self.rows.values(), *self.perf_rows.values()]

    def job_of(self, row: AttemptRow) -> Job | None:
        jobs = self.perf_jobs if config.is_perf(row.pool) else self.jobs
        return jobs.get((row.attempt.build_number, row.attempt.label))

    def open_thread(self, uid: str | None) -> ThreadRow | None:
        if uid is None:
            return None
        return next(
            (t for t in self.threads if t.thread_uid == uid and t.status is ThreadStatus.OPEN),
            None,
        )


def red_on_main(results: Iterable[Result], now: datetime, p: Params) -> Result | None:
    """The group's most recent main result, when it is a failure at most 96
    hours old: main is red for the group."""
    last = None
    for r in results:
        if r.is_main and r.at <= now and (r.passed or r.tests_ran):
            last = r
    if last is not None and not last.passed and last.at >= now - p.look_back:
        return last
    return None


def last_main_pass(results: Iterable[Result], now: datetime) -> Result | None:
    return max(
        (r for r in results if r.passed and r.is_main and r.at <= now),
        key=lambda r: r.at,
        default=None,
    )


def unit_label(unit: str) -> str:
    kind, _, value = unit.partition(":")
    if kind == "main":
        return f"main build {value}"
    if kind == "pr":
        return f"pull request #{value}"
    return f"branch {value}"


def _and(words: list[str], empty: str) -> str:
    if len(words) <= 1:
        return words[0] if words else empty
    return ", ".join(words[:-1]) + " and " + words[-1]


def units_words(units: Iterable[str]) -> str:
    """Units in words: `2 pull requests and 1 main build`."""
    kinds = Counter(unit.partition(":")[0] for unit in units)
    words = [
        plural(kinds[kind], one, many)
        for kind, one, many in (
            ("pr", "pull request", "pull requests"),
            ("main", "main build", "main builds"),
            ("branch", "branch", "branches"),
        )
        if kinds[kind]
    ]
    return _and(words, "no build")


def sources_words(sources: Iterable[str]) -> str:
    """Sources (`facts.source_of`) in words: `main and 2 pull-request
    authors`."""
    kinds = Counter(source.partition(":")[0] for source in sources)
    words = ["main"] if kinds["main"] else []
    if kinds["author"]:
        words.append(plural(kinds["author"], "pull-request author"))
    if kinds["branch"]:
        words.append(plural(kinds["branch"], "other branch", "other branches"))
    return _and(words, "nowhere")


def clip(value: object, limit: int = LABEL_LIMIT) -> str:
    """Untrusted text as one line of at most `limit` characters."""
    out = " ".join(str(value or "").replace("\x00", "").split())
    return out if len(out) <= limit else out[: limit - 1] + "…"


def span(seconds: float) -> str:
    seconds = max(seconds, 0)
    if seconds < 60:
        return f"{int(seconds)} s"
    if seconds < 3600:
        return f"{int(seconds // 60)} min"
    hours, rest = divmod(int(seconds // 60), 60)
    return f"{hours} h {rest} min"


def utc(at: datetime | None, ref: datetime | None = None) -> str:
    """`19:28 UTC`, with the date when it is not `ref`'s day."""
    if at is None:
        return "-"
    if ref is not None and at.date() == ref.date():
        return f"{at:%H:%M} UTC"
    return f"{at:%m-%d %H:%M} UTC"


def build_link(number: int, *, main: bool, job_uuid: str | None, queue: str) -> BuildLink:
    """A build linked to one of its jobs: `main build N` or `build N` of ci,
    `perf-eval build N` on a perf-eval queue."""
    pipeline = config.pipeline_of(queue)
    if pipeline != config.PIPELINE:
        return BuildLink(number, f"{pipeline} build {number}", job_uuid, pipeline)
    return BuildLink(number, f"{'main build' if main else 'build'} {number}", job_uuid)


def build_ref(attempt: JobAttempt) -> Line:
    """The build, linked to the job, and the pull request or branch when it
    is not main."""
    number = attempt.build_number
    main = config.is_main(attempt.branch)
    link = build_link(number, main=main, job_uuid=attempt.job_uuid, queue=attempt.queue)
    if main:
        return (link,)
    pull = _vllm_pull(attempt)
    if pull is not None:
        return (link, Text(" · "), PullLink(pull, f"PR #{pull}"))
    return (link, Text(f" · branch {clip(attempt.branch, 60)}"))


def _vllm_pull(attempt: JobAttempt) -> int | None:
    """The attempt's pull request of vllm-project/vllm; a perf-eval build's
    pull request is of another repository and is not linked."""
    return None if config.is_perf_queue(attempt.queue) else attempt.pull_request


def ended(attempt: JobAttempt) -> str:
    """Exit status, signal reason, and how long the attempt ran (or waited,
    when it never started)."""
    status = f"exit {attempt.exit_status}" if attempt.exit_status is not None else "no exit status"
    if attempt.state is JobState.TIMED_OUT:
        status = "timed out" + (f", exit {attempt.exit_status}" if attempt.exit_status is not None else "")
    if attempt.signal_reason:
        status += f", {clip(attempt.signal_reason, 40)}"
    seconds = duration_seconds(attempt)
    if seconds is not None:
        return f"{status} after {span(seconds)}"
    if attempt.runnable_at is not None and attempt.finished_at is not None:
        waited = (attempt.finished_at - attempt.runnable_at).total_seconds()
        return f"never started: {status} after {span(waited)}"
    return f"never started: {status}"


def job_line(job: Job, *, line: bool = True) -> Line:
    """The build (linked to the job) · pull request or branch · label · exit
    status and duration · node · outcome · the line read."""
    row = job.hit or job.rows[-1]
    attempt = row.attempt
    parts: list[Any] = [
        *build_ref(attempt),
        f" · {clip(attempt.label)} · {ended(attempt)}",
    ]
    if attempt.node:
        parts.append(f" · node {clip(attempt.node, 60)}")
    if job.recovered:
        parts.append(" · recovered by retry")
    elif job.stays_failed:
        parts.append(" · stayed failed")
    if line:
        if row.read_status.value == "not_read":
            parts.append(" · log not read")
        if row.line:
            parts += [" · ", Code(clip(row.line, CODE_LIMIT))]
    return text(*parts)


def look_hint(jobs: Iterable[Job]) -> str | None:
    """What up to 3 failed jobs say, for the "look at" line of K, F and R."""
    hints = []
    hf = False
    for job in list(jobs)[:3]:
        row = job.hit or job.rows[-1]
        if row.signature_class == signatures.HUGGING_FACE or signatures.is_hugging_face(row.line):
            hf = True
        if row.line:
            hints.append(row.line)
        else:
            a = row.attempt
            hints.append(f"exit {a.exit_status}" + (f" {a.signal_reason}" if a.signal_reason else ""))
    if hf:
        return "probably Hugging Face"
    return hints[0] if hints else None


def pool_of_group(grp: str, jobs: Iterable[Job]) -> str:
    return next((j.pool for j in jobs if j.grp == grp), config.OTHER_POOL)


# ---------------------------------------------------------------------------
# Daily P2 lines
# ---------------------------------------------------------------------------

Field = str | Segment | Line | None


def merged(parts: Iterable[Segment]) -> Line:
    """Adjacent texts as one, so a stored line stays small and compares
    equal after a round trip."""
    out: list[Segment] = []
    for part in parts:
        if isinstance(part, Text) and out and isinstance(out[-1], Text):
            out[-1] = Text(out[-1].text + part.text)
        elif not (isinstance(part, Text) and not part.text):
            out.append(part)
    return tuple(out)


def daily(kind: str, *fields: Field) -> Line:
    """A P2 line of the daily message: the kind in bold, then its fields
    (what, where, the key fact, the outcome) separated by ` · `."""
    parts: list[Segment] = [Strong(kind)]
    for item in fields:
        if not item:
            continue
        parts.append(Text(" · "))
        if isinstance(item, str):
            parts.append(Text(item))
        elif isinstance(item, tuple):
            parts.extend(item)
        else:
            parts.append(item)
    return merged(parts)


def job_refs(rows: Iterable[AttemptRow], limit: int = LINKED_JOBS) -> Line:
    """The newest `limit` builds of these attempts, newest first, each
    linked to its newest job there, with its pull request or branch when it
    is not main and how many jobs it had; then how many earlier builds."""
    by_build: dict[int, list[AttemptRow]] = {}
    for row in sorted(rows, key=lambda r: (r.attempt.finished_at or EPOCH, r.job_uuid)):
        by_build.setdefault(row.attempt.build_number, []).append(row)
    builds = sorted(by_build.values(), key=lambda b: (b[-1].attempt.finished_at or EPOCH, b[-1].job_uuid), reverse=True)
    parts: list[Segment] = []
    for build in builds[:limit]:
        a = build[-1].attempt
        main = config.is_main(a.branch)
        if parts:
            parts.append(Text(", "))
        parts.append(build_link(a.build_number, main=main, job_uuid=a.job_uuid, queue=a.queue))
        notes: list[Segment] = []
        if not main:
            pull = _vllm_pull(a)
            notes.append(PullLink(pull, f"PR #{pull}") if pull is not None else Text(f"branch {clip(a.branch, 60)}"))
        jobs = len({row.attempt.label for row in build})
        if jobs > 1:
            notes += [Text(", ")] if notes else []
            notes.append(Text(f"{jobs} jobs"))
        if notes:
            parts += [Text(" ("), *notes, Text(")")]
    if len(builds) > limit:
        parts.append(Text(f" and {plural(len(builds) - limit, 'earlier build')}"))
    return merged(parts)


def exits(rows: Iterable[AttemptRow]) -> str:
    """The exit statuses (and signal reasons) of attempts, most common first."""
    seen = Counter(
        f"exit {r.attempt.exit_status}" + (f" {clip(r.attempt.signal_reason, 40)}" if r.attempt.signal_reason else "")
        for r in rows
    )
    return ", ".join(f"{what} ×{n}" if n > 1 else what for what, n in seen.most_common(3)) + (
        f" and {len(seen) - 3} more" if len(seen) > 3 else ""
    )


def read_line(row: AttemptRow) -> Line:
    """The line read from the attempt's log or job events, as code; `log not
    read` when its log failed to load or was too old to read."""
    if row.line:
        return (Code(clip(row.line, CODE_LIMIT)),)
    if row.read_status.value in ("not_read", "skipped"):
        return (Text("log not read"),)
    return ()


def remember_retries(ctx: Context) -> dict[str, Any]:
    """The passing retry of each pods, never-started or gate-queue attempt
    this evaluation saw recovered, kept for its daily line: failed job uuid
    -> [passing job uuid, when it passed]."""
    kept: dict[str, Any] = ctx.track.setdefault("retries", {})
    for uuid in [
        u
        for u, v in kept.items()
        if not isinstance(v, list) or len(v) < 2 or (parse(v[1]) or ctx.now) < ctx.now - _RETRY_KEEP
    ]:
        del kept[uuid]
    rows = {**ctx.rows, **ctx.perf_rows}
    by_job: dict[tuple[int, str], list[AttemptRow]] = {}
    for row in rows.values():
        by_job.setdefault((row.attempt.build_number, row.attempt.label), []).append(row)
    for passed in ctx.obs.passes:
        if passed.finished_at is None:
            continue
        target = rows.get(passed.retry_source or "")
        if target is None:
            earlier = [
                r
                for r in by_job.get((passed.build_number, passed.label), ())
                if r.attempt.finished_at is not None and r.attempt.finished_at <= passed.finished_at
                and r.attempt.retried is not False
            ]
            target = max(earlier, key=lambda r: (r.attempt.finished_at or EPOCH, r.job_uuid), default=None)
        # Only the pass that recovered it (`facts.annotate` keeps the first).
        if target is None or target.recovered_at != passed.finished_at or target.job_uuid in kept:
            continue
        if (
            target.attempt.started_at is None
            or target.attempt.queue == config.GATE_QUEUE
            or field_signature(target.attempt) is not None
            or target.signature_class == signatures.PODS
        ):
            kept[target.job_uuid] = [passed.job_uuid, passed.finished_at.isoformat()]
    return kept


def retry_ref(ctx: Context, rows: Iterable[AttemptRow]) -> Segment:
    """`retry`, linked to the passing retry of the newest recovered attempt
    among `rows` when its job uuid is known."""
    kept = ctx.track.get("retries", {})
    recovered = sorted(
        (r for r in rows if r.recovered_at is not None),
        key=lambda r: (r.recovered_at or EPOCH, r.job_uuid),
    )
    for row in reversed(recovered):
        entry = kept.get(row.job_uuid)
        if isinstance(entry, list) and entry and isinstance(entry[0], str):
            return BuildLink(row.attempt.build_number, "retry", entry[0], config.pipeline_of(row.attempt.queue))
    return Text("retry")
