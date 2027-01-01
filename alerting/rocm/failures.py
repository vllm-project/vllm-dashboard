"""Rules on groups failing: K (count), F (failure rate), R (red on main),
W (many groups on one main build), and the P2 lines `gate`, `flaky` and
`new` (pure)."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from datetime import datetime, timedelta
from typing import Any

from alerting.rocm import config, signatures
from alerting.rocm.context import (
    EPOCH,
    Context,
    build_ref,
    clip,
    daily,
    ended,
    exits,
    job_line,
    job_refs,
    last_main_pass,
    look_hint,
    read_line,
    red_on_main,
    retry_ref,
    utc,
)
from alerting.rocm.facts import GroupFailure, Job, Result, kind_of, NEVER_STARTED
from alerting.rocm.findings import Finding, Note, hhmm, iso, parse, plural, text
from alerting.rocm.model import AttemptRow, BuildLink, Line, ReadStatus, Text, Tier

_GATE_LOOK = "no ROCm test can start on these builds: look at the pipeline or the image build"
_ZEN_LOOK = (
    "only the Zen CPU tests wait for this step; ROCm tests are not blocked: "
    "look at the Zen image build"
)
_LEDGER_ROWS = 8
_GATE_GROUPS = (*config.GATE_STEPS, "ensure-ci-base-amd")
# Builds the first evaluation saw with a gate failure: kept past the 24
# hours a gate line can be posted.
_GATE_SILENT_KEEP = timedelta(hours=48)


def _amd_cpu(results: list[Result]) -> bool:
    return any(r.failure is not None and r.failure.amd_cpu for r in results)


def _pass_link(r: Result) -> BuildLink:
    return BuildLink(r.build_number, f"{'main build' if r.is_main else 'build'} {r.build_number}")


def _no_pass(ctx: Context) -> str:
    """No pass remembered: in the look-back, or since the memory began."""
    since = ctx.passes_since
    if since is not None and since > ctx.now - ctx.p.look_back:
        return f"none since {hhmm(since)}"
    return "none in the look-back"


def _pass_words(r: Result | None, ctx: Context) -> tuple[str | BuildLink, ...]:
    """`main build 113234 at 12-26 17:28`, linked, or why there is none."""
    return (_pass_link(r), f" at {hhmm(r.at)}") if r is not None else (_no_pass(ctx),)


def _jobs(failures: list[Result]) -> list[Job]:
    return [job for r in failures if r.failure for job in r.failure.jobs]


def _ledger(failures: list[Result]) -> tuple[Line, ...]:
    """The jobs before the newest, which each message's first line shows."""
    jobs = _jobs(failures)[:-1]
    rows = tuple(job_line(job) for job in jobs[-_LEDGER_ROWS:])
    if len(jobs) > _LEDGER_ROWS:
        rows = (text(f"... and {len(jobs) - _LEDGER_ROWS} earlier jobs"),) + rows
    return rows


def _display(grp: str, failures: list[Result]) -> str:
    """amd-cpu groups are step keys; name them by their label."""
    jobs = _jobs(failures)
    if jobs and jobs[0].first.attempt.queue == config.GATE_QUEUE:
        return jobs[0].first.attempt.label or grp
    return grp


# ---------------------------------------------------------------------------
# K
# ---------------------------------------------------------------------------


def k_findings(ctx: Context) -> list[Finding]:
    p, now = ctx.p, ctx.now
    out = []
    subjects = set(ctx.results) | {s for (rule, s) in ctx.open if rule == "K"}
    for grp in sorted(subjects):
        results = [r for r in ctx.results.get(grp, []) if r.at <= now]
        ep = ctx.open.get(("K", grp))
        last_pass: Result | None = None
        streak: list[Result] = []
        for r in results:
            if r.passed:
                last_pass, streak = r, []
            elif r.tests_ran:
                streak.append(r)
        window = [r for r in streak if r.at >= now - p.look_back]
        units: dict[str, Result] = {}
        reached: dict[int, datetime] = {}
        for r in window:
            if r.unit not in units:
                units[r.unit] = r
                for level in (p.k_p2, p.k_p1, p.k_p0):
                    if len(units) == level:
                        reached[level] = r.at
        count = len(units)
        amd_cpu = _amd_cpu(results)
        main_in = any(r.is_main for r in window)
        main_seen = bool(ep and ep.details.get("main_seen")) or main_in
        red = red_on_main(results, now, p)
        held = ep is not None and main_seen and red is not None and not amd_cpu
        holds = count >= p.k_p2 or held
        if not holds and ep is None:
            continue
        if count >= p.k_p0:
            tier: Tier | None = Tier.P0 if amd_cpu else Tier.P1
            at = reached.get(p.k_p0, now)
        elif count >= p.k_p1:
            tier, at = Tier.P1, reached.get(p.k_p1, now)
        elif count >= p.k_p2:
            tier, at = Tier.P2, reached.get(p.k_p2, now)
        else:
            tier, at = None, now
        # A streak starts after a pass; a pass older than the look-back is
        # no longer loaded, so an open episode keeps the streak it had.
        streak_id = iso(last_pass.at) if last_pass else str(ep.details.get("streak") or "start") if ep else "start"
        name = _display(grp, window or [r for r in results if not r.passed])
        notes: tuple[Note, ...] = ()
        if not amd_cpu and count >= p.k_p0:
            notes = (Note(f"count10:{streak_id}", f"{name}: count {count}"),)
        if grp == "zen-cpu-image":
            title = f"look at the Zen image build: {name} failed on {count} pull requests or main builds"
        elif amd_cpu:
            title = f"look at the pipeline or the image build: {name} failed on {count} pull requests or main builds"
        else:
            title = f"look at {name}: failed its tests on {count} pull requests or main builds"
        lines: list[Line] = []
        failed = _jobs(window) or _jobs([r for r in results if not r.passed])
        if failed:
            lines.append(text("Newest failure: ", *job_line(failed[-1])))
        if amd_cpu:
            lines.append(text(_ZEN_LOOK if grp == "zen-cpu-image" else _GATE_LOOK))
        top = "P0" if amd_cpu else "a P1 reply"
        levels = ((p.k_p2, "P2"), (p.k_p1, "P1"), (p.k_p0, top))
        nxt = next(((at, what) for at, what in levels if count < at), None)
        lines.append(
            text(
                f"Count {count} (P2 at {p.k_p2}, P1 at {p.k_p1}, {top} at {p.k_p0})"
                + (f"; {nxt[1]} needs {nxt[0] - count} more" if nxt else "")
            )
        )
        lines.append(text("Last pass: ", *_pass_words(last_pass, ctx)))
        main_pass = last_main_pass(results, now)
        if not amd_cpu:
            red_words = (f"; red on main since {hhmm(_red_since(results, now, ctx))}",) if red else ()
            lines.append(text("Main's last pass: ", *_pass_words(main_pass, ctx), *red_words))
            hint = look_hint(reversed(_jobs(window)))
            if hint:
                lines.append(text(f"Look at: {hint}"))
        lines += ctx.check_lines(grp)
        lines += _ledger(window)
        end_reason = None
        if not holds:
            end_reason = (
                f"pass on build {last_pass.build_number}"
                if last_pass and ep and last_pass.at >= ep.started_at
                else "failed builds passed the 96 h limit"
                if count
                else "no longer red on main"
            )
        out.append(
            Finding(
                rule="K",
                subject=grp,
                key="pipeline" if amd_cpu else "tests",
                tier=tier,
                at=at,
                holds=holds,
                started_at=window[0].at if window else (ep.started_at if ep else now),
                title=title,
                lines=tuple(lines),
                groups=frozenset({grp}),
                pool=window[0].failure.pool if window and window[0].failure else None,
                end_at=None if holds else now,
                end_reason=end_reason,
                notes=notes,
                streak=streak_id,
                details={"main_seen": main_seen, "count": count, "amd_cpu": amd_cpu},
                count_line=_count_line(ctx, name, count, window, last_pass, main_pass, amd_cpu=amd_cpu),
            )
        )
    return out


def _count_line(
    ctx: Context,
    name: str,
    count: int,
    window: list[Result],
    last_pass: Result | None,
    main_pass: Result | None,
    *,
    amd_cpu: bool,
) -> Line:
    """Rule K's P2 line: the group, the count since its last pass (linked,
    with main's when the last was not on main), links to the newest failed
    jobs, and what the newest one ended with."""
    hits = [job.hit or job.rows[-1] for job in _jobs(window)]
    newest = hits[-1] if hits else None
    ref = newest.attempt.finished_at if newest else ctx.now
    what = f"failed {'' if amd_cpu else 'its tests '}on {count} pull requests or main builds"
    if last_pass is not None:
        since = text(f"{what} since ", _pass_link(last_pass), f" passed it at {utc(last_pass.at, ref)}")
        if main_pass is not None and not last_pass.is_main:
            since = (*since, Text("; main last passed it on "), _pass_link(main_pass), Text(f" at {utc(main_pass.at, ref)}"))
    elif _no_pass(ctx) == "none in the look-back":
        since = text(f"{what}, with no pass in the last {int(ctx.p.look_back.total_seconds() // 3600)} h")
    else:
        # The pass memory is younger than the look-back: a pass may be older.
        since = text(f"{what} since its last pass ({int(ctx.p.look_back.total_seconds() // 3600)} h at most)")
    return daily(
        "Count",
        clip(name),
        _pool(hits),
        since,
        job_refs(hits),
        text(f"newest: {ended(newest.attempt)}") if newest else None,
        read_line(newest) if newest else None,
    )


def _pool(rows: Iterable[AttemptRow]) -> str | None:
    first = next(iter(rows), None)
    return config.pool_name(first.pool, first.attempt.queue) if first is not None else None


def _red_since(results: list[Result], now: datetime, ctx: Context) -> datetime | None:
    since = None
    for r in results:
        if not r.is_main or r.at > now:
            continue
        if r.passed:
            since = None
        elif r.tests_ran and since is None:
            since = r.at
    return since


# ---------------------------------------------------------------------------
# F
# ---------------------------------------------------------------------------


def wide_builds(ctx: Context) -> frozenset[int]:
    """Main builds of a many-groups (W) episode whose thread is still open."""
    open_threads = {t.thread_uid for t in ctx.threads if t.status.value == "open"}
    out = set()
    for ep in ctx.episodes:
        if ep.rule == "W" and (ep.status == "open" or ep.thread_uid in open_threads):
            build = ep.details.get("build")
            if isinstance(build, int):
                out.add(build)
    return frozenset(out)


def f_findings(ctx: Context, wide: frozenset[int]) -> list[Finding]:
    p, now = ctx.p, ctx.now
    out = []
    subjects = set(ctx.results) | {s for (rule, s) in ctx.open if rule == "F"}
    for grp in sorted(subjects):
        results = ctx.results.get(grp, [])
        if _amd_cpu(results):
            continue
        ep = ctx.open.get(("F", grp))
        window = [r for r in results if not r.passed and r.tests_ran and now - p.f_window < r.at <= now]
        fails = [r for r in window if not (r.is_main and r.build_number in wide)]
        units = {r.unit for r in fails}
        mains = {r.unit for r in fails if r.is_main}
        holds = len(units) >= p.f_units and len(mains) >= p.f_main
        if ep is not None and not holds:
            # An open episode ends when its failures age out of the 24 hours,
            # not when a many-groups thread opens on one of its main builds.
            units, mains = {r.unit for r in window}, {r.unit for r in window if r.is_main}
            holds = len(units) >= p.f_units and len(mains) >= p.f_main
            fails = window if holds else fails
        if not holds and ep is None:
            continue
        at = now
        seen_u: set[str] = set()
        seen_m: set[str] = set()
        for r in fails:
            seen_u.add(r.unit)
            if r.is_main:
                seen_m.add(r.unit)
            if len(seen_u) >= p.f_units and len(seen_m) >= p.f_main:
                at = r.at
                break
        main_passes = sum(
            1 for r in results if r.passed and r.is_main and fails and fails[0].at <= r.at <= now
        )
        lines: list[Line] = [
            text("Newest failure: ", *job_line(_jobs(fails)[-1])) if _jobs(fails) else text("No failure in the last 24 h."),
            text(
                f"Failed its tests on {plural(len(units), 'pull request or main build', 'pull requests or main builds')}"
                f" ({plural(len(mains), 'main build')}) in the last 24 h; main passed it {plural(main_passes, 'time')} in between."
            ),
        ]
        hint = look_hint(reversed(_jobs(fails)))
        if hint:
            lines.append(text(f"Look at: {hint}"))
        lines += _ledger(fails)
        out.append(
            Finding(
                rule="F",
                subject=grp,
                key="tests",
                tier=Tier.P1 if holds or ep else None,
                at=at,
                holds=holds,
                started_at=fails[0].at if fails else (ep.started_at if ep else now),
                title=f"look at {grp}: failing often ({len(units)} pull requests or main builds, {len(mains)} main, in 24 h)",
                lines=tuple(lines),
                groups=frozenset({grp}),
                pool=fails[0].failure.pool if fails and fails[0].failure else None,
                end_at=None if holds else now,
                end_reason=None if holds else f"fewer than {p.f_units} units or {p.f_main} main builds in 24 h",
                details={"units": len(units), "main": len(mains)},
            )
        )
    return out


# ---------------------------------------------------------------------------
# R
# ---------------------------------------------------------------------------


def r_findings(ctx: Context) -> list[Finding]:
    p, now = ctx.p, ctx.now
    out = []
    subjects = set(ctx.results) | {s for (rule, s) in ctx.open if rule == "R"}
    for grp in sorted(subjects):
        results = [r for r in ctx.results.get(grp, []) if r.at <= now]
        if _amd_cpu(results):
            continue
        ep = ctx.open.get(("R", grp))
        run: list[Result] = []
        last_pass: Result | None = None
        for r in results:
            if not r.is_main:
                continue
            if r.passed:
                run, last_pass = [], r
            elif r.tests_ran:
                run.append(r)
        run = [r for r in run if r.at >= now - p.look_back]
        holds = len(run) >= p.r_runs or (ep is not None and len(run) >= 1)
        if not holds and ep is None:
            continue
        at = run[p.r_runs - 1].at if len(run) >= p.r_runs else now
        lines: list[Line] = [
            text("Newest red main build: ", *job_line(_jobs(run)[-1])) if _jobs(run) else text("No red main build in the look-back."),
            text(
                f"{plural(len(run), 'main build')} in a row failed its tests"
                + (f", red on main since {hhmm(run[0].at)}" if run else "")
                + "; main's last pass: ",
                *_pass_words(last_pass, ctx),
            )
        ]
        if run:
            lines.append(
                text(
                    "First red main build: ",
                    BuildLink(run[0].build_number, f"build {run[0].build_number}"),
                )
            )
        hint = look_hint(reversed(_jobs(run)))
        if hint:
            lines.append(text(f"Look at: {hint}"))
        lines += ctx.check_lines(grp)
        lines += _ledger(run)
        out.append(
            Finding(
                rule="R",
                subject=grp,
                key="tests",
                tier=Tier.P1 if len(run) >= p.r_runs or ep else None,
                at=at,
                holds=holds,
                started_at=run[0].at if run else (ep.started_at if ep else now),
                title=f"look at {grp}: red on main ({len(run)} main builds in a row)",
                lines=tuple(lines),
                groups=frozenset({grp}),
                pool=run[0].failure.pool if run and run[0].failure else None,
                end_at=None if holds else now,
                end_reason=None
                if holds
                else ("main passed it" if last_pass and ep and last_pass.at >= ep.started_at else "96 h without a main failure"),
            )
        )
    return out


# ---------------------------------------------------------------------------
# W
# ---------------------------------------------------------------------------


def w_findings(ctx: Context) -> list[Finding]:
    p, now = ctx.p, ctx.now
    by_build: dict[int, list[GroupFailure]] = defaultdict(list)
    for f in ctx.failures.values():
        if f.is_main and f.tests_ran and not f.amd_cpu and f.at <= now and f.at >= now - p.look_back:
            by_build[f.build_number].append(f)
    # One alert per main build: once its episode ended, the build does not
    # fire again. Fired builds are kept for the look-back (an ended episode
    # is loaded for 24 hours only).
    fired: dict[str, Any] = ctx.track.setdefault("w_fired", {})
    for old in [b for b, at in fired.items() if (parse(at) or now) < now - p.look_back - timedelta(hours=24)]:
        del fired[old]
    done = {e.subject for e in ctx.episodes if e.rule == "W" and e.status != "open"} | set(fired)
    open_w = {s for (rule, s) in ctx.open if rule == "W"}
    subjects = ({str(b) for b, fs in by_build.items() if len(fs) >= p.w_groups} - done) | open_w
    for subject in subjects:
        fired.setdefault(subject, now.isoformat())
    out = []
    for subject in sorted(subjects):
        build = int(subject)
        fails = sorted(by_build.get(build, []), key=lambda f: f.at)
        ep = ctx.open.get(("W", subject))
        still_red = sum(
            1 for f in fails if red_on_main(ctx.results.get(f.grp, []), now, p) is not None
        )
        # It fires at the 10th failed group; it ends when fewer than 10 of
        # them are still red on main (possibly at once).
        holds = len(fails) >= p.w_groups and (ep is None or still_red >= p.w_groups)
        if not holds and ep is None:
            continue
        pools: dict[str, int] = defaultdict(int)
        for f in fails:
            pools[f.pool] += 1
        groups = [f.grp for f in fails]
        lines: list[Line] = [
            text(
                BuildLink(build, f"main build {build}"),
                f": {len(fails)} GPU test groups failed their tests ("
                + ", ".join(f"{config.pool_name(pool)} {n}" for pool, n in sorted(pools.items()))
                + f"); {still_red} still red on main.",
            ),
            text("Groups: " + ", ".join(groups[:15]) + (f" and {len(groups) - 15} more" if len(groups) > 15 else "")),
        ]
        out.append(
            Finding(
                rule="W",
                subject=subject,
                key="tests",
                tier=Tier.P0,
                at=fails[p.w_groups - 1].at if len(fails) >= p.w_groups else now,
                holds=holds,
                started_at=fails[0].at if fails else now,
                title=f"look at main build {build}: {len(fails)} test groups broken at once",
                lines=tuple(lines),
                groups=frozenset(groups),
                end_at=None if holds else now,
                end_reason=None if holds else f"fewer than {p.w_groups} of its groups still red on main",
                details={"build": build},
            )
        )
    return out


# ---------------------------------------------------------------------------
# P2 lines: gate, flaky, new
# ---------------------------------------------------------------------------


def gate_lines(ctx: Context, *, silent: bool = False) -> list[tuple[str, Line]]:
    """A gate step ended failed on a main build with no known infrastructure
    line: one line per build, about its earliest such failure, once that
    job's log was read (so a later step read first never takes the line
    and then loses it). It is offered while the failure is under 24 hours
    old, so a retry that passes later shows in the posted line; the board
    posts a line id once. `silent` (the first evaluation) records the
    builds without lines."""
    now = ctx.now
    quiet: dict[str, Any] = ctx.track.setdefault("gate_silent", {})
    for old in [b for b, at in quiet.items() if (parse(at) or now) < now - _GATE_SILENT_KEEP]:
        del quiet[old]
    first: dict[int, GroupFailure | None] = {}
    for f in sorted(ctx.failures.values(), key=lambda f: (f.at, f.grp)):
        if not f.is_main or f.grp not in _GATE_GROUPS or f.at < now - timedelta(hours=24):
            continue
        if f.build_number in first or any(row.signature for job in f.jobs for row in job.rows):
            continue
        hit = f.jobs[0].hit
        # Not settled or not read yet: the build waits for this failure.
        first[f.build_number] = None if hit is None or hit.read_status is ReadStatus.PENDING else f
    out = []
    for build, failure in sorted(first.items()):
        if failure is None:
            continue
        if silent:
            quiet[str(build)] = now.isoformat()
        if str(build) not in quiet:
            out.append((f"gate:{build}", _gate_line(ctx, failure)))
    return out


def _gate_line(ctx: Context, f: GroupFailure) -> Line:
    job = f.jobs[0]
    hit = job.hit or job.rows[-1]
    attempt = hit.attempt
    if job.passed_later:
        passed = max(r.recovered_at for r in job.rows if r.recovered_at)
        outcome: Line = (
            Text("passed on a "),
            retry_ref(ctx, job.rows),
            Text(f" at {utc(passed, attempt.finished_at)}"),
        )
    else:
        retries = job.rows.index(hit) if hit in job.rows else 0
        outcome = text(
            "stayed failed"
            + (f" after {plural(retries, 'automatic retry', 'automatic retries')}" if retries else "")
        )
    known = read_line(hit)
    line: Line = known or text("no known infrastructure line")
    if hit.read_status is ReadStatus.READ:
        # A supporting line hints at infrastructure, so only the log is quoted.
        said = "log: " if signatures.supporting(attempt, hit.line) else "no known infrastructure line, log: "
        line = (Text(said if known else "no known infrastructure line"), *known)
    return daily(
        "Gate",
        clip(attempt.label or f.grp),
        config.pool_name(config.GATE_POOL),
        build_ref(attempt),
        ended(attempt),
        line,
        outcome,
    )


def flaky_lines(ctx: Context) -> list[tuple[str, Line]]:
    """One group failed and then passed on an automatic retry on 5+ builds in
    3 hours (builds, not units); once per 7 days and group."""
    now = ctx.now
    last: dict[str, Any] = ctx.track.setdefault("flaky", {})
    by: dict[str, list[Job]] = defaultdict(list)
    for job in ctx.jobs.values():
        at = job.recovered_at
        if not job.recovered or at is None or not (now - timedelta(hours=3) < at <= now):
            continue
        if job.first.attempt.queue == config.GATE_QUEUE or any(r.signature for r in job.rows):
            continue
        by[job.grp].append(job)
    out = []
    for grp, jobs in sorted(by.items()):
        builds = {job.build_number for job in jobs}
        before = parse(last.get(grp))
        if len(builds) >= 5 and (before is None or now - before > timedelta(days=7)):
            last[grp] = now.isoformat()
            failed = [row for job in jobs for row in job.rows]
            mains = len({job.build_number for job in jobs if job.is_main})
            read = [row for row in failed if row.line]
            out.append(
                (
                    f"flaky:{grp}:{now.isoformat()}",
                    daily(
                        "Flaky",
                        clip(grp),
                        _pool(failed),
                        f"failed, then passed on an automatic retry, on {len(builds)} builds in 3 h"
                        + (f" ({plural(mains, 'main build')})" if mains else ""),
                        job_refs(failed),
                        exits(failed),
                        read_line(max(read, key=_finished)) if read else None,
                    ),
                )
            )
    return out


def _finished(row: AttemptRow) -> tuple[datetime, str]:
    return (row.attempt.finished_at or EPOCH, row.job_uuid)


def new_lines(ctx: Context) -> list[tuple[str, Line]]:
    """An exit status and signal reason pair not seen on ROCm jobs in the
    previous 14 days, once it has appeared on a main build or on 2 units.
    The first 14 days only seed the memory."""
    now = ctx.now
    track = ctx.track.setdefault("new", {})
    since = parse(track.get("since"))
    if since is None:
        since = now
        track["since"] = now.isoformat()
    seen: dict[str, Any] = track.setdefault("seen", {})
    pending: dict[str, Any] = track.setdefault("pending", {})
    rows = sorted(
        (r for r in ctx.rows.values() if r.attempt.finished_at is not None and not r.attempt.soft_failed),
        key=lambda r: r.attempt.finished_at,  # type: ignore[arg-type, return-value]
    )
    warm = now - since >= timedelta(days=14)
    out = []
    by_pair: dict[str, list[Any]] = defaultdict(list)
    for row in rows:
        if kind_of(row.attempt) == NEVER_STARTED and row.attempt.exit_status is None:
            continue
        pair = f"{row.attempt.exit_status}|{row.attempt.signal_reason}"
        by_pair[pair].append(row)
    for pair, items in by_pair.items():
        newest = items[-1].attempt.finished_at
        previous = parse(seen.get(pair))
        if warm and pair not in pending and (previous is None or newest - previous > timedelta(days=14)):
            fresh = [r for r in items if previous is None or r.attempt.finished_at - previous > timedelta(days=14)]
            if fresh:
                pending[pair] = fresh[0].attempt.finished_at.isoformat()
        if pair in pending:
            start = parse(pending[pair]) or now
            hits = [r for r in items if r.attempt.finished_at >= start]
            if any(r.is_main for r in hits) or len({r.unit for r in hits}) >= 2:
                exit_status, _, reason = pair.partition("|")
                what = f"exit {exit_status}" + (f", signal reason {clip(reason, 40)}" if reason != "None" else "")
                read = [r for r in hits if r.line]
                out.append(
                    (
                        f"new:{pair}:{pending[pair]}",
                        daily(
                            "New exit",
                            f"{what}, not seen on ROCm jobs in the 14 days before",
                            clip(hits[0].attempt.label if hits[0].attempt.queue == config.GATE_QUEUE else hits[0].grp),
                            _pool(hits),
                            job_refs(hits),
                            read_line(read[0]) if read else None,
                        ),
                    )
                )
                del pending[pair]
            elif now - start > timedelta(days=14):
                del pending[pair]
        seen[pair] = max(newest, parse(seen.get(pair)) or newest).isoformat()
    return out

