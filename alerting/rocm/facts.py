"""What one evaluation knows about jobs and groups (pure).

From the attempts ledger and this evaluation's reads: the signature of each
attempt (log line, job event or Buildkite fields), whether a job stays
failed (its last automatic attempt failed, from the job's own retry rules),
whether an automatic retry recovered it, and which builds failed or passed
each group.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Any

from alerting.rocm import config, signatures
from alerting.rocm.model import (
    AttemptRow,
    GroupResultRow,
    JobAttempt,
    JobState,
    Observations,
    PassCheck,
    ReadStatus,
    RetryRule,
)

# An automatic retry is created when the attempt finishes; past this, a job
# whose retry rule matched but shows no retry is taken as stayed failed.
RETRY_WAIT = timedelta(minutes=10)
# An automatic retry that never shows (its build was canceled before the
# retry started, so no span or Fivetran row exists) is taken as never run
# once its build has finished for this long (spans arrive within it), or,
# when the build's state cannot be read, this long after the attempt it
# retried. A retry that fails later still joins the job as its last attempt.
RETRY_SETTLE = timedelta(minutes=15)
RETRY_UNSEEN = timedelta(hours=12)
# From when a build's passes were first read, they wait this long for the
# build's other shards (a group's shards end within 15 minutes of each other)
# or for a good evaluation to take them.
SHARDS_KEEP = timedelta(hours=2)
# A sharded build already taken is skipped this long: the span read overlaps
# the previous one by 10 minutes, and a shard read again alone would wait.
DONE_KEEP = timedelta(minutes=15)
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
# A job counted for rule I without a read (a stand-in) ends this fast.
STAND_IN_SECONDS = 45
GPU_FAULT_EXITS = frozenset({134, 135, 139})
_INTS = re.compile(r"-?\d+")

NEVER_STARTED = "never_started"
LOST_AGENT = "lost_agent"
CHECKOUT = "checkout"
GPU_FAULT = "gpu_fault"
RAN = "ran"


def source_of(attempt: JobAttempt) -> str:
    """Main, one pull-request author (a fork's `owner:` branch prefix), or one
    other branch."""
    if config.is_main(attempt.branch):
        return "main"
    if ":" in attempt.branch:
        return "author:" + attempt.branch.split(":", 1)[0]
    if attempt.pull_request is not None:
        return "branch:" + attempt.branch
    return "branch:" + attempt.branch


def kind_of(attempt: JobAttempt) -> str:
    if attempt.started_at is None:
        return NEVER_STARTED
    if attempt.exit_status == -1:
        return LOST_AGENT
    if attempt.exit_status == 128:
        return CHECKOUT
    if attempt.exit_status in GPU_FAULT_EXITS:
        return GPU_FAULT
    return RAN


def ignored(attempt: JobAttempt) -> bool:
    return attempt.soft_failed or attempt.signal_reason == "CANCEL"


def field_signature(attempt: JobAttempt) -> str | None:
    """The two field rows: a pod that never started, and containers that
    never connected. No read needed."""
    if attempt.started_at is None and (
        attempt.exit_status == -1 or attempt.signal_reason == "STACK_ERROR"
    ):
        return signatures.POD_NEVER_STARTED
    if attempt.signal_reason == "PROCESS_RUN_ERROR":
        return signatures.CONTAINERS_NEVER_CONNECTED
    return None


def duration_seconds(attempt: JobAttempt) -> float | None:
    if attempt.started_at is None or attempt.finished_at is None:
        return None
    return (attempt.finished_at - attempt.started_at).total_seconds()


def is_amd_cpu(row: AttemptRow) -> bool:
    return row.attempt.queue == config.GATE_QUEUE


# ---------------------------------------------------------------------------
# Retry rules
# ---------------------------------------------------------------------------


def _exit_ok(text: str | None, status: int | None) -> bool:
    if text is None or text.strip() == "*":
        return True
    values = {int(v) for v in _INTS.findall(text)}
    return status is not None and status in values


def _signal_ok(text: str | None, reason: str | None) -> bool:
    if text is None or text.strip() == "*":
        return True
    if text.strip().lower() == "none":
        return reason is None
    return reason is not None and reason.lower() == text.strip().lower()


def rule_matches(attempt: JobAttempt, used: int) -> bool | None:
    """Whether an automatic retry rule of the job covers this attempt with
    retries left; None when the rules are not known."""
    if attempt.retry_rules is None:
        return None
    return any(_covers(rule, attempt, used) for rule in attempt.retry_rules)


def _covers(rule: RetryRule, attempt: JobAttempt, used: int) -> bool:
    if rule.exit_status is None and rule.signal_reason is None:
        return False
    if not _exit_ok(rule.exit_status, attempt.exit_status):
        return False
    if not _signal_ok(rule.signal_reason, attempt.signal_reason):
        return False
    return rule.limit is None or used < rule.limit


def _retried_automatically(
    row: AttemptRow, index: int, rows: Sequence[AttemptRow], now: datetime
) -> bool | None:
    """True: Buildkite retried this attempt automatically; False: it did not
    (and will not); None: not known yet."""
    attempt = row.attempt
    followed = attempt.retried is True or index + 1 < len(rows) or row.recovered_at is not None
    covered = rule_matches(attempt, index)
    if followed:
        if attempt.retry_type:
            return attempt.retry_type == "automatic"
        if attempt.retried is False:
            # Buildkite had not retried it when it was read: a later attempt
            # is a manual retry.
            return False
        return covered is not False
    finished = attempt.finished_at or now
    if covered:
        return None if now - finished < RETRY_WAIT else False
    if covered is None and row.enriched_at is None and now - finished < RETRY_WAIT:
        return None
    return False


# ---------------------------------------------------------------------------
# Jobs
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Job:
    """One step of one build: its failed or never-started attempts."""

    rows: tuple[AttemptRow, ...]
    # The last automatic attempt, once known.
    hit: AttemptRow | None
    # True: the last automatic attempt failed; None: a retry may still come;
    # False: recovered, or the retry never ran (RETRY_SETTLE, RETRY_UNSEEN).
    stays_failed: bool | None
    # An automatic retry passed.
    recovered: bool
    # Some later attempt passed (an automatic or a manual retry).
    passed_later: bool

    @property
    def first(self) -> AttemptRow:
        return self.rows[0]

    @property
    def key(self) -> tuple[int, str]:
        return (self.first.attempt.build_number, self.first.attempt.label)

    @property
    def grp(self) -> str:
        return self.first.grp

    @property
    def pool(self) -> str:
        return self.first.pool

    @property
    def unit(self) -> str:
        return self.first.unit

    @property
    def is_main(self) -> bool:
        return self.first.is_main

    @property
    def build_number(self) -> int:
        return self.first.attempt.build_number

    @property
    def source(self) -> str:
        return source_of(self.first.attempt)

    @property
    def known_at(self) -> datetime | None:
        """When the job was known to stay failed: its last automatic
        attempt's finish."""
        if self.stays_failed and self.hit is not None:
            return self.hit.attempt.finished_at
        return None

    @property
    def recovered_at(self) -> datetime | None:
        return max((r.recovered_at for r in self.rows if r.recovered_at), default=None)


def _unseen_retry(rows: Sequence[AttemptRow], index: int) -> bool:
    return index + 1 == len(rows) and rows[index].recovered_at is None


def jobs_of(
    rows: Iterable[AttemptRow],
    now: datetime,
    done: Mapping[int, datetime] | None = None,
) -> dict[tuple[int, str], Job]:
    """Jobs by (build, label). `done`: builds known finished, and when."""
    chains: dict[tuple[int, str], list[AttemptRow]] = defaultdict(list)
    for row in rows:
        if row.attempt.finished_at is None:
            continue
        chains[(row.attempt.build_number, row.attempt.label)].append(row)
    out = {}
    for key, chain in chains.items():
        chain.sort(key=lambda r: (r.attempt.finished_at, r.job_uuid))
        out[key] = _job(tuple(chain), now, done or {})
    return out


def waiting_for_retry(jobs: Iterable[Job], now: datetime) -> set[int]:
    """Builds of jobs whose automatic retry has not shown after RETRY_WAIT:
    their state says whether the retry can still come."""
    out = set()
    for job in jobs:
        last = job.rows[-1]
        finished = last.attempt.finished_at or now
        if (
            job.stays_failed is None
            and _unseen_retry(job.rows, len(job.rows) - 1)
            and now - finished >= RETRY_WAIT
        ):
            out.add(job.build_number)
    return out


def _job(rows: tuple[AttemptRow, ...], now: datetime, done: Mapping[int, datetime]) -> Job:
    hit: AttemptRow | None = None
    stays: bool | None = None
    for index, row in enumerate(rows):
        auto = _retried_automatically(row, index, rows, now)
        if auto is True:
            if _unseen_retry(rows, index):
                ended = done.get(row.attempt.build_number)
                if (ended is not None and now - ended >= RETRY_SETTLE) or (
                    now - (row.attempt.finished_at or now) >= RETRY_UNSEEN
                ):
                    stays = False
            continue
        if auto is False:
            hit, stays = row, True
        break
    last = rows[-1]
    recovered = (
        hit is None
        and last.recovered_at is not None
        and _retried_automatically(last, len(rows) - 1, rows, now) is True
    )
    if recovered:
        stays = False
    return Job(
        rows=rows,
        hit=hit,
        stays_failed=stays,
        recovered=recovered,
        passed_later=any(r.recovered_at is not None for r in rows),
    )


# ---------------------------------------------------------------------------
# Annotation: signatures, recoveries, stays failed
# ---------------------------------------------------------------------------


def annotate(rows: Mapping[str, AttemptRow], obs: Observations) -> dict[str, AttemptRow]:
    """Rows this evaluation's reads change: signatures from logs and job
    events, field rows, and recoveries from passes. By job uuid."""
    out: dict[str, AttemptRow] = {}

    def current(uuid: str) -> AttemptRow | None:
        return out.get(uuid) or rows.get(uuid)

    for read in obs.logs:
        row = current(read.job_uuid)
        if row is None or not read.ok or read.excerpt is None:
            continue
        matches = signatures.match_log(row.attempt, read.excerpt)
        posting = signatures.first_posting(matches)
        if posting is not None:
            row = replace(row, signature=posting.name, signature_class=posting.cls, line=posting.line)
        elif signatures.failed_before_tests(row.attempt, read.excerpt):
            row = replace(
                row,
                signature=signatures.PRE_TEST_STOP,
                signature_class=signatures.HARDWARE,
                line=signatures.hint(read.excerpt, matches),
            )
        else:
            row = replace(
                row, signature=None, signature_class=None, line=signatures.hint(read.excerpt, matches)
            )
        out[row.job_uuid] = row
    for events in obs.events:
        row = current(events.job_uuid)
        if row is None:
            continue
        posting = signatures.first_posting(signatures.match_events(row.attempt, events.texts))
        if posting is not None and row.signature in (None, signatures.POD_NEVER_STARTED):
            out[row.job_uuid] = replace(
                row, signature=posting.name, signature_class=posting.cls, line=posting.line
            )
    for uuid in list(rows) + [u for u in out if u not in rows]:
        row = current(uuid)
        if row is None or row.signature is not None:
            continue
        name = field_signature(row.attempt)
        if name is not None:
            out[uuid] = replace(row, signature=name, signature_class=signatures.PODS)
    by_job: dict[tuple[int, str], list[AttemptRow]] = defaultdict(list)
    by_uuid_source: dict[str, AttemptRow] = {}
    for uuid in rows:
        row = current(uuid)
        if row is not None:
            by_job[(row.attempt.build_number, row.attempt.label)].append(row)
            by_uuid_source[uuid] = row
    for passed in obs.passes:
        if passed.finished_at is None:
            continue
        target = by_uuid_source.get(passed.retry_source or "")
        if target is None:
            earlier = [
                r
                for r in by_job.get((passed.build_number, passed.label), ())
                # A job Buildkite shows as not retried was not recovered: the
                # pass is a parallel sibling's (one label, several jobs).
                if r.attempt.finished_at is not None and r.attempt.finished_at <= passed.finished_at
                and r.attempt.retried is not False
            ]
            target = max(earlier, key=lambda r: r.attempt.finished_at or passed.finished_at, default=None)  # type: ignore[arg-type, return-value]
        if target is not None and target.recovered_at is None:
            row = current(target.job_uuid) or target
            out[target.job_uuid] = replace(row, recovered_at=passed.finished_at)
    return out


def with_stays_failed(
    rows: Mapping[str, AttemptRow], jobs: Iterable[Job]
) -> dict[str, AttemptRow]:
    """Rows whose stored `stays_failed` differs from what the jobs say."""
    out = {}
    for job in jobs:
        for row in job.rows:
            value = job.stays_failed if (job.hit is None or row is job.hit) else None
            if row.job_uuid in rows and rows[row.job_uuid].stays_failed != value:
                out[row.job_uuid] = replace(rows[row.job_uuid], stays_failed=value)
    return out


# ---------------------------------------------------------------------------
# Group results
# ---------------------------------------------------------------------------


def counts_for_tests(job: Job) -> bool | None:
    """Whether a job that stayed failed may have run its tests (rule K for a
    GPU test group); None while its log is still to be read."""
    hit = job.hit
    if hit is None:
        return None
    attempt = hit.attempt
    kind = kind_of(attempt)
    if kind in (NEVER_STARTED, LOST_AGENT, CHECKOUT):
        return False
    if attempt.signal_reason == "PROCESS_RUN_ERROR":
        return False
    if hit.read_status is ReadStatus.PENDING:
        return None
    return not signatures.tests_never_ran(hit.signature)


@dataclass(frozen=True)
class GroupFailure:
    grp: str
    build_number: int
    unit: str
    is_main: bool
    source: str
    pool: str
    at: datetime
    tests_ran: bool
    amd_cpu: bool
    jobs: tuple[Job, ...]


def group_failures(jobs: Iterable[Job]) -> dict[tuple[str, int], GroupFailure]:
    """Builds on which a group ended failed, at the finish of the first job
    of the group that stayed failed. For a GPU test group `tests_ran` says
    whether any such job may have run its tests; amd-cpu groups count every
    job that stayed failed."""
    by: dict[tuple[str, int], list[Job]] = defaultdict(list)
    for job in jobs:
        if job.stays_failed and job.hit is not None and not ignored(job.hit.attempt):
            by[(job.grp, job.build_number)].append(job)
    out = {}
    for (grp, build), members in by.items():
        amd_cpu = is_amd_cpu(members[0].first)
        settled = [(j, True if amd_cpu else counts_for_tests(j)) for j in members]
        countable = [j for j, ran in settled if ran]
        other = [j for j, ran in settled if ran is False]
        chosen = countable or other
        if not chosen:
            continue
        first = min(chosen, key=lambda j: j.known_at or j.first.attempt.finished_at)  # type: ignore[arg-type, return-value]
        at = first.known_at
        assert at is not None
        out[(grp, build)] = GroupFailure(
            grp=grp,
            build_number=build,
            unit=first.unit,
            is_main=first.is_main,
            source=first.source,
            pool=first.pool,
            at=at,
            tests_ran=bool(countable),
            amd_cpu=amd_cpu,
            jobs=tuple(sorted(members, key=lambda j: j.known_at or at)),
        )
    return out


def failure_rows(failures: Iterable[GroupFailure]) -> list[GroupResultRow]:
    return [
        GroupResultRow(
            grp=f.grp,
            build_number=f.build_number,
            unit=f.unit,
            is_main=f.is_main,
            result="failed",
            tests_ran=f.tests_ran,
            at=f.at,
        )
        for f in failures
    ]


@dataclass(frozen=True)
class SeenPass:
    """A group's pass on one build, from its jobs' pass spans: every shard
    of a `Shard k/N` group passed, or the one job of any other group."""

    grp: str
    build_number: int
    unit: str
    is_main: bool
    at: datetime


def _time(value: Any) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value))
    except ValueError:
        return None


def remember_passes(
    memory: Mapping[str, Any],
    passes: Iterable[JobAttempt],
    now: datetime,
    look_back: timedelta,
    *,
    good: bool,
) -> tuple[dict[str, Any], list[SeenPass]]:
    """The pass spans kept between evaluations (a span is read once, with
    a short overlap). `seen`: each (group, build)'s passed shards, until all
    N passed and a good evaluation took the pass, or `SHARDS_KEEP` after
    they were first read (so a catch-up read of old spans still counts).
    `newest`: each group's newest pass and newest main pass in the
    look-back, for every group in scope, failing or not. `done`: sharded
    builds taken, for `DONE_KEEP`. `since`: the oldest pass the memory has
    read, or when it began. Returns the memory and the complete passes,
    which a good evaluation takes out of `seen`."""
    seen: dict[str, dict[str, Any]] = {
        k: dict(v) for k, v in dict(memory.get("seen") or {}).items() if isinstance(v, dict)
    }
    newest: dict[str, dict[str, Any]] = {
        k: dict(v) for k, v in dict(memory.get("newest") or {}).items() if isinstance(v, dict)
    }
    done = {str(k): str(v) for k, v in dict(memory.get("done") or {}).items()}
    horizon = now - look_back
    since = _time(memory.get("since"))
    for passed in passes:
        if passed.finished_at is None or not config.in_scope(
            pipeline=passed.pipeline, queue=passed.queue, step_key=passed.step_key
        ):
            continue
        shard = config.shard_of(passed.label)
        if shard is None and config.is_shard(passed.label):
            continue  # "Shard 2" without its total: only a pass check decides.
        index, total = shard or (1, 1)
        grp = config.group_of(label=passed.label, queue=passed.queue, step_key=passed.step_key)
        if f"{grp}|{passed.build_number}" in done or passed.finished_at < horizon:
            continue
        if since is None or (not memory.get("since") and passed.finished_at < since):
            since = min(passed.finished_at, now)
        entry = seen.setdefault(
            f"{grp}|{passed.build_number}",
            {
                "grp": grp,
                "build": passed.build_number,
                "unit": config.unit_of(
                    branch=passed.branch, build_number=passed.build_number, pull_request=passed.pull_request
                ),
                "main": config.is_main(passed.branch),
                "n": total,
                "shards": {},
                "first": now.isoformat(),
            },
        )
        entry["n"] = max(int(entry.get("n") or 1), total)
        shards = dict(entry.get("shards") or {})
        at = passed.finished_at.isoformat()
        shards[str(index)] = max(str(shards.get(str(index)) or at), at)
        entry["shards"] = shards
    complete: list[SeenPass] = []
    for key, entry in list(seen.items()):
        times = [t for t in (_time(v) for v in dict(entry.get("shards") or {}).values()) if t is not None]
        if not times or (_time(entry.get("first")) or EPOCH) < now - SHARDS_KEEP:
            del seen[key]
            continue
        if len(times) < int(entry.get("n") or 1):
            continue
        got = SeenPass(str(entry["grp"]), int(entry["build"]), str(entry["unit"]), bool(entry["main"]), max(times))
        complete.append(got)
        kept = newest.setdefault(got.grp, {})
        for kind in ("pass", "main") if got.is_main else ("pass",):
            old = kept.get(kind)
            if not isinstance(old, list) or (_time(old[1]) or EPOCH) < got.at:
                kept[kind] = [got.build_number, got.at.isoformat(), got.unit]
        if good:
            del seen[key]
            if int(entry.get("n") or 1) > 1:
                done[key] = now.isoformat()
    done = {k: v for k, v in done.items() if (_time(v) or EPOCH) >= now - DONE_KEEP}
    for grp, kept in list(newest.items()):
        for kind in ("pass", "main"):
            old = kept.get(kind)
            if not isinstance(old, list) or len(old) < 3 or (_time(old[1]) or EPOCH) < horizon:
                kept.pop(kind, None)
        if not kept:
            del newest[grp]
    began = (since or now).isoformat()
    return {"seen": seen, "newest": newest, "done": done, "since": began}, complete


def newest_passes(newest: Mapping[str, Any], groups: Iterable[str]) -> list[SeenPass]:
    """The remembered newest pass and newest main pass of `groups`."""
    out = []
    for grp in groups:
        kept = newest.get(grp)
        for kind in ("pass", "main"):
            entry = kept.get(kind) if isinstance(kept, dict) else None
            at = _time(entry[1]) if isinstance(entry, list) and len(entry) >= 3 else None
            if entry is not None and at is not None:
                unit = str(entry[2])
                out.append(SeenPass(grp, int(entry[0]), unit, unit.startswith("main:"), at))
    return out


def pass_results(
    obs: Observations,
    jobs: Mapping[tuple[int, str], Job],
    relevant: set[str],
    checks: Mapping[int, PassCheck],
    *,
    ledger: bool = True,
    pending: frozenset[str] = frozenset(),
    seen: Sequence[SeenPass] = (),
) -> list[GroupResultRow]:
    """Passes of groups that have a failure in the look-back. A build passes
    a group when every job of the group on it has finished, at least one
    passed and none stands failed. With a pass check that is read from
    Buildkite, each job by its latest attempt, for every group of the
    checked steps, also when the pass that asked for the check was read on
    an earlier evaluation (and for a group whose failure is not settled
    yet: `pending`). From pass spans (`seen`, `remember_passes`): a group of
    one job when it passed, a `Shard k/N` group once all N shards passed,
    and each group's remembered newest passes, so a pass read before the
    group's failure counts. `ledger` is False on an evaluation that is not
    good: its ledger may be missing rows, so only checks count then."""
    out: dict[tuple[str, int], GroupResultRow] = {}

    def put(grp: str, build_number: int, unit: str, is_main: bool, at: datetime) -> None:
        key = (grp, build_number)
        if key not in out or out[key].at < at:
            out[key] = GroupResultRow(
                grp=grp,
                build_number=build_number,
                unit=unit,
                is_main=is_main,
                result="passed",
                tests_ran=True,
                at=at,
            )

    for check in checks.values():
        members: dict[str, list[JobAttempt]] = defaultdict(list)
        for j in check.jobs:
            if j.retried is True or not config.in_scope(
                pipeline=j.pipeline, queue=j.queue, step_key=j.step_key
            ):
                continue
            members[config.group_of(label=j.label, queue=j.queue, step_key=j.step_key)].append(j)
        for grp, jobs_of_grp in members.items():
            if grp not in relevant and grp not in pending:
                continue
            if any(not j.state.terminal or j.failed for j in jobs_of_grp):
                continue
            done = [j for j in jobs_of_grp if j.state is JobState.PASSED and j.finished_at]
            if done:
                of = done[0]
                put(
                    grp,
                    of.build_number,
                    config.unit_of(branch=of.branch, build_number=of.build_number, pull_request=of.pull_request),
                    config.is_main(of.branch),
                    max(j.finished_at for j in done if j.finished_at),
                )
    if not ledger:
        return list(out.values())
    standing: dict[tuple[str, int], bool] = defaultdict(bool)
    for job in jobs.values():
        if job.stays_failed and not job.passed_later:
            standing[(job.grp, job.build_number)] = True
    for p in seen:
        if p.grp in relevant and not standing[(p.grp, p.build_number)]:
            put(p.grp, p.build_number, p.unit, p.is_main, p.at)
    return list(out.values())


@dataclass(frozen=True)
class Result:
    """One result of a group, failure or pass, in time order."""

    at: datetime
    passed: bool
    unit: str
    is_main: bool
    build_number: int
    tests_ran: bool
    failure: GroupFailure | None = None


def results_by_group(
    failures: Iterable[GroupFailure], passes: Iterable[GroupResultRow]
) -> dict[str, list[Result]]:
    out: dict[str, list[Result]] = defaultdict(list)
    for f in failures:
        out[f.grp].append(
            Result(f.at, False, f.unit, f.is_main, f.build_number, f.tests_ran, f)
        )
    for p in passes:
        if p.result == "passed":
            out[p.grp].append(Result(p.at, True, p.unit, p.is_main, p.build_number, True))
    for items in out.values():
        # A failure and a pass at one moment: the pass comes after.
        items.sort(key=lambda r: (r.at, r.passed))
    return out
