"""Rules on infrastructure: I (a line only infrastructure causes), U (a pool
not starting jobs), N (agents lost), and the P2 lines `agents`, `gpu` and
`node` (pure).

I and U also see the perf-eval pools' jobs (`Context.perf_rows`): their
pods lines and incidents stop at P1. N and the P2 lines are ci's only."""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from alerting.rocm import config, signatures
from alerting.rocm.config import Params
from alerting.rocm.context import (
    Context,
    build_ref,
    clip,
    daily,
    ended,
    exits,
    job_line,
    job_refs,
    read_line,
    retry_ref,
    sources_words,
    units_words,
    utc,
)
from alerting.rocm.facts import (
    GPU_FAULT,
    LOST_AGENT,
    Job,
    duration_seconds,
    ignored,
    kind_of,
    source_of,
)
from alerting.rocm.findings import Finding, hhmm, iso, parse, plural, text
from alerting.rocm.model import AttemptRow, Line, ReadStatus, Text, Tier

READ = "read"
FIELD = "field"
STAND_IN = "stand_in"
STOP = "stop"
_FIELD_ROWS = (signatures.POD_NEVER_STARTED, signatures.CONTAINERS_NEVER_CONNECTED)
# Classes whose cause is the pool's: their titles name it, as A, S, U and N do.
_POOL_CLASSES = (signatures.PODS, signatures.HARDWARE)
_LEDGER_ROWS = 8


@dataclass(frozen=True)
class Member:
    row: AttemptRow
    at: datetime
    how: str


_MEMBER_IDS = 500


def stable_subject(
    ctx: Context,
    rule: str,
    prefix: str,
    ids: Iterable[str],
    first: datetime,
    last: datetime,
    taken: set[str],
) -> str:
    """The subject of an incident: the open episode it continues, else
    `<prefix>@<first>`. A row can arrive late with an earlier time (Fivetran
    lag, a retry known later), so an incident keeps the episode whose member
    jobs or time range it overlaps instead of becoming a new one."""
    members = set(ids)
    for (r, subject), ep in sorted(ctx.open.items(), key=lambda item: item[1].started_at):
        if r != rule or not subject.startswith(prefix + "@") or subject in taken:
            continue
        stored = set(ep.details.get("member_jobs", ()))
        lo = parse(ep.details.get("span_first")) or ep.started_at
        hi = parse(ep.details.get("span_last")) or ep.last_evidence_at
        if members & stored or (first <= hi and last >= lo):
            taken.add(subject)
            return subject
    subject = f"{prefix}@{iso(first)}"
    taken.add(subject)
    return subject


def identity(ids: Iterable[str], first: datetime, last: datetime) -> dict[str, Any]:
    return {"member_jobs": sorted(ids)[:_MEMBER_IDS], "span_first": iso(first), "span_last": iso(last)}


def incident_key(row: AttemptRow, cls: str) -> str:
    if cls == signatures.HUGGING_FACE:
        return "hub"
    if row.attempt.queue == config.GATE_QUEUE:
        return f"pipeline/{cls}"
    return f"pool:{row.pool}/{cls}"


def _base(key: str) -> str:
    return key.split("/", 1)[0]


def _matched(ctx: Context) -> dict[str, list[Member]]:
    """Attempts that carry a line, field row or qualified runner stop, by
    thread key."""
    by: dict[str, list[Member]] = defaultdict(list)
    stops: dict[str, list[AttemptRow]] = defaultdict(list)
    for row in ctx.all_rows():
        a = row.attempt
        if a.finished_at is None or ignored(a) or not row.signature or not row.signature_class:
            continue
        if row.signature == signatures.PRE_TEST_STOP:
            if row.pool != config.GATE_POOL:
                stops[row.pool].append(row)
            continue
        how = FIELD if row.signature in _FIELD_ROWS else READ
        by[incident_key(row, row.signature_class)].append(Member(row, a.finished_at, how))
    for rows in stops.values():
        _qualify_stops(rows, ctx, by)
    return by


def _qualify_stops(rows: list[AttemptRow], ctx: Context, by: dict[str, list[Member]]) -> None:
    """A runner stop without a known line counts only when such stops come
    from 2+ units on one pool, or 3+ on one node, within 30 minutes."""
    p = ctx.p
    rows.sort(key=lambda r: r.attempt.finished_at)  # type: ignore[arg-type, return-value]
    when: dict[str, datetime] = {}
    for i, row in enumerate(rows):
        t = row.attempt.finished_at
        assert t is not None
        window = [x for x in rows[: i + 1] if t - x.attempt.finished_at <= p.quiet]  # type: ignore[operator]
        nodes = Counter(x.attempt.node for x in window if x.attempt.node)
        if len({x.unit for x in window}) >= p.stop_units or (
            nodes and max(nodes.values()) >= p.stop_node_jobs
        ):
            for x in window:
                when.setdefault(x.job_uuid, t)
    for row in rows:
        if row.job_uuid in when:
            by[incident_key(row, signatures.HARDWARE)].append(
                Member(row, when[row.job_uuid], STOP)
            )


def _stand_ins(ctx: Context) -> list[AttemptRow]:
    out = []
    for row in ctx.rows.values():
        a = row.attempt
        seconds = duration_seconds(a)
        if (
            row.read_status is ReadStatus.PENDING
            and not ignored(a)
            and seconds is not None
            and seconds < ctx.p.stand_in_seconds
            and a.finished_at is not None
        ):
            out.append(row)
    return out


def _chains(members: list[Member], quiet: timedelta) -> list[list[Member]]:
    members.sort(key=lambda m: (m.at, m.row.job_uuid))
    chains: list[list[Member]] = []
    for m in members:
        if chains and m.at - chains[-1][-1].at <= quiet:
            chains[-1].append(m)
        elif m.how != STAND_IN:
            chains.append([m])
    return chains


def i_findings(ctx: Context) -> list[Finding]:
    p, _now = ctx.p, ctx.now
    by = _matched(ctx)
    stand_ins = _stand_ins(ctx)
    out = []
    for key, members in sorted(by.items()):
        reads = {
            (m.row.attempt.queue, m.row.attempt.exit_status, m.row.attempt.signal_reason)
            for m in members
            if m.how == READ
        }
        cls = key.split("/", 1)[1] if "/" in key else signatures.HUGGING_FACE
        taken = {m.row.job_uuid for m in members}
        for row in stand_ins:
            shape = (row.attempt.queue, row.attempt.exit_status, row.attempt.signal_reason)
            if shape in reads and row.job_uuid not in taken and incident_key(row, cls) == key:
                members.append(Member(row, row.attempt.finished_at, STAND_IN))  # type: ignore[arg-type]
        subjects: set[str] = set()
        for chain in _chains(members, _gap(p, members[0].row.pool)):
            finding = _incident(ctx, key, cls, chain, subjects)
            if finding is not None:
                out.append(finding)
    return out


def _gap(p: Params, pool: str) -> timedelta:
    """Attempts this far apart are one rule-I incident. A perf-eval pool's
    jobs run 15 to 300 minutes and their retries queue behind each other (one
    at a time on MI300), so one build's failures span hours there."""
    return p.perf_quiet if config.is_perf(pool) else p.quiet


def _words(gap: timedelta) -> str:
    minutes = int(gap.total_seconds() // 60)
    return f"{minutes // 60} hours" if minutes >= 120 and minutes % 60 == 0 else f"{minutes} minutes"


def _incident(
    ctx: Context, key: str, cls: str, chain: list[Member], taken: set[str]
) -> Finding | None:
    p, now = ctx.p, ctx.now
    opened, last = chain[0].at, chain[-1].at
    # Perf-eval incidents stop at P1, like Hugging Face's: no merge waits on
    # perf-eval.
    capped = cls == signatures.HUGGING_FACE or config.is_perf(chain[0].row.pool)
    gap = _gap(p, chain[0].row.pool)
    ids = [m.row.job_uuid for m in chain]
    subject = stable_subject(ctx, "I", key, ids, opened, last, taken)
    ep = ctx.open.get(("I", subject))
    jobs: dict[tuple[int, str], Job] = {}
    how: dict[tuple[int, str], set[str]] = defaultdict(set)
    member_ids = {m.row.job_uuid: m for m in chain}
    for m in chain:
        job = ctx.job_of(m.row)
        if job is not None:
            jobs[job.key] = job
            how[job.key].add(m.how)
    settled = all(j.stays_failed is not None for j in jobs.values())
    holds = now - last <= gap or not settled
    if not holds and ep is None:
        return None
    builds = {m.row.attempt.build_number for m in chain}
    stayed: list[tuple[datetime, Job]] = sorted(
        (
            (_stayed_at(j, member_ids, opened), j)
            for j in jobs.values()
            if j.stays_failed and j.known_at is not None
        ),
        key=lambda item: (item[0], item[1].key),
    )
    p1_at = stayed[0][0] if stayed else None
    # The ladder: jobs that stayed failed with the line on their last
    # automatic attempt.
    read_jobs = {k for k, kinds in how.items() if READ in kinds}
    read_groups = {jobs[k].grp for k in read_jobs}
    reads_ok = len(read_jobs) >= p.ladder_reads and len(read_groups) >= 2
    counted: list[tuple[datetime, Job, bool]] = []
    for at, job in stayed:
        if job.hit is None or job.hit.job_uuid not in member_ids:
            continue
        stand = member_ids[job.hit.job_uuid].how in (STAND_IN, STOP)
        counted.append((at, job, stand))
    p0_at = None
    if not capped:
        eff: list[Job] = []
        for at, job, stand in counted:
            if stand and not (reads_ok and job.grp in read_groups):
                continue
            eff.append(job)
            if (
                len(eff) >= p.ladder_jobs
                and len({j.unit for j in eff}) >= p.ladder_units
                and len({j.grp for j in eff}) >= p.ladder_groups
            ):
                p0_at = at
                break
    two_builds_at = None
    seen_builds: set[int] = set()
    for m in chain:
        seen_builds.add(m.row.attempt.build_number)
        if len(seen_builds) >= 2:
            two_builds_at = m.at
            break
    if p0_at is not None:
        tier, at = Tier.P0, p0_at
    elif p1_at is not None:
        tier, at = Tier.P1, p1_at
    else:
        tier, at = Tier.P2, opened
    day_only = cls == signatures.PODS and p1_at is None and two_builds_at is None
    if cls == signatures.PODS and tier is Tier.P2 and two_builds_at is not None:
        at = two_builds_at
    recovered = p1_at is None and bool(jobs) and all(j.recovered for j in jobs.values())
    recovered_at = max((j.recovered_at for j in jobs.values() if j.recovered_at), default=None)
    first_read = next((m.row for m in chain if m.how == READ), None)
    lead = first_read or chain[0].row
    where = f"{_pool_words(chain, lead)}, " if cls in _POOL_CLASSES else ""
    title = f"look at {signatures.LOOK_AT[cls]}: {where}{_action(lead)}"
    nodes = {m.row.attempt.node for m in chain if m.row.attempt.node}
    groups = {jobs[k].grp for k in jobs}
    lines: list[Line] = [_lead_line(lead, read=first_read is not None)]
    if recovered:
        lines.append(text(f"Recovered by retry at {hhmm(recovered_at)}."))
    lines.append(text(_tally(list(jobs.values()), chain[0].row.pool, nodes)))
    if not capped:
        now_jobs = [j for _, j, _ in counted]
        lines.append(
            text(
                f"Pages when {p.ladder_jobs} jobs from {p.ladder_units}+ pull requests or main builds in"
                f" {p.ladder_groups}+ steps stay failed this way (now {plural(len(now_jobs), 'job')}"
                + (
                    f" from {units_words(j.unit for j in now_jobs)} in {plural(len({j.grp for j in now_jobs}), 'step')}"
                    if now_jobs
                    else ""
                )
                + ")."
            )
        )
    elif cls == signatures.HUGGING_FACE:
        lines.append(text("A Hugging Face problem stops at P1."))
    else:
        lines.append(text("A perf-eval problem stops at P1: no merge waits on perf-eval."))
    ordered = sorted(jobs.values(), key=lambda j: j.first.attempt.finished_at)  # type: ignore[arg-type, return-value]
    # The lead line shows its job; the count line how it ended.
    lead_job = ctx.job_of(lead)
    others = [j for j in ordered if lead_job is None or j.key != lead_job.key]
    lines += [job_line(j) for j in others[:_LEDGER_ROWS]]
    if len(others) > _LEDGER_ROWS:
        lines.append(text(f"... and {len(others) - _LEDGER_ROWS} more jobs"))
    end_at = last + gap if not holds else None
    day: tuple[tuple[str, Line], ...] = ()
    line_id = f"pods:{subject}"
    # The line is about one build. Once the incident has its own thread, the
    # posted line says so and keeps to that build's jobs.
    day_build = sorted(builds)[0] if day_only else ep.details.get("day_build") if ep is not None else None
    own = [j for j in ordered if j.build_number == day_build]
    if own and (day_only or (ep is not None and line_id in ep.details.get("day", ()))):
        if not day_only:
            outcome: Line = text(
                "stayed failed: now a P1 thread" if p1_at is not None else "a second build was hit: now its own message"
            )
        elif recovered:
            outcome = (
                Text("recovered by "),
                retry_ref(ctx, [r for j in own for r in j.rows]),
                Text(f" at {utc(recovered_at, own[0].first.attempt.finished_at)}"),
            )
        elif any(j.stays_failed is None for j in own):
            outcome = text("waiting for its automatic retry")
        else:
            outcome = ()
        said = next((m.row for m in chain if m.how == READ and m.row.attempt.build_number == day_build), own[0].first)
        day = ((line_id, _pods_line(own, said, outcome)),)
    return Finding(
        rule="I",
        subject=subject,
        key=key,
        tier=tier,
        at=at,
        holds=holds,
        started_at=opened,
        title=title,
        lines=tuple(lines),
        groups=frozenset(groups),
        pool=chain[0].row.pool,
        end_at=end_at,
        end_reason=None if holds else ("recovered by retry" if recovered else f"{_words(gap)} without a matching job"),
        day_lines=day,
        day_only=day_only,
        cls=cls,
        details={
            **({"day_build": day_build} if day_only else {}),
            "recovered": recovered,
            "jobs": len(jobs),
            "counted": len(counted),
            "groups": sorted(groups)[:50],
            "steps": sorted({jobs[k].first.attempt.step_key or "" for k in jobs})[:50],
            **identity(ids, opened, last),
        },
    )


def _lead_line(lead: AttemptRow, *, read: bool) -> Line:
    """The incident's first job with the line (else its first job): where it
    ran, linked, and the line or what its fields show. A field row's log is
    never read; a runner stop's was, without a known line."""
    a = lead.attempt
    parts: list[Any] = [
        *build_ref(a),
        f" · {clip(a.label)} · {config.pool_name(lead.pool, a.queue)} · {ended(a)}",
    ]
    if a.node:
        parts.append(f" · node {clip(a.node, 60)}")
    action = signatures.FIELD_ACTIONS.get(lead.signature or "")
    if read and lead.line:
        parts += [" · ", *read_line(lead)]
    elif lead.signature == signatures.PRE_TEST_STOP:
        parts += [f" · {action}", *((": ", *read_line(lead)) if lead.line else ())]
    elif action is not None and a.started_at is not None:
        # `ended` already says when a job never started.
        parts.append(f" · from the job's fields: {action}")
    return text(*parts)


def _tally(jobs: list[Job], pool: str, nodes: set[str]) -> str:
    """`2 jobs on 2 pull requests failed this way, on 1 node: 1 stayed
    failed, 1 recovered by retry.`"""
    where = (
        plural(len({j.build_number for j in jobs}), "perf-eval build")
        if config.is_perf(pool)
        else units_words(j.unit for j in jobs)
    )
    stayed = sum(1 for j in jobs if j.stays_failed)
    recovered = sum(1 for j in jobs if j.recovered)
    # Settled without a retry run: its build ended before the retry started.
    never = sum(1 for j in jobs if j.stays_failed is False and not j.recovered)
    waiting = sum(1 for j in jobs if j.stays_failed is None)
    if len(jobs) == 1:
        how = (
            "and stayed failed" if stayed
            else "and recovered by retry" if recovered
            else "and was never retried" if never
            else "and waits for its retry"
        )
        return f"1 job on {where} failed this way {how}."
    counts = (
        (stayed, "stayed failed"),
        (recovered, "recovered by retry"),
        (never, "never retried"),
        (waiting, "waiting for a retry"),
    )
    on = f", on {plural(len(nodes), 'node')}" if nodes else ""
    return f"{len(jobs)} jobs on {where} failed this way{on}: " + ", ".join(f"{n} {what}" for n, what in counts if n) + "."


def _pods_line(ordered: list[Job], lead: AttemptRow, outcome: Line) -> Line:
    """Pods that never started on one build (`ordered`, its jobs): the jobs,
    the pool, the build (linked to the first job), how they ended, the line
    the job events showed, and what happened next."""
    first = ordered[0].first
    labels = [clip(j.first.attempt.label) for j in ordered]
    jobs = (
        labels[0]
        if len(labels) == 1
        else f"{len(labels)} jobs: " + ", ".join(labels[:3]) + (f" and {len(labels) - 3} more" if len(labels) > 3 else "")
    )
    said: Line = ()
    if lead.line and lead.signature not in signatures.FIELD_ACTIONS:
        # The line the signature matched, read from the job's events.
        said = (Text(f"{_action(lead)}: "), *read_line(lead))
    elif lead.signature in signatures.FIELD_ACTIONS and lead.attempt.started_at is not None:
        # From its fields alone (its log is never read); `ended` already
        # says when a job never started.
        said = text(signatures.FIELD_ACTIONS[lead.signature or ""])
    # What, where, then the build, as the other kinds.
    return daily(
        "Pods",
        jobs,
        config.pool_name(first.pool, first.attempt.queue),
        build_ref(first.attempt),
        ended(first.attempt),
        said,
        outcome,
    )


def _stayed_at(job: Job, members: dict[str, Member], opened: datetime) -> datetime:
    """When a job of the incident was known to stay failed: its last
    automatic attempt's finish, but not before it joined the incident."""
    known = job.known_at or opened
    member = members.get(job.hit.job_uuid) if job.hit is not None else None
    return max(known, member.at if member is not None else opened)


def _pool_words(chain: list[Member], lead: AttemptRow) -> str:
    """The pool, or the queues of an incident on unlisted `amd_` queues."""
    others = sorted({m.row.attempt.queue for m in chain} - {lead.attempt.queue})
    if lead.pool != config.OTHER_POOL or not others:
        return config.pool_name(lead.pool, lead.attempt.queue)
    return f"{lead.attempt.queue} and " + (others[0] if len(others) == 1 else f"{len(others)} more queues")


def _action(row: AttemptRow) -> str:
    name = row.signature or ""
    if name in signatures.FIELD_ACTIONS:
        return signatures.FIELD_ACTIONS[name]
    sig = signatures.by_name().get(name)
    if sig is None:
        return name
    found = sig.regex.search(row.line or "")
    m1 = found.group(1) if found and found.groups() and found.group(1) else ""
    return sig.action.format(m1=m1)


# ---------------------------------------------------------------------------
# U
# ---------------------------------------------------------------------------


def u_matches(row: AttemptRow) -> bool:
    a = row.attempt
    if ignored(a) or not config.is_gpu_queue(a.queue):
        return False
    return (a.started_at is None and (a.exit_status == -1 or a.signal_reason == "STACK_ERROR")) or (
        a.signal_reason == "PROCESS_RUN_ERROR"
    )


def u_findings(ctx: Context) -> list[Finding]:
    p, now = ctx.p, ctx.now
    by: dict[str, list[AttemptRow]] = defaultdict(list)
    for row in ctx.all_rows():
        if u_matches(row) and row.attempt.finished_at is not None:
            by[row.pool].append(row)
    out = []
    for pool, rows in sorted(by.items()):
        rows.sort(key=lambda r: (r.attempt.finished_at, r.job_uuid))
        chains: list[list[AttemptRow]] = []
        for row in rows:
            if chains and row.attempt.finished_at - chains[-1][-1].attempt.finished_at <= p.quiet:  # type: ignore[operator]
                chains[-1].append(row)
            else:
                chains.append([row])
        taken: set[str] = set()
        for chain in chains:
            fire = None
            builds: set[int] = set()
            for i, row in enumerate(chain):
                builds.add(row.attempt.build_number)
                if i + 1 >= p.u_attempts and len(builds) >= p.u_builds:
                    fire = row.attempt.finished_at
                    break
            if fire is None:
                continue
            start = chain[0].attempt.finished_at
            last = chain[-1].attempt.finished_at
            assert start is not None and last is not None
            ids = [r.job_uuid for r in chain]
            subject = stable_subject(ctx, "U", f"pool:{pool}", ids, start, last, taken)
            ep = ctx.open.get(("U", subject))
            holds = now - last <= p.quiet
            if not holds and ep is None:
                continue
            reasons = Counter(
                f"exit {r.attempt.exit_status}" + (f", {r.attempt.signal_reason}" if r.attempt.signal_reason else "")
                for r in chain
            )
            all_builds = sorted({r.attempt.build_number for r in chain})
            name = config.pool_name(pool, chain[-1].attempt.queue)
            newest = chain[-1].attempt
            out.append(
                Finding(
                    rule="U",
                    subject=subject,
                    key=f"pool:{pool}/pods",
                    tier=Tier.P1,
                    at=fire,
                    holds=holds,
                    started_at=start,
                    title=f"look at the pool's Kubernetes nodes or the image: {name} is not starting jobs",
                    lines=(
                        text("Newest: ", *build_ref(newest), f" · {clip(newest.label)} · {ended(newest)}"),
                        text(
                            f"{plural(len(chain), 'attempt')} on {plural(len(all_builds), 'build')} never started"
                            f" or never connected their containers since {hhmm(start)} (retried or not): "
                            + ", ".join(f"{k} ×{v}" for k, v in reasons.most_common(4))
                        ),
                    ),
                    pool=pool,
                    end_at=None if holds else last + p.quiet,
                    end_reason=None if holds else "30 minutes without a never-started job",
                    details=identity(ids, start, last),
                )
            )
    return out


# ---------------------------------------------------------------------------
# N
# ---------------------------------------------------------------------------


def _lost(job: Job) -> bool:
    hit = job.hit
    return (
        hit is not None
        and bool(job.stays_failed)
        and kind_of(hit.attempt) == LOST_AGENT
        and not hit.signature
        and job.first.attempt.queue != config.GATE_QUEUE
        and not ignored(hit.attempt)
    )


def n_findings(ctx: Context) -> list[Finding]:
    p, now = ctx.p, ctx.now
    by: dict[str, list[Job]] = defaultdict(list)
    for job in ctx.jobs.values():
        if _lost(job):
            by[job.pool].append(job)
    out = []
    for pool, jobs in sorted(by.items()):
        jobs.sort(key=lambda j: j.known_at)  # type: ignore[arg-type, return-value]
        incidents: list[dict[str, Any]] = []
        cur: dict[str, Any] | None = None
        for i, job in enumerate(jobs):
            t = job.known_at
            assert t is not None
            window = [x for x in jobs[: i + 1] if t - x.known_at <= p.n_window]  # type: ignore[operator]
            if len({x.source for x in window}) >= p.n_sources:
                if cur is not None and t - cur["last"] <= p.n_window:
                    cur["last"] = t
                else:
                    cur = {"opened": t, "last": t, "jobs": [], "p0": None}
                    incidents.append(cur)
                for x in window:
                    if x not in cur["jobs"]:
                        cur["jobs"].append(x)
            elif cur is not None and t - cur["last"] <= p.n_window:
                cur["jobs"].append(job)
                cur["last"] = t
            if (
                cur is not None
                and cur["p0"] is None
                and len(cur["jobs"]) >= p.n_p0_jobs
                and len({x.unit for x in cur["jobs"]}) >= p.ladder_units
                and len({x.grp for x in cur["jobs"]}) >= p.ladder_groups
            ):
                cur["p0"] = t
        taken: set[str] = set()
        for inc in incidents:
            ids = [j.first.job_uuid for j in inc["jobs"]]
            subject = stable_subject(ctx, "N", f"pool:{pool}", ids, inc["opened"], inc["last"], taken)
            ep = ctx.open.get(("N", subject))
            holds = now - inc["last"] <= p.n_window
            if not holds and ep is None:
                continue
            members: list[Job] = inc["jobs"]
            reasons = Counter(j.hit.attempt.signal_reason or "none" for j in members if j.hit)
            name = config.pool_name(pool, members[-1].first.attempt.queue)
            lines: list[Line] = [
                text("Newest: ", *job_line(members[-1])),
                text(
                    f"{plural(len(members), 'job')} on {units_words(j.unit for j in members)} in"
                    f" {plural(len({j.grp for j in members}), 'step')} lost their agent and stayed failed, from"
                    f" {sources_words(j.source for j in members)}; signal reasons: "
                    + ", ".join(f"{k} ×{v}" for k, v in reasons.most_common(3))
                ),
                text(
                    f"Pages when {p.n_p0_jobs} such jobs come from {p.ladder_units}+ pull requests or main builds"
                    f" in {p.ladder_groups}+ steps."
                ),
            ]
            lines += [job_line(j) for j in members[-_LEDGER_ROWS:]]
            out.append(
                Finding(
                    rule="N",
                    subject=subject,
                    key=f"pool:{pool}",
                    tier=Tier.P0 if inc["p0"] else Tier.P1,
                    at=inc["p0"] or inc["opened"],
                    holds=holds,
                    started_at=inc["opened"],
                    title=f"look at the pool's agents: jobs on {name} lose their agent",
                    lines=tuple(lines),
                    groups=frozenset(j.grp for j in members),
                    pool=pool,
                    end_at=None if holds else inc["last"] + p.n_window,
                    end_reason=None if holds else "30 minutes without a lost agent",
                    details=identity(ids, inc["opened"], inc["last"]),
                )
            )
    return out


# ---------------------------------------------------------------------------
# P2 lines: agents, gpu, node
# ---------------------------------------------------------------------------


def _due(track: dict[str, Any], key: str, now: datetime, every: timedelta) -> bool:
    before = parse(track.get(key))
    if before is not None and now - before <= every:
        return False
    track[key] = now.isoformat()
    return True


# An agents line is rewritten as its jobs settle, for this long at most.
_AGENT_LINE_KEEP = timedelta(hours=24)
_AGENT_LINE_JOBS = 200


def infra_lines(ctx: Context, *, silent: bool = False) -> list[tuple[str, Line]]:
    """New `agents`, `gpu` and `node` lines. `silent` (the first evaluation)
    writes none down for `agents_updates`."""
    now = ctx.now
    track = ctx.track.setdefault("p2", {})
    written: dict[str, Any] = ctx.track.setdefault("agents_lines", {})
    rows = [
        r
        for r in ctx.rows.values()
        if r.attempt.finished_at is not None and not ignored(r.attempt) and r.attempt.finished_at <= now
    ]
    out: list[tuple[str, Line]] = []
    lost: dict[str, list[AttemptRow]] = defaultdict(list)
    fault: dict[str, list[AttemptRow]] = defaultdict(list)
    node: dict[str, list[AttemptRow]] = defaultdict(list)
    for r in rows:
        kind = kind_of(r.attempt)
        unsigned = not r.signature
        if kind == LOST_AGENT and unsigned:
            lost[r.pool].append(r)
        if kind == GPU_FAULT and unsigned:
            fault[r.pool].append(r)
        if r.attempt.node and ((kind in (LOST_AGENT, GPU_FAULT) and unsigned) or r.signature == signatures.PRE_TEST_STOP):
            node[r.attempt.node].append(r)
    for pool, items in sorted(lost.items()):
        win = [r for r in items if now - r.attempt.finished_at <= timedelta(minutes=30)]  # type: ignore[operator]
        builds = {r.attempt.build_number for r in win}
        if len(win) >= 5 and len(builds) >= 2 and _due(track, f"agents:{pool}", now, timedelta(hours=6)):
            line_id = f"agents:{pool}:{iso(now)}"
            if not silent:
                written[line_id] = {"jobs": [r.job_uuid for r in win][:_AGENT_LINE_JOBS], "at": iso(now)}
            out.append((line_id, _agents_line(ctx, win)))
    for pool, items in sorted(fault.items()):
        win = [r for r in items if now - r.attempt.finished_at <= timedelta(hours=3)]  # type: ignore[operator]
        sources = {source_of(r.attempt) for r in win}
        if len(sources) >= 3 and _due(track, f"gpu:{pool}", now, timedelta(hours=24)):
            out.append(
                (
                    f"gpu:{pool}:{iso(now)}",
                    daily(
                        "GPU",
                        _pool_name(win),
                        f"GPU-fault exits in 3 h from {sources_words(sources)}: {exits(win)}",
                        job_refs(win),
                        _nodes(win),
                    ),
                )
            )
    for name, items in sorted(node.items()):
        win = [r for r in items if now - r.attempt.finished_at <= timedelta(hours=24)]  # type: ignore[operator]
        sources = {source_of(r.attempt) for r in win}
        if len(win) >= 3 and len(sources) >= 2 and _due(track, f"node:{name}", now, timedelta(days=7)):
            stops = sum(1 for r in win if r.signature == signatures.PRE_TEST_STOP)
            out.append(
                (
                    f"node:{name}:{iso(now)}",
                    daily(
                        "Node",
                        clip(name, 60),
                        _pool_name(win),
                        f"{len(win)} lost agents, GPU faults or runner stops in 24 h from {sources_words(sources)}"
                        + (f" ({plural(stops, 'runner stop')} before the tests)" if stops else ""),
                        job_refs(win),
                        exits(win),
                    ),
                )
            )
    return out


def agents_updates(ctx: Context) -> list[tuple[str, Line]]:
    """Agents lines written on earlier evaluations, with how their jobs
    stand now: offered again (the board rewrites a posted line in place)
    until every job recovered or stayed failed, for 24 hours at most."""
    written: dict[str, Any] = ctx.track.setdefault("agents_lines", {})
    out: list[tuple[str, Line]] = []
    for line_id, entry in list(written.items()):
        at = parse(entry.get("at")) if isinstance(entry, dict) else None
        rows = [ctx.rows[u] for u in entry.get("jobs", ()) if u in ctx.rows] if at is not None else []
        if at is None or not rows or ctx.now - at > _AGENT_LINE_KEEP:
            del written[line_id]
            continue
        if at >= ctx.now:
            continue
        out.append((line_id, _agents_line(ctx, rows)))
        jobs = [ctx.job_of(r) for r in rows]
        if all(job is not None and job.stays_failed is not None for job in jobs):
            del written[line_id]
    return out


def _agents_line(ctx: Context, win: list[AttemptRow]) -> Line:
    builds = {r.attempt.build_number for r in win}
    jobs = len({(r.attempt.build_number, r.attempt.label) for r in win})
    lost = f"{len(win)} jobs" if jobs == len(win) else f"{len(win)} attempts of {plural(jobs, 'job')}"
    return daily(
        "Agents",
        _pool_name(win),
        f"{lost} lost their agent (exit -1) in 30 min on {plural(len(builds), 'build')}",
        job_refs(win),
        _nodes(win),
        _outcomes(ctx, win),
    )


def _pool_name(rows: list[AttemptRow]) -> str:
    pools = sorted({config.pool_name(r.pool, r.attempt.queue) for r in rows})
    return ", ".join(pools[:3]) + (f" and {len(pools) - 3} more" if len(pools) > 3 else "")


def _nodes(rows: list[AttemptRow]) -> str | None:
    names = sorted({clip(r.attempt.node, 60) for r in rows if r.attempt.node})
    if not names:
        return None
    return ("node " if len(names) == 1 else "nodes: ") + ", ".join(names[:3]) + (
        f" and {len(names) - 3} more" if len(names) > 3 else ""
    )


def _outcomes(ctx: Context, rows: list[AttemptRow]) -> str | None:
    """How these jobs stand: recovered by retry, stayed failed, settled with
    no retry run (its build ended first), or still waiting for one."""
    jobs = {job.key: job for job in (ctx.job_of(r) for r in rows) if job is not None}
    counts = (
        (sum(1 for job in jobs.values() if job.recovered), "recovered by retry"),
        (sum(1 for job in jobs.values() if job.stays_failed), "stayed failed"),
        (sum(1 for job in jobs.values() if job.stays_failed is False and not job.recovered), "never retried"),
        (sum(1 for job in jobs.values() if job.stays_failed is None), "waiting for a retry"),
    )
    return ", ".join(f"{n} {what}" for n, what in counts if n) or None


def pods_groups(findings: Iterable[Finding]) -> set[str]:
    return {f.subject for f in findings if f.rule == "I" and f.cls == signatures.PODS}
