"""Rules on waiting and starting: Q (gate queue), H (main held), S (nothing
starts), S per pool (pool stopped), and A, B, C (GPU capacity) (pure).

The perf-eval pools (`config.PERF_POOLS`) get S per pool and A only, at P1,
both in one `pool:<pool>` thread: their jobs wait hours on a normal night,
so B and C do not apply, and no merge waits on them. Their scans are not
required reads: when one fails, their A and S per pool hold as they stand
until the queue is scanned completely again, and a queue that cannot be
scanned for 60 minutes is a P2 line (`scan_lines`)."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from alerting.rocm import config, pools
from alerting.rocm.context import CODE_LIMIT, Context, build_link, clip, daily, utc
from alerting.rocm.engine import scan_outcomes
from alerting.rocm.findings import Finding, hhmm, iso, lines_from, minutes, parse, plural, text
from alerting.rocm.model import BuildLink, Code, JobAttempt, JobState, Line, Segment, Text, Tier

_REFRESH = "refresh-rocm-base-amd"
_LIMIT_MINUTES = 540


@dataclass(frozen=True)
class Waiting:
    job_uuid: str
    queue: str
    runnable_at: datetime
    build_number: int | None = None
    branch: str | None = None
    label: str | None = None


def waiting_now(ctx: Context) -> list[Waiting]:
    """`ci` jobs waiting on ROCm queues and perf-eval jobs on perf-eval
    queues: this evaluation's scans, and the last scan of queues not scanned
    now (entries kept before builds, branches and labels were have none)."""
    scanned = {scan.queue for scan in ctx.obs.waiting}
    out = []
    for scan in ctx.obs.waiting:
        for job in scan.jobs:
            if config.watched(pipeline=job.pipeline, queue=job.queue) and job.runnable_at:
                out.append(
                    Waiting(job.job_uuid, job.queue, job.runnable_at, job.build_number, job.branch, job.label)
                )
    stored = ctx.state.state.waiting.get("jobs", {})
    if isinstance(stored, dict):
        for uuid, entry in stored.items():
            if not isinstance(entry, (list, tuple)) or len(entry) < 2 or entry[0] in scanned:
                continue
            runnable = parse(entry[1])
            if runnable is not None:
                build, branch, label = [*entry[2:5], None, None, None][:3]
                out.append(
                    Waiting(
                        uuid,
                        str(entry[0]),
                        runnable,
                        build if isinstance(build, int) else None,
                        branch if isinstance(branch, str) else None,
                        label if isinstance(label, str) else None,
                    )
                )
    return out


def current_queues(ctx: Context) -> set[str]:
    """Queues whose last scan, on this evaluation or an earlier one (GPU
    queues are scanned every 10 minutes), was complete: not failed, not
    deferred and not cut by the page cap. On a good evaluation only a
    perf-eval scan can have failed or been deferred."""
    stored = ctx.state.state.waiting.get("complete")
    complete = dict(stored) if isinstance(stored, dict) else {}
    complete.update(scan_outcomes(ctx.obs))
    return {queue for queue, ok in complete.items() if ok is True}


def _stale(pool: str, current: set[str]) -> bool:
    """A perf-eval pool whose queue was not scanned completely last time:
    the jobs kept from an earlier scan would keep ageing."""
    return config.is_perf(pool) and any(
        queue not in current for queue, of in config.PERF_QUEUES.items() if of == pool
    )


def _as_they_stand(ctx: Context, rules: Iterable[str], pool: str) -> list[Finding]:
    """The pool's open episodes of these rules, unchanged: nothing fires,
    rises, ends or is reworded until its queue is scanned completely."""
    out = []
    for rule in rules:
        ep = ctx.open.get((rule, pool))
        if ep is None:
            continue
        out.append(
            Finding(
                rule=rule,
                subject=pool,
                key=str(ep.details.get("key") or f"pool:{pool}"),
                tier=ep.tier,
                at=ep.last_evidence_at,
                holds=True,
                started_at=ep.started_at,
                title=str(ep.details.get("title") or ""),
                lines=lines_from(ep.details.get("lines")),
                pool=pool,
            )
        )
    return out


def linkable(waits: list[Waiting]) -> Waiting:
    """The first of `waits` (oldest first) whose build is known, so the
    message can link it; else the first."""
    return next((w for w in waits if w.build_number), waits[0])


def lead_wait(lead: Waiting, oldest: Waiting, now: datetime) -> Line:
    """The first line of a waiting alert. `lead` is the oldest wait whose
    build is known; a wait kept from before builds were stored has none, so
    when it is not the longest wait the line says so."""
    label = "Longest wait: " if lead is oldest else "Oldest linked wait: "
    return text(label, *waiting_ref(lead, now))


def waiting_ref(w: Waiting, now: datetime) -> Line:
    """A waiting job: its build (linked to the job when the build is known),
    branch and label when known, queue, and how long it has waited."""
    parts: list[Segment] = []
    if w.build_number:
        main = w.branch is not None and config.is_main(w.branch)
        parts.append(build_link(w.build_number, main=main, job_uuid=w.job_uuid, queue=w.queue))
        if w.branch and not main:
            parts.append(Text(f" · {clip(w.branch, 60)}"))
    else:
        parts.append(Text("a job"))
    if w.label:
        parts.append(Text(f" · {clip(w.label)}"))
    parts.append(
        Text(f" · {w.queue} · waiting {minutes(now - w.runnable_at)} min (runnable since {hhmm(w.runnable_at)})")
    )
    return tuple(parts)


def update_starts(ctx: Context) -> dict[str, Any]:
    """The last job start per pool (any pipeline) and the last ROCm GPU start
    of `ci` (never one on a perf-eval queue), kept between evaluations."""
    track: dict[str, Any] = ctx.track.setdefault("starts", {})
    track.setdefault("since", ctx.now.isoformat())
    pools_last: dict[str, Any] = track.setdefault("pools", {})

    def seen(pool: str, at: datetime, pipeline: str | None) -> None:
        if at > ctx.now:
            return
        before = parse(pools_last.get(pool))
        if before is None or at > before:
            pools_last[pool] = at.isoformat()
        if pipeline == config.PIPELINE and not config.is_perf(pool):
            before = parse(track.get("ci_gpu"))
            if before is None or at > before:
                track["ci_gpu"] = at.isoformat()

    for start in ctx.obs.starts:
        if config.is_gpu_queue(start.queue):
            seen(config.pool_of(start.queue), start.started_at, start.pipeline)
    for agent in ctx.obs.running:
        gpu = [q for q in agent.queues if config.is_gpu_queue(q)]
        if gpu:
            seen(config.pool_of(gpu[0]), agent.first_seen, agent.pipeline)
    return track


# ---------------------------------------------------------------------------
# Q
# ---------------------------------------------------------------------------


def q_findings(ctx: Context, waiting: list[Waiting]) -> list[Finding]:
    p, now = ctx.p, ctx.now
    gate = sorted(
        (w for w in waiting if w.queue == config.GATE_QUEUE), key=lambda w: w.runnable_at
    )
    long = [w for w in gate if now - w.runnable_at > p.q_p1]
    ep = ctx.open.get(("Q", "amd-cpu"))
    holds = bool(long)
    if not holds and ep is None:
        return []
    oldest = long[0] if long else None
    tier = None
    at = now
    if oldest is not None:
        wait = now - oldest.runnable_at
        tier = Tier.P0 if wait > p.q_p0 else Tier.P1
        at = oldest.runnable_at + (p.q_p0 if tier is Tier.P0 else p.q_p1)
    lines: list[Line] = []
    if oldest is not None:
        lead = linkable(long)
        lines.append(lead_wait(lead, oldest, now))
        lines.append(
            text(
                f"{plural(len(long), 'ci job')} on amd-cpu waiting over {minutes(p.q_p1)} min;"
                f" the longest has waited {minutes(now - oldest.runnable_at)} min."
                " No gate agent is taking work: bring the gate agents back."
            )
        )
        lines += [waiting_ref(w, now) for w in long[:5] if w is not lead][:4]
    return [
        Finding(
            rule="Q",
            subject="amd-cpu",
            key="pipeline",
            tier=tier,
            at=at,
            holds=holds,
            started_at=(oldest.runnable_at + p.q_p1) if oldest else (ep.started_at if ep else now),
            title="look at the gate agents: ci jobs wait on the gate queue (amd-cpu)",
            lines=tuple(lines),
            end_at=None if holds else now,
            end_reason=None if holds else "no ci job on amd-cpu waits over 60 minutes",
        )
    ]


# ---------------------------------------------------------------------------
# H
# ---------------------------------------------------------------------------


def _main_gate(ctx: Context) -> list[JobAttempt]:
    return [
        j
        for j in ctx.obs.gate_jobs
        if j.step_key == _REFRESH and config.is_main(j.branch)
    ]


def _running(j: JobAttempt) -> bool:
    return j.started_at is not None and j.finished_at is None and not j.state.terminal


def _held(
    gate: list[JobAttempt], now: datetime, after: timedelta
) -> list[tuple[datetime, int, list[JobAttempt]]]:
    """Main builds whose gate job was created `after` ago or earlier and has
    no finished attempt, oldest first."""
    by_build: dict[int, list[JobAttempt]] = defaultdict(list)
    for j in gate:
        by_build[j.build_number].append(j)
    held = []
    for build, attempts in by_build.items():
        created = min((a.created_at for a in attempts if a.created_at), default=None)
        if created is None or now - created < after:
            continue
        if any(a.finished_at is not None or a.state.terminal for a in attempts):
            continue
        held.append((created, build, attempts))
    return sorted(held, key=lambda h: (h[0], h[1]))


def _gate_log_view(ctx: Context, ep: Any) -> dict[str, Any] | None:
    """What the running gate job's log showed: this evaluation's read, else
    the last read kept in the episode."""
    log = ctx.obs.gate_log
    if log is not None and log.ok and log.excerpt is not None:
        return {
            "job": log.job_uuid,
            "section": log.excerpt.last_section,
            "last": log.excerpt.tail[-1][:120] if log.excerpt.tail else "",
            "last_at": log.excerpt.last_line_at.isoformat() if log.excerpt.last_line_at else None,
        }
    kept = ep.details.get("gate_log") if ep is not None else None
    return dict(kept) if isinstance(kept, dict) else None


def h_findings(ctx: Context) -> list[Finding]:
    p, now = ctx.p, ctx.now
    gate = _main_gate(ctx)
    held = _held(gate, now, p.h_after)
    ep = ctx.open.get(("H", "main"))
    seen_log = _gate_log_view(ctx, ep)
    holds = bool(held)
    if not holds and ep is None:
        return []
    lines: list[Line] = []
    probably = None
    if held:
        created, build, attempts = held[0]
        probably = _probably(ctx, build, attempts, gate, seen_log)
        job = min(attempts, key=lambda a: (a.created_at or created, a.job_uuid))
        lines.append(
            text(
                "Main build ",
                BuildLink(build, f"{build}", job.job_uuid),
                f"'s gate job ({clip(job.label)}) has not finished {minutes(now - created)} min after it was"
                f" created at {hhmm(created)}.",
            )
        )
        lines.append(text(f"Probably: {probably}"))
        lines.append(
            text(
                "Held: "
                + ", ".join(f"build {b} ({minutes(now - c)} min)" for c, b, _ in held[:10])
            )
        )
    return [
        Finding(
            rule="H",
            subject="main",
            key="pipeline",
            tier=Tier.P1 if holds or ep else None,
            at=held[0][0] + p.h_after if held else now,
            holds=holds,
            started_at=held[0][0] + p.h_after if held else (ep.started_at if ep else now),
            title=f"look at the gate: main held behind its gate job ({plural(len(held), 'build')})",
            lines=tuple(lines),
            end_at=None if holds else now,
            end_reason=None if holds else "no main build held 60+ minutes",
            details={
                "probably": probably,
                "running": _running_uuid(gate),
                **({"gate_log_at": now.isoformat()} if ctx.obs.gate_log is not None else {}),
                **({"gate_log": seen_log} if seen_log is not None else {}),
            },
        )
    ]


def _running_uuid(gate: list[JobAttempt]) -> str | None:
    running = [j for j in gate if _running(j)]
    return min(running, key=lambda j: j.started_at).job_uuid if running else None  # type: ignore[arg-type, return-value]


def _probably(
    ctx: Context,
    build: int,
    attempts: list[JobAttempt],
    gate: list[JobAttempt],
    log: dict[str, Any] | None,
) -> str:
    now = ctx.now
    held_created = min(a.created_at for a in attempts if a.created_at)
    running = sorted((j for j in gate if _running(j)), key=lambda j: j.started_at)  # type: ignore[arg-type, return-value]
    later = {
        j.build_number
        for j in gate
        if j.build_number > build
        and j.state is JobState.PASSED
        and j.finished_at is not None
        and (j.created_at is None or j.created_at > held_created)
    }
    if later and not any(_running(a) for a in attempts):
        return f"Only build {build} is stuck: {len(later)} later main builds have passed the gate step"
    if running:
        job = running[0]
        assert job.started_at is not None
        took = minutes(now - job.started_at)
        out = f"Gate job of build {job.build_number} has been running {took} min."
        stats = (ctx.state.state.gate_stats or {}).get("steps", {}).get(_REFRESH) if ctx.state.state.gate_stats else None
        longest = None
        if isinstance(stats, dict) and stats.get("passes"):
            median, p95, longest = (
                (stats.get(k) or 0) / 60 for k in ("median_seconds", "p95_seconds", "longest_seconds")
            )
            out += (
                f" Passes of this step in the last 30 days: median {median:.0f}, 95% under {p95:.0f},"
                f" longest {longest:.0f} min; limit {_LIMIT_MINUTES} min."
            )
        if log is not None and log.get("job") == job.job_uuid:
            section = str(log.get("section") or "")
            if section.startswith("--- :docker: Building"):
                out += " Probably a stack rebuild."
            elif section.startswith("--- :hourglass:"):
                out += " Waiting for another build to push the image."
            else:
                last_at = parse(log.get("last_at"))
                out += (
                    f" No build step in the log; last line at {hhmm(last_at) if last_at else '?'}:"
                    f" {str(log.get('last') or '')[:120]}"
                )
        if longest is not None and took > longest:
            out += " Longer than any pass of this step in the last 30 days."
        return out
    waiting = [a for a in attempts if a.runnable_at is not None and a.started_at is None]
    if waiting:
        runnable = min(a.runnable_at for a in waiting if a.runnable_at)
        return f"Nothing is running: the gate job of build {build} has waited {minutes(now - runnable)} min for an amd-cpu agent"
    finished = sorted((j for j in gate if j.finished_at is not None), key=lambda j: j.finished_at)  # type: ignore[arg-type, return-value]
    if finished and finished[-1].failed:
        return f"Nothing is running: the gate step failed on build {finished[-1].build_number}"
    states = ", ".join(sorted({a.state.value for a in attempts}))
    return f"Undetermined: gate job state {states}"


def gate_log_due(
    ctx_open: dict[tuple[str, str], Any],
    gate: list[JobAttempt],
    now: datetime,
    every: timedelta,
    after: timedelta,
) -> str | None:
    """The running main gate job to read: on the evaluation where rule H
    fires, then every 10 minutes while it holds, or when another job runs."""
    main = [j for j in gate if j.step_key == _REFRESH and config.is_main(j.branch)]
    running = _running_uuid(main)
    if running is None:
        return None
    ep = ctx_open.get(("H", "main"))
    if ep is None:
        return running if _held(main, now, after) else None
    last = parse(ep.details.get("gate_log_at"))
    kept = ep.details.get("gate_log")
    if isinstance(kept, dict) and kept.get("job") != running:
        return running
    if last is not None and now - last < every:
        return None
    return running


# ---------------------------------------------------------------------------
# S and S per pool
# ---------------------------------------------------------------------------


# Builds rule S has seen since the last GPU start, newest kept (it needs 3).
_S_BUILDS_KEPT = 100


def s_findings(ctx: Context, starts: dict[str, Any]) -> list[Finding]:
    p, now = ctx.p, ctx.now
    last = parse(starts.get("ci_gpu")) or parse(starts.get("since")) or now
    ep = ctx.open.get(("S", "all"))
    gap = now - last
    memory: dict[str, Any] = ctx.track.setdefault("s", {})
    # One build has several gate jobs (both gate steps, retries): count
    # builds, each by its first gate job. The gate read shows only the
    # newest jobs, so builds seen on earlier evaluations are kept.
    created: dict[int, datetime] = {}
    kept = memory.get("builds")
    for number, when in (kept.items() if isinstance(kept, dict) else ()):
        seen = parse(when)
        if seen is not None and str(number).isdigit():
            created[int(number)] = seen
    for j in ctx.obs.gate_jobs:
        if j.created_at is not None:
            created[j.build_number] = min(created.get(j.build_number, j.created_at), j.created_at)
    kept_builds = sorted((at, build) for build, at in created.items() if at >= last)
    memory["builds"] = {str(build): at.isoformat() for at, build in kept_builds[-_S_BUILDS_KEPT:]}
    builds = sorted(
        (at, build) for build, at in created.items() if last <= at <= now - p.s_build_age
    )
    gate = _main_gate(ctx)
    # A gate job that just ended may already be out of the reads (only
    # unfinished and the newest main gate jobs are read), so the last time
    # one was seen running is kept.
    if any(_running(j) for j in gate):
        memory["gate_running_at"] = now.isoformat()
    seen_running = parse(memory.get("gate_running_at"))
    busy = (seen_running is not None and now - seen_running < p.s_gate_grace) or any(
        j.finished_at is not None and now - j.finished_at < p.s_gate_grace for j in gate
    )
    fires = gap >= p.s_gap and len(builds) >= p.s_builds and not busy
    holds = fires or (ep is not None and gap >= p.s_gap)
    if not holds and ep is None:
        return []
    return [
        Finding(
            rule="S",
            subject="all",
            key="pipeline",
            tier=Tier.P0,
            at=now,
            holds=holds,
            started_at=now if ep is None else ep.started_at,
            title="look at agents, queues and the gate: no ROCm GPU job of ci has started",
            lines=(
                text(
                    f"No ROCm GPU job of ci has started for {minutes(gap)} min (since {hhmm(last)});"
                    f" {plural(len(builds), 'build')} with ROCm jobs created since are each over"
                    f" {minutes(p.s_build_age)} min old",
                    *((", the oldest ", BuildLink(builds[0][1], f"build {builds[0][1]}"), ".") if builds else (".",)),
                ),
            ),
            end_at=None if holds else now,
            end_reason=None if holds else "a ROCm GPU job started",
        )
    ]


def sp_findings(ctx: Context, waiting: list[Waiting], starts: dict[str, Any]) -> list[Finding]:
    p, now = ctx.p, ctx.now
    since = parse(starts.get("since")) or now
    last_by_pool = starts.get("pools", {})
    by_pool: dict[str, list[Waiting]] = defaultdict(list)
    for w in waiting:
        if w.queue != config.GATE_QUEUE:
            by_pool[config.pool_of(w.queue)].append(w)
    subjects = set(by_pool) | {s for (rule, s) in ctx.open if rule == "SP"}
    current = current_queues(ctx)
    out = []
    for pool in sorted(subjects):
        if _stale(pool, current):
            out += _as_they_stand(ctx, ("SP",), pool)
            continue
        last = parse(last_by_pool.get(pool)) or since
        stuck = sorted(
            (w for w in by_pool.get(pool, []) if now - w.runnable_at >= p.sp_wait and last < w.runnable_at),
            key=lambda w: w.runnable_at,
        )
        ep = ctx.open.get(("SP", pool))
        holds = bool(stuck) or (ep is not None and last < ep.started_at)
        if not holds and ep is None:
            continue
        name = config.pool_name(pool, stuck[0].queue if stuck else None)
        lines: list[Line] = []
        if stuck:
            lines.append(lead_wait(linkable(stuck), stuck[0], now))
            lines.append(
                text(
                    f"{plural(len(stuck), _jobs(pool))} of {name} waited {minutes(now - stuck[0].runnable_at)} min at most,"
                    f" and no job of any pipeline has started on {name} since {hhmm(last)}."
                )
            )
        out.append(
            Finding(
                rule="SP",
                subject=pool,
                key=f"pool:{pool}",
                tier=Tier.P1 if config.is_perf(pool) else Tier.P0,
                at=stuck[0].runnable_at + p.sp_wait if stuck else now,
                holds=holds,
                started_at=now if ep is None else ep.started_at,
                title=f"look at the pool's agents and nodes: {name} stopped taking work",
                lines=tuple(lines),
                pool=pool,
                end_at=None if holds else now,
                end_reason=None if holds else "a job started on the pool",
            )
        )
    return out


def _jobs(pool: str) -> str:
    """What waits on the pool: perf-eval jobs on a perf-eval pool."""
    return "perf-eval job" if config.is_perf(pool) else "ci job"


# ---------------------------------------------------------------------------
# Perf-eval queues that cannot be scanned
# ---------------------------------------------------------------------------

_SCAN_CAUSES = {
    "failed": "failed",
    "deferred": "was deferred (GraphQL point budget)",
    "cut": "was cut off (too many waiting jobs)",
}


def scan_lines(ctx: Context) -> tuple[list[tuple[str, Line]], list[tuple[str, Line]]]:
    """New and rewritten P2 lines for perf-eval queues whose waiting scan has
    not read them for `monitor_after` (60 minutes, 2+ scans): failed,
    deferred or cut off every time. ci is still checked (these scans are not
    required reads), so this is not rule M. A new line each UTC day it
    lasts; the last one is rewritten when a scan reads the queue again."""
    now = ctx.now
    track: dict[str, Any] = ctx.track.setdefault("perf_scans", {})
    for queue in [q for q in track if q not in config.PERF_QUEUES]:
        del track[queue]
    health = {h.name.removeprefix("waiting:"): h for h in ctx.obs.health if h.name.startswith("waiting:")}
    scans = {scan.queue: scan for scan in ctx.obs.waiting}
    new: list[tuple[str, Line]] = []
    updates: list[tuple[str, Line]] = []
    for queue, pool in config.PERF_QUEUES.items():
        entry = track.get(queue)
        scan, read = scans.get(queue), health.get(queue)
        if scan is not None and scan.complete:
            if isinstance(entry, dict) and entry.get("line"):
                updates.append((str(entry["line"]), _scan_line(entry, pool, read_at=now)))
            track.pop(queue, None)
            continue
        if scan is None and read is None:
            continue
        cause = "cut" if scan is not None else "deferred" if read is not None and read.deferred else "failed"
        entry = dict(entry) if isinstance(entry, dict) else {"since": iso(now), "tries": 0}
        entry["tries"] = int(entry.get("tries", 0)) + 1
        causes = list(entry.get("causes", ()))
        entry["causes"] = causes if cause in causes else [*causes, cause]
        # The first error stays, so the line is not rewritten on every scan.
        if cause == "failed" and not entry.get("error") and read is not None and read.error:
            entry["error"] = clip(read.error, CODE_LIMIT)
        track[queue] = entry
        since = parse(entry.get("since")) or now
        if entry["tries"] >= 2 and now - since >= ctx.p.monitor_after:
            line_id = f"scan:{queue}:{iso(since)}:{now.date().isoformat()}"
            if entry.get("line") != line_id:
                entry["line"], entry["at"] = line_id, iso(now)
            new.append((line_id, _scan_line(entry, pool)))
    return new, updates


def _scan_line(entry: dict[str, Any], pool: str, *, read_at: datetime | None = None) -> Line:
    """`Unread queue · MI355 perf-eval · every waiting scan since 20:01 UTC
    failed · `<error>` · ci is still checked; ...`, and how it ended once a
    scan reads the queue again."""
    since, at = parse(entry.get("since")), parse(entry.get("at"))
    causes = " or ".join(_SCAN_CAUSES[c] for c in entry.get("causes", ()) if c in _SCAN_CAUSES)
    error = entry.get("error")
    return daily(
        "Unread queue",
        config.pool_name(pool),
        f"every waiting scan since {utc(since, at)} {causes or 'failed'}",
        (Code(str(error)),) if error else None,
        "ci is still checked; this pool's no-agents and pool-stopped alerts hold until it is read",
        f"read again at {utc(read_at, at)}" if read_at is not None else None,
    )


# ---------------------------------------------------------------------------
# A, B, C
# ---------------------------------------------------------------------------


def capacity_findings(ctx: Context, waiting: list[Waiting], starts: dict[str, Any]) -> list[Finding]:
    p, now = ctx.p, ctx.now
    scanned = {scan.queue for scan in ctx.obs.waiting if scan.queue != config.GATE_QUEUE}
    by_queue: dict[str, list[Waiting]] = defaultdict(list)
    for w in waiting:
        if w.queue != config.GATE_QUEUE:
            by_queue[w.queue].append(w)
    agents = {a.queue: a for a in ctx.obs.agents}
    pools_seen = {config.pool_of(q) for q in by_queue} | {
        s for (rule, s) in ctx.open if rule in ("A", "B", "C")
    }
    last_by_pool = starts.get("pools", {})
    current = current_queues(ctx)
    out = []
    for pool in sorted(pools_seen):
        perf = config.is_perf(pool)
        if _stale(pool, current):
            out += _as_they_stand(ctx, ("A",), pool)
            continue
        queues = sorted(q for q in by_queue if config.pool_of(q) == pool)
        waits = [w for q in queues for w in by_queue[q]]
        name = config.pool_name(pool, queues[0] if queues else None)
        long30 = [w for w in waits if now - w.runnable_at >= p.ab_wait]
        long90 = [] if perf else [w for w in waits if now - w.runnable_at >= p.c_wait]
        candidates: dict[str, tuple[Tier, str]] = {}
        # A perf-eval pool's agents are its queue's, waiting jobs or not.
        agent_queues = [q for q, of in config.PERF_QUEUES.items() if of == pool] if perf else queues
        pool_agents = [agents[q] for q in agent_queues if q in agents]
        peak = sum(a.agents_total_peak for a in pool_agents) if pool_agents else None
        last_start = parse(last_by_pool.get(pool))
        # On a perf-eval pool (one pod per job) a job that started in the
        # last 30 minutes ran on an agent, whatever the snapshots show.
        started_lately = perf and last_start is not None and now - last_start < p.ab_wait
        if long30 and peak == 0 and not started_lately:
            candidates["A"] = (
                Tier.P1 if perf else Tier.P0,
                f"no agents while {plural(len(long30), _jobs(pool))} waited 30+ min",
            )
        for q in () if perf else queues:
            limit = pools.queue_limit(q)
            a = agents.get(q)
            if limit is None or a is None or pools.mixed_size(q):
                continue
            n = sum(1 for w in by_queue[q] if now - w.runnable_at >= p.ab_wait)
            if n >= p.b_jobs and a.agents_total_peak < limit / 2:
                tier = Tier.P0 if a.agents_total_peak < limit / 4 else Tier.P1
                prev = candidates.get("B")
                if prev is None or tier.rank > prev[0].rank:
                    candidates["B"] = (
                        tier,
                        f"{q}: {a.agents_total_peak} agents of {limit} while {n} ci jobs waited 30+ min",
                    )
        if long90:
            oldest = min(long90, key=lambda w: w.runnable_at)
            candidates["C"] = (
                Tier.P1,
                f"{plural(len(long90), 'ci job')} waited 90+ min; the longest {minutes(now - oldest.runnable_at)} min ({oldest.queue})",
            )
        for rule in ("A",) if perf else ("A", "B", "C"):
            ep = ctx.open.get((rule, pool))
            cand = candidates.get(rule)
            quiet_scans = int(ep.details.get("quiet_scans", 0)) if ep else 0
            pool_scanned = any(config.pool_of(q) == pool for q in scanned)
            if ep is not None and not long30 and pool_scanned:
                quiet_scans += 1
            elif long30:
                quiet_scans = 0
            details: dict[str, Any] = {"quiet_scans": quiet_scans}
            ended = quiet_scans >= p.capacity_quiet_scans
            end_reason = f"no {_jobs(pool)} waits 30+ minutes at two scans in a row"
            if perf and ep is not None:
                # Its jobs queue for hours on a normal night, so A also ends
                # when the pool runs jobs again.
                back = int(ep.details.get("agents_back", 0))
                if pool_scanned:
                    back = back + 1 if peak else 0
                details["agents_back"] = back
                if last_start is not None and last_start > ep.started_at:
                    ended, end_reason = True, f"a job started on {name}"
                elif back >= p.capacity_quiet_scans:
                    ended, end_reason = True, f"{name} has agents again at two scans in a row"
            holds = cand is not None or (ep is not None and not ended)
            if not holds and ep is None:
                continue
            tier, what = cand if cand else (ep.tier if ep and ep.tier else Tier.P1, "")
            # The title says what holds; the body where.
            ordered = sorted(waits, key=lambda w: (w.runnable_at, w.job_uuid))
            lines: list[Line] = [lead_wait(linkable(ordered), ordered[0], now)] if ordered and what else []
            out.append(
                Finding(
                    rule=rule,
                    subject=pool,
                    key=f"pool:{pool}" if perf else f"capacity:{pool}",
                    tier=tier,
                    at=now,
                    holds=holds,
                    started_at=now if ep is None else ep.started_at,
                    title=f"look at the pool's capacity: {name}" + (f", {what}" if what else ""),
                    lines=tuple(lines),
                    pool=pool,
                    end_at=None if holds else now,
                    end_reason=None if holds else end_reason,
                    details=details,
                )
            )
    return out
