"""The facts every rule reads on one good evaluation, plus ledger lines for
messages (pure)."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from alerting.rocm import config, signatures
from alerting.rocm.config import Params
from alerting.rocm.facts import GroupFailure, Job, Result, duration_seconds
from alerting.rocm.findings import text
from alerting.rocm.model import (
    AttemptRow,
    BuildLink,
    Code,
    EngineState,
    EpisodeRow,
    Line,
    Observations,
    PullLink,
    ThreadRow,
    ThreadStatus,
)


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

    def check_lines(self, grp: str) -> list[Line]:
        return [
            text(f"Pass check of build {build} failed to load repeatedly: counted as no pass yet")
            for build, _tries in self.unreadable_checks.get(grp, ())
        ]

    def job_of(self, row: AttemptRow) -> Job | None:
        return self.jobs.get((row.attempt.build_number, row.attempt.label))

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


def unit_segment(job: Job) -> Line:
    attempt = job.first.attempt
    if attempt.pull_request is not None and not job.is_main:
        return (PullLink(attempt.pull_request, f"PR #{attempt.pull_request}"),)
    if job.is_main:
        return text("main")
    return text(f"branch {attempt.branch}")


def group_label(grp: str) -> str:
    return grp


def job_line(job: Job, *, line: bool = True) -> Line:
    """`build N` (linked to the job) · unit · exit/signal · duration · node ·
    signature or hint."""
    row = job.hit or job.rows[-1]
    attempt = row.attempt
    parts: list[Any] = [
        BuildLink(attempt.build_number, f"build {attempt.build_number}", attempt.job_uuid),
        " · ",
        *unit_segment(job),
        f" · {job.grp}",
        f" · exit {attempt.exit_status if attempt.exit_status is not None else '-'}",
    ]
    if attempt.signal_reason:
        parts.append(f" ({attempt.signal_reason})")
    seconds = duration_seconds(attempt)
    parts.append(f" · {int(seconds // 60)} min" if seconds is not None else " · never started")
    if attempt.node:
        parts.append(f" · {attempt.node}")
    if job.recovered:
        parts.append(" · recovered by retry")
    elif job.stays_failed:
        parts.append(" · stayed failed")
    if line:
        if row.signature:
            parts.append(f" · {row.signature}")
        elif row.read_status.value == "not_read":
            parts.append(" · not read")
        if row.line:
            parts += [" ", Code(row.line)]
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
