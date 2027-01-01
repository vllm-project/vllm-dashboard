"""The ROCm alert rules of docs/rocm-rules.md as a `RuleSet` (pure).

Every evaluation (`monitor`) records what the reads showed: signatures,
recoveries, whether jobs stay failed, group results, and rule M. Good
evaluations (`evaluate`) then run the rules and the board:

- K, F, R, W (`failures`): test groups and gate steps failing;
- I, U, N (`infra`): infrastructure lines, pools not starting, lost agents;
- Q, H, S, S per pool, A, B, C (`queues`): waiting and starting;
- the perf-eval pools: S per pool, A, U and I's pods lines only (their jobs
  are kept apart from ci's, so no ci count includes them), and a P2 line
  when one cannot be scanned (not rule M: ci is still checked);
- the P2 lines of the daily message;
- threads, paging and lifecycle (`threads`).
"""

from __future__ import annotations

import copy
import re
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any

from alerting.rocm import config, facts, failures, infra, queues, signatures
from alerting.rocm.config import Config, Params
from alerting.rocm.context import Context, remember_retries
from alerting.rocm.engine import Evaluation, RuleOutcome
from alerting.rocm.findings import Finding, hhmm, minutes, parse, text
from alerting.rocm.model import (
    Action,
    AttemptRow,
    Edit,
    EngineState,
    EpisodeRow,
    GroupResultRow,
    JobAttempt,
    LogRequest,
    Mention,
    Message,
    Observations,
    PassCheckRequest,
    Post,
    ReadHints,
    ReadStatus,
    Reply,
    ThreadRow,
    ThreadStatus,
    Tier,
    edit_delivery_id,
    reply_delivery_id,
    root_delivery_id,
)
from alerting.rocm.threads import Board

# About 11 to 21 points a check; a check over the point budget is deferred
# and stays asked for.
_PASS_CHECKS_PER_EVALUATION = 30
# A check that failed to load this often is still asked for, but no longer
# required: its build counts as no pass yet.
PASS_CHECK_TRIES = 3
_BUILD_READS_PER_EVALUATION = 20
# A checked pass span is not asked for again while the read overlap can
# present it again.
_CHECKED_KEEP = timedelta(hours=1)
_FAILED_READS_KEPT = 10


def _builds_done(state: EngineState, obs: Observations) -> dict[int, datetime]:
    """Builds known finished: kept in the tracker, and this evaluation's
    reads."""
    tracker = next(
        (e for e in state.episodes if e.rule == "T" and e.subject == "track" and e.status == "open"),
        None,
    )
    kept = tracker.details.get("builds_done", {}) if tracker is not None else {}
    out: dict[int, datetime] = {}
    if isinstance(kept, dict):
        for number, at in kept.items():
            when = parse(at)
            if when is not None and str(number).isdigit():
                out[int(number)] = when
    for build in obs.build_states:
        if build.finished_at is not None:
            out[build.build_number] = build.finished_at
    return out


def _check_groups(state: EngineState) -> dict[str, set[str]]:
    """Groups whose K count or main streak only a pass check can end: a
    failure after the group's last pass, or a main failure after main's
    last pass. Values: the step keys of their failed jobs."""
    last: dict[str, datetime] = {}
    last_main: dict[str, datetime] = {}
    for g in state.group_results:
        if g.result == "passed":
            last[g.grp] = max(last.get(g.grp, g.at), g.at)
            if g.is_main:
                last_main[g.grp] = max(last_main.get(g.grp, g.at), g.at)
    keys: dict[str, set[str]] = defaultdict(set)
    failed: list[tuple[str, datetime, bool]] = []
    for row in state.attempts:
        if row.attempt.step_key:
            keys[row.grp].add(row.attempt.step_key)
        if row.attempt.finished_at is not None:
            failed.append((row.grp, row.attempt.finished_at, config.is_main(row.attempt.branch)))
    failed += [(g.grp, g.at, g.is_main) for g in state.group_results if g.result == "failed"]
    out: dict[str, set[str]] = {}
    for grp, at, main in failed:
        after_pass = grp not in last or at > last[grp]
        after_main_pass = main and (grp not in last_main or at > last_main[grp])
        if after_pass or after_main_pass:
            out[grp] = keys[grp]
    return out


def _checks_memory(episodes: Sequence[EpisodeRow]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Pass checks asked for and not read yet (by build), and pass spans
    already checked (by job uuid)."""
    ep = next(
        (e for e in episodes if e.rule == "T" and e.subject == "checks" and e.status == "open"),
        None,
    )
    details = ep.details if ep is not None else {}
    pending = details.get("pending")
    checked = details.get("checked")
    return (
        copy.deepcopy(dict(pending)) if isinstance(pending, dict) else {},
        dict(checked) if isinstance(checked, dict) else {},
    )


def _pass_memory(episodes: Sequence[EpisodeRow]) -> dict[str, Any]:
    """The pass spans remembered in the checks episode (`facts.remember_passes`)."""
    ep = next(
        (e for e in episodes if e.rule == "T" and e.subject == "checks" and e.status == "open"),
        None,
    )
    details = ep.details if ep is not None else {}
    memory = details.get("passes")
    return copy.deepcopy(dict(memory)) if isinstance(memory, dict) else {}


def _checks_wanted(
    state: EngineState, passes: Sequence[JobAttempt], checked: Mapping[str, Any]
) -> dict[str, dict[str, Any]]:
    """Builds to check: a passed shard of a group whose count or main streak
    is open. A label without a shard part is decided by its pass span, and a
    `Shard k/N` group usually by its shards' spans first (`remember_passes`);
    the check stays for the rest ("Shard 2" without a total, a span not
    read)."""
    groups = _check_groups(state)
    stored = {(g.grp, g.build_number) for g in state.group_results if g.result == "passed"}
    out: dict[str, dict[str, Any]] = {}
    for passed in passes:
        if (
            passed.finished_at is None
            or not passed.step_key
            or passed.job_uuid in checked
            or not config.is_shard(passed.label)
            or not config.in_scope(pipeline=passed.pipeline, queue=passed.queue, step_key=passed.step_key)
        ):
            continue
        grp = config.group_of(label=passed.label, queue=passed.queue, step_key=passed.step_key)
        if grp not in groups or (grp, passed.build_number) in stored:
            continue
        entry = out.setdefault(
            str(passed.build_number),
            {
                "keys": [],
                "jobs": [],
                "groups": [],
                "at": passed.finished_at.isoformat(),
                "main": config.is_main(passed.branch),
            },
        )
        entry["keys"] = sorted({*entry["keys"], passed.step_key, *groups[grp]})
        entry["groups"] = sorted({*entry["groups"], grp})
        entry["jobs"] = sorted({*entry["jobs"], passed.job_uuid})
        entry["at"] = min(entry["at"], passed.finished_at.isoformat())
    return out


def _merge_checks(pending: dict[str, Any], wanted: Mapping[str, dict[str, Any]]) -> None:
    for build, entry in wanted.items():
        old = pending.get(build)
        if not isinstance(old, dict):
            pending[build] = dict(entry)
            continue
        pending[build] = {
            "keys": sorted({*old.get("keys", ()), *entry["keys"]}),
            "jobs": sorted({*old.get("jobs", ()), *entry["jobs"]}),
            "groups": sorted({*old.get("groups", ()), *entry["groups"]}),
            "at": min(str(old.get("at") or entry["at"]), entry["at"]),
            "main": bool(old.get("main")) or entry["main"],
            "failed": _tries_failed(old),
        }


def _tries_failed(entry: Mapping[str, Any]) -> int:
    failed = entry.get("failed")
    return failed if isinstance(failed, int) else 0


def unreadable_checks(episodes: Sequence[EpisodeRow]) -> dict[str, list[tuple[int, int]]]:
    """Pass checks that failed to load `PASS_CHECK_TRIES` times, by group:
    (build, failed tries)."""
    pending, _ = _checks_memory(episodes)
    out: dict[str, list[tuple[int, int]]] = defaultdict(list)
    for build, entry in sorted(pending.items()):
        if build.isdigit() and isinstance(entry, dict) and _tries_failed(entry) >= PASS_CHECK_TRIES:
            for grp in entry.get("groups", ()):
                out[str(grp)].append((int(build), _tries_failed(entry)))
    return dict(out)


def _read_failures(
    d: dict[str, Any], kind: str, now: datetime, *, ok: bool, failed: set[str], after: timedelta
) -> str | None:
    """Rule M for reads that fail now and then: 2+ reads failed (different
    jobs, or for events different evaluations), none succeeded, and the
    failures themselves span `monitor_after` (60 minutes), so a short burst
    that stops never fires. One job whose log cannot be read is not the
    monitor failing. A successful read resets the clock; failures that stop
    for `monitor_after` end it (nothing was due)."""
    key = f"{kind.replace(' ', '_')}_failing"
    if ok:
        d.pop(key, None)
        return None
    entry = d.get(key) if isinstance(d.get(key), dict) else None
    if failed:
        entry = dict(entry or {"since": now.isoformat(), "failed": []})
        entry["last"] = now.isoformat()
        entry["failed"] = sorted({*entry.get("failed", ()), *failed})[:_FAILED_READS_KEPT]
        d[key] = entry
    if entry is None:
        return None
    since, last = parse(entry.get("since")), parse(entry.get("last"))
    if since is None or last is None or now - last >= after:
        d.pop(key, None)
        return None
    if len(entry.get("failed", ())) >= 2 and last - since >= after:
        return f"{kind} reads have failed since {hhmm(since)} and none has succeeded"
    return None


@dataclass(frozen=True)
class Recorded:
    """Every ledger row, and ci's jobs and group results apart from the
    perf-eval pools' jobs."""

    rows: dict[str, AttemptRow]
    changed: dict[str, AttemptRow]
    jobs: dict[tuple[int, str], facts.Job]
    failures: dict[tuple[str, int], facts.GroupFailure]
    results: dict[str, list[facts.Result]]
    group_rows: list[GroupResultRow]
    perf_jobs: dict[tuple[int, str], facts.Job]
    # `facts.remember_passes`, kept in the checks episode.
    pass_memory: dict[str, Any]

    def split(self) -> tuple[dict[str, AttemptRow], dict[str, AttemptRow]]:
        """ci's rows and the perf-eval pools' rows."""
        ci: dict[str, AttemptRow] = {}
        perf: dict[str, AttemptRow] = {}
        for uuid, row in self.rows.items():
            (perf if config.is_perf(row.pool) else ci)[uuid] = row
        return ci, perf


class RocmRules:
    """The rules of docs/rocm-rules.md, wired to the engine."""

    def __init__(self, params: Params | None = None) -> None:
        self.params = params or Params()
        self._cache: tuple[Evaluation, Recorded] | None = None

    @property
    def log_keep(self) -> Sequence[re.Pattern[str]]:
        return signatures.KEEP_PATTERNS

    # ------------------------------------------------------------------
    # Reads the rules ask for
    # ------------------------------------------------------------------

    def hints(self, state: EngineState, obs: Observations, cfg: Config) -> ReadHints:
        # Pass checks: asked for until read, main builds first, then the
        # longest waiting; checks that keep failing last and not required.
        pending, checked = _checks_memory(state.episodes)
        _merge_checks(pending, _checks_wanted(state, obs.passes, checked))
        order = sorted(
            (
                (
                    _tries_failed(entry) >= PASS_CHECK_TRIES,
                    not entry.get("main"),
                    str(entry.get("at") or ""),
                    int(build),
                    entry,
                )
                for build, entry in pending.items()
                if build.isdigit() and isinstance(entry, dict) and entry.get("keys")
            ),
            key=lambda item: item[:4],
        )
        requests = {
            number: (tuple(sorted(entry["keys"])), not exhausted)
            for exhausted, _, _, number, entry in order[:_PASS_CHECKS_PER_EVALUATION]
        }
        done = _builds_done(state, obs)
        # Build states are read from ci only.
        ci_rows = [r for r in state.attempts if not config.is_perf(r.pool)]
        jobs = facts.jobs_of(ci_rows, obs.now, done)
        builds = sorted(facts.waiting_for_retry(jobs.values(), obs.now) - set(done))
        gate_log = None
        open_eps = {(e.rule, e.subject): e for e in state.episodes if e.status == "open"}
        uuid = queues.gate_log_due(
            open_eps, list(obs.gate_jobs), obs.now, self.params.h_log_every, self.params.h_after
        )
        if uuid is not None:
            job = next(j for j in obs.gate_jobs if j.job_uuid == uuid)
            gate_log = LogRequest(job_uuid=uuid, build_number=job.build_number, gate=True)
        return ReadHints(
            pass_checks=tuple(
                PassCheckRequest(build_number=b, step_keys=keys, required=required)
                for b, (keys, required) in requests.items()
            ),
            gate_log=gate_log,
            builds=tuple(builds[:_BUILD_READS_PER_EVALUATION]),
        )

    # ------------------------------------------------------------------
    # Recording (every evaluation)
    # ------------------------------------------------------------------

    def _record(self, ev: Evaluation) -> Recorded:
        if self._cache is not None and self._cache[0] is ev:
            return self._cache[1]
        now = ev.now
        rows = {r.job_uuid: r for r in ev.state.attempts}
        changed = facts.annotate(rows, ev.obs)
        rows.update(changed)
        done = _builds_done(ev.state, ev.obs)

        def jobs_by_scope() -> tuple[dict[tuple[int, str], facts.Job], dict[tuple[int, str], facts.Job]]:
            # ci's jobs alone give group results (K, F, R, W); build states
            # are read for ci only.
            ci = facts.jobs_of((r for r in rows.values() if not config.is_perf(r.pool)), now, done)
            perf = facts.jobs_of((r for r in rows.values() if config.is_perf(r.pool)), now, {})
            return ci, perf

        jobs, perf_jobs = jobs_by_scope()
        stays = facts.with_stays_failed(rows, [*jobs.values(), *perf_jobs.values()])
        rows.update(stays)
        changed.update(stays)
        if stays:
            jobs, perf_jobs = jobs_by_scope()
        group_failures = facts.group_failures(jobs.values())
        stored = {(g.grp, g.build_number, g.result): g for g in ev.state.group_results}
        relevant = {f.grp for f in group_failures.values()} | {
            g.grp for g in ev.state.group_results if g.result == "failed"
        }
        # Every other group with a row in the ledger (a failure whose log or
        # retry is not settled yet, among others): a pass check answered now
        # still counts for them.
        pending = frozenset(r.grp for r in rows.values() if not config.is_perf(r.pool)) - relevant
        checks = {c.build_number: c for c in ev.obs.pass_checks}
        memory, complete = facts.remember_passes(
            _pass_memory(ev.state.episodes), ev.obs.passes, ev.now, ev.cfg.lookback, good=ev.good
        )
        # A pass already stored keeps its row unless this one is newer (a
        # later retry of the build passed).
        seen = [
            p
            for p in [*complete, *facts.newest_passes(memory["newest"], relevant)]
            if (old := stored.get((p.grp, p.build_number, "passed"))) is None or old.at < p.at
        ]
        passes = facts.pass_results(ev.obs, jobs, relevant, checks, ledger=ev.good, pending=pending, seen=seen)
        new_rows = [
            r
            for r in [*facts.failure_rows(group_failures.values()), *passes]
            if stored.get((r.grp, r.build_number, r.result)) != r
        ]
        all_passes = {
            (g.grp, g.build_number): g for g in ev.state.group_results if g.result == "passed"
        }
        all_passes.update({(g.grp, g.build_number): g for g in passes})
        results = facts.results_by_group(group_failures.values(), all_passes.values())
        recorded = Recorded(
            rows=rows,
            changed=changed,
            jobs=jobs,
            failures=group_failures,
            results=dict(results),
            group_rows=new_rows,
            perf_jobs=perf_jobs,
            pass_memory=memory,
        )
        self._cache = (ev, recorded)
        return recorded

    # ------------------------------------------------------------------
    # Rule M (every evaluation)
    # ------------------------------------------------------------------

    def monitor(self, evaluation: Evaluation) -> RuleOutcome:
        rec = self._record(evaluation)
        threads, episodes, actions = self._monitor(evaluation, rec)
        return RuleOutcome(
            attempts=tuple(rec.changed.values()),
            group_results=tuple(rec.group_rows),
            threads=threads,
            episodes=(*episodes, self._checks(evaluation)),
            actions=actions,
        )

    def _checks(self, ev: Evaluation) -> EpisodeRow:
        """Every evaluation: drop the pass checks read, remember the pass
        spans they covered, count the failed tries of the others, and keep
        asking for them until they leave the look-back; and keep the pass
        memory of `facts.remember_passes`."""
        now = ev.now
        pending, checked = _checks_memory(ev.state.episodes)
        answered = {str(c.build_number) for c in ev.obs.pass_checks}
        for build in answered:
            entry = pending.pop(build, None)
            for uuid in entry.get("jobs", ()) if isinstance(entry, dict) else ():
                checked[str(uuid)] = now.isoformat()
        for passed in ev.obs.passes:
            if str(passed.build_number) in answered:
                checked[passed.job_uuid] = now.isoformat()
        _merge_checks(pending, _checks_wanted(ev.state, ev.obs.passes, checked))
        for health in ev.obs.health:
            build = health.name.removeprefix("pass_check:")
            entry = pending.get(build)
            if build != health.name and not health.ok and isinstance(entry, dict):
                entry["failed"] = _tries_failed(entry) + 1
        horizon = now - ev.cfg.lookback
        # A build whose groups all have a pass stored (from its pass spans)
        # needs no check.
        have_pass = {
            (g.grp, g.build_number)
            for g in (*ev.state.group_results, *self._record(ev).group_rows)
            if g.result == "passed"
        }
        pending = {
            b: e
            for b, e in pending.items()
            if isinstance(e, dict)
            and (parse(e.get("at")) or now) >= horizon
            and not (b.isdigit() and e.get("groups") and all((str(g), int(b)) in have_pass for g in e["groups"]))
        }
        checked = {
            u: t for u, t in checked.items() if (parse(t) or now) >= now - _CHECKED_KEEP
        }
        ep = next(
            (e for e in ev.state.episodes if e.rule == "T" and e.subject == "checks" and e.status == "open"),
            EpisodeRow("T:checks", "T", "checks", "open", now, now),
        )
        passes = self._record(ev).pass_memory
        return replace(
            ep, details={"pending": pending, "checked": checked, "passes": passes}, last_evidence_at=now
        )

    def _monitor(
        self, ev: Evaluation, rec: Recorded
    ) -> tuple[tuple[ThreadRow, ...], tuple[EpisodeRow, ...], tuple[Action, ...]]:
        p, now, state = self.params, ev.now, ev.state.state
        tracker = next(
            (e for e in ev.state.episodes if e.rule == "M" and e.status == "open"),
            EpisodeRow("M:monitor", "M", "monitor", "open", now, now),
        )
        d = dict(tracker.details)
        d.setdefault("since", now.isoformat())
        since = parse(d["since"]) or now
        last_good = now if ev.good else (state.last_good_at or since)
        pending = any(r.read_status is ReadStatus.PENDING for r in rec.rows.values())
        log_ok = any(read.ok for read in ev.obs.logs) or not pending
        last_log = now if log_ok else (state.last_log_read_ok_at or since)
        reasons = []
        events = [h for h in ev.obs.health if h.name == "events" and not h.deferred]
        # A perf-eval queue that cannot be scanned is not the monitor down:
        # ci is still checked, and `queues.scan_lines` says so in a P2 line.
        for kind, ok, failed in (
            (
                "log",
                any(read.ok for read in ev.obs.logs),
                {read.job_uuid for read in ev.obs.logs if not read.ok},
            ),
            ("job event", any(h.ok for h in events), {now.isoformat() for h in events if not h.ok}),
        ):
            failing = _read_failures(d, kind, now, ok=ok, failed=failed, after=p.monitor_after)
            if failing is not None:
                reasons.append(failing)
        if now - last_good >= p.monitor_after:
            reasons.append(f"no good evaluation since {hhmm(last_good)}: " + "; ".join(ev.reasons[:3]))
        if now - last_log >= p.monitor_after:
            reasons.append(f"logs waiting to be read have failed to load since {hhmm(last_log)}")
        thread = next(
            (t for t in ev.state.threads if t.thread_uid == d.get("thread") and t.status is ThreadStatus.OPEN),
            None,
        )
        actions: list[Action] = []
        threads: list[ThreadRow] = []
        if reasons and (thread is None or (ev.live and thread.root_mode == "shadow")):
            uid = thread.thread_uid if thread else f"monitor#{now:%Y%m%dT%H%M}"
            message = Message(
                title="look at the ROCm alert worker: nothing is being checked",
                tier=Tier.P1,
                lines=tuple(text(r) for r in reasons),
                mention=Mention.OWNER,
            )
            if thread is None:
                thread = ThreadRow(
                    thread_uid=uid,
                    thread_key="monitor",
                    subject="monitor",
                    status=ThreadStatus.OPEN,
                    tier=Tier.P1,
                    peak_tier=Tier.P1,
                    opened_at=now,
                    root_delivery_id=root_delivery_id(uid),
                    root_mode="live" if ev.live else "shadow",
                )
            else:
                # Keep the original outage start but use a fresh outbox id.
                thread = replace(thread, root_mode="live", root_delivery_id=root_delivery_id(uid, 1))
            threads.append(thread)
            actions.append(Post(thread.root_delivery_id, f"rocm:{uid}", message))
            d["thread"] = uid
            d["reasons"] = reasons[:3]
        elif not reasons and thread is not None and ev.good:
            resolved = replace(
                thread,
                status=ThreadStatus.RESOLVED,
                resolved_at=now,
                edit_seq=thread.edit_seq + 1,
                reply_seq=thread.reply_seq + 1,
            )
            threads.append(resolved)
            # A shadow-only outage has no Slack root to resolve.
            if not ev.live or thread.root_mode == "live":
                took = minutes(now - thread.opened_at)
                actions.append(
                    _edit(
                        resolved,
                        Message(
                            title="resolved: the ROCm alert worker evaluates again",
                            tier=Tier.P1,
                            lines=(
                                text(f"Resolved after {took} min."),
                                *(text(f"It was: {r}") for r in d.get("reasons", [])),
                            ),
                            resolved=True,
                        ),
                    )
                )
                actions.append(_reply(resolved, Message(title=f"Resolved after {took} min.", tier=None, resolved=True)))
            d.pop("thread", None)
            d.pop("reasons", None)
        tracker = replace(tracker, details=d, last_evidence_at=now)
        return tuple(threads), (tracker,), tuple(actions)

    # ------------------------------------------------------------------
    # The rules (good evaluations)
    # ------------------------------------------------------------------

    def evaluate(self, evaluation: Evaluation) -> RuleOutcome:
        ev = evaluation
        rec = self._record(ev)
        board = Board(
            now=ev.now,
            threads=[t for t in ev.state.threads if t.thread_key != "monitor"],
            episodes=[e for e in ev.state.episodes if e.rule != "M"],
            days=ev.state.days,
            params=self.params,
            live=ev.live,
            bootstrap=ev.bootstrap,
        )
        tracker = board.tracker("T", "track")
        track = copy.deepcopy(dict(tracker.details))
        horizon = ev.now - ev.cfg.lookback
        track["builds_done"] = {
            str(number): at.isoformat()
            for number, at in _builds_done(ev.state, ev.obs).items()
            if at >= horizon
        }
        ci_rows, perf_rows = rec.split()
        ctx = Context(
            now=ev.now,
            p=self.params,
            rows=ci_rows,
            jobs=rec.jobs,
            failures=rec.failures,
            results=rec.results,
            open=board.open_episodes(),
            episodes=tuple(board.episodes.values()),
            threads=tuple(board.threads.values()),
            obs=ev.obs,
            state=ev.state,
            track=track,
            unreadable_checks=unreadable_checks(ev.state.episodes),
            perf_rows=perf_rows,
            perf_jobs=rec.perf_jobs,
            passes_since=parse(rec.pass_memory.get("since")),
        )
        remember_retries(ctx)
        found = self.findings(ctx)
        # The first evaluation only seeds the lines' memory.
        unread, read_again = queues.scan_lines(ctx)
        updates = [*infra.agents_updates(ctx), *read_again]
        day_lines = [
            *failures.gate_lines(ctx, silent=ev.bootstrap),
            *failures.flaky_lines(ctx),
            *failures.new_lines(ctx),
            *infra.infra_lines(ctx, silent=ev.bootstrap),
            *unread,
        ]
        if not ev.bootstrap:
            for line_id, line in day_lines:
                board.day_line(line_id, line)
            for line_id, line in updates:
                board.day_line(line_id, line, update=True)
        failed_on: dict[int, set[str]] = defaultdict(set)
        for f in rec.failures.values():
            if f.is_main and f.tests_ran and not f.amd_cpu:
                failed_on[f.build_number].add(f.grp)
        board.refresh_lists(failed_on)
        board.apply(found)
        board.save_tracker(tracker, track)
        threads, episodes, days = board.rows()
        return RuleOutcome(
            threads=tuple(threads),
            episodes=tuple(episodes),
            days=tuple(days),
            actions=tuple(board.actions),
        )

    def findings(self, ctx: Context) -> list[Finding]:
        starts = queues.update_starts(ctx)
        waiting = queues.waiting_now(ctx)
        wide = failures.wide_builds(ctx)
        return [
            *failures.w_findings(ctx),
            *failures.k_findings(ctx),
            *failures.f_findings(ctx, wide),
            *failures.r_findings(ctx),
            *infra.i_findings(ctx),
            *infra.u_findings(ctx),
            *infra.n_findings(ctx),
            *queues.q_findings(ctx, waiting),
            *queues.h_findings(ctx),
            *queues.s_findings(ctx, starts),
            *queues.sp_findings(ctx, waiting, starts),
            *queues.capacity_findings(ctx, waiting, starts),
        ]


def _edit(thread: ThreadRow, message: Message) -> Action:
    return Edit(
        edit_delivery_id(thread.thread_uid, thread.edit_seq),
        f"rocm:{thread.thread_uid}",
        thread.root_delivery_id,
        message,
    )


def _reply(thread: ThreadRow, message: Message) -> Action:
    return Reply(
        reply_delivery_id(thread.thread_uid, thread.reply_seq),
        f"rocm:{thread.thread_uid}",
        thread.root_delivery_id,
        message,
    )

