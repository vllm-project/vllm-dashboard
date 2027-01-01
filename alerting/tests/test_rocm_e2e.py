"""End to end over real history: the handler, the in-memory store, the outbox
and the dispatcher run every 2 minutes on odd minutes over four sanitised
windows of the nine-week data set (`fixtures/rocm/*.json`), and the exact
Slack calls are asserted.

Each fixture answers the reads "as of now": a job is visible once it has
finished (never-started jobs through the Fivetran read, at once),
enrichment, logs and job events come through the follow-up phase the
engine plans, and waits, starts and gate jobs are intervals. Logs hold the
line the study read, or the line the replay assumed for an unread log.
"""

from __future__ import annotations

import json
import re
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from alerting.commands import ScheduledCommand
from alerting.memory import (
    FixedClock,
    InMemoryAutomationExecutionStore,
    InMemoryOutboxStore,
    InMemoryRocmStore,
    RecordingSlackPort,
)
from alerting.ports import AlertPath, DeliveryMode, NotificationIntentRecord
from alerting.rocm import logscan, signatures
from alerting.rocm.config import Config
from alerting.rocm.handler import RocmEvaluationHandler
from alerting.rocm.model import (
    AttemptSource,
    Budget,
    FollowupPlan,
    JobAttempt,
    JobEvents,
    JobStart,
    JobState,
    LogRead,
    Observations,
    ReadPlan,
    RetryRule,
    SourceHealth,
    WaitingJob,
    WaitingScan,
)
from alerting.rocm.rules import RocmRules
from alerting.runtime import AlertingRuntime

FIXTURES = Path(__file__).parent / "fixtures" / "rocm"
_STATES = {"passed": JobState.PASSED, "failed": JobState.FAILED, "canceled": JobState.CANCELED}


def t(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value.replace("Z", "+00:00")) if value else None


class FixtureSources:
    def __init__(self, case: str) -> None:
        fx = json.loads((FIXTURES / f"{case}.json").read_text())
        self.start, self.end = t(fx["start"]), t(fx["end"])
        self.full = [self._attempt(a) for a in fx["attempts"]]
        self.logs = {u: tuple(lines) for u, lines in fx["logs"].items()}
        self.events = {u: tuple(texts) for u, texts in fx["events"].items()}
        self.passes = [self._pass(p) for p in fx["passes"]]
        self.starts = [JobStart(s["queue"], s["pipeline"], t(s["at"])) for s in fx["starts"]]  # type: ignore[arg-type]
        self.waiting = fx["waiting"]
        self.gates = fx["gate_jobs"]

    @staticmethod
    def _pass(p: dict[str, Any]) -> JobAttempt:
        finished = t(p["finished"])
        assert finished is not None
        return JobAttempt(
            job_uuid=p["uuid"], pipeline="ci", build_number=p["build"], branch=p["branch"], queue=p["queue"],
            label=p["label"], step_key=p["step_key"], state=JobState.PASSED, source=AttemptSource.OTEL,
            started_at=finished - timedelta(minutes=1), finished_at=finished, retry_source=p["retry_source"],
        )

    @staticmethod
    def _attempt(a: dict[str, Any]) -> JobAttempt:
        return JobAttempt(
            job_uuid=a["uuid"], pipeline="ci", build_number=a["build"], branch=a["branch"], queue=a["queue"],
            label=a["label"], step_key=a["step_key"], state=JobState(a["state"]), source=AttemptSource.GRAPHQL,
            soft_failed=a["soft_failed"], exit_status=a["exit"], signal_reason=a["signal"], created_at=t(a["created"]),
            runnable_at=t(a["runnable"]), started_at=t(a["started"]), finished_at=t(a["finished"]),
            retried=a["retried"], retry_type=a["retry_type"], pull_request=a["pr"], node=a["node"],
            retry_rules=tuple(RetryRule(*r) for r in a["retry_rules"]),
        )

    def gather(self, plan: ReadPlan, *, budget: Budget) -> Observations:
        now, since = plan.now, plan.otel_since

        def seen(a: JobAttempt) -> bool:
            return a.finished_at is not None and since < a.finished_at <= now

        attempts = []
        for a in self.full:
            if not seen(a):
                continue
            if a.started_at is None:
                attempts.append(JobAttempt(
                    job_uuid=a.job_uuid, pipeline="ci", build_number=a.build_number, branch=a.branch,
                    queue=a.queue, label=a.label, step_key=None, state=a.state, source=AttemptSource.FIVETRAN,
                    soft_failed=a.soft_failed, runnable_at=a.runnable_at, finished_at=a.finished_at,
                ))
            else:
                attempts.append(JobAttempt(
                    job_uuid=a.job_uuid, pipeline="ci", build_number=a.build_number, branch=a.branch,
                    queue=a.queue, label=a.label, step_key=a.step_key, state=a.state, source=AttemptSource.OTEL,
                    soft_failed=a.soft_failed, exit_status=a.exit_status, started_at=a.started_at,
                    finished_at=a.finished_at,
                ))
        scans = []
        for queue in plan.scan_queues:
            jobs = tuple(
                WaitingJob(w["uuid"], "ci", queue, "scheduled", w["build"], w["branch"], None, w["label"], None, t(w["runnable"]))
                for w in self.waiting
                if w["queue"] == queue and t(w["runnable"]) <= now < t(w["until"])  # type: ignore[operator]
            )
            scans.append(WaitingScan(queue, now, jobs, True))
        return Observations(
            now=now,
            attempts=tuple(attempts),
            passes=tuple(p for p in self.passes if seen(p)),
            starts=tuple(s for s in self.starts if since < s.started_at <= now),
            gate_jobs=tuple(self._gates(now)),
            waiting=tuple(scans),
            health=(SourceHealth("otel", True, True, newest_at=now), SourceHealth("gate_feed", True, True)),
            otel_through=now,
        )

    def _gates(self, now: datetime) -> list[JobAttempt]:
        """The gate feed as of now; a failed gate job carries the same
        GraphQL fields as its enrichment."""
        full = {a.job_uuid: a for a in self.full}
        out = []
        for g in self.gates:
            created = t(g["created"])
            if created is None or created > now:
                continue
            started = t(g["started"]) if g["started"] and t(g["started"]) <= now else None  # type: ignore[operator]
            finished = t(g["finished"]) if g["finished"] and t(g["finished"]) <= now else None  # type: ignore[operator]
            state = _STATES.get(g["state"], JobState.FAILED) if finished else JobState.RUNNING if started else JobState.WAITING
            runnable = t(g["runnable"]) if g["runnable"] and t(g["runnable"]) <= now else None  # type: ignore[operator]
            job = JobAttempt(
                job_uuid=g["uuid"], pipeline="ci", build_number=g["build"], branch=g["branch"], queue="amd-cpu",
                label=g["label"], step_key=g["step_key"], state=state, source=AttemptSource.GRAPHQL,
                created_at=created, runnable_at=runnable, started_at=started, finished_at=finished,
            )
            if finished is not None and g["uuid"] in full:
                f = full[g["uuid"]]
                job = replace(
                    job, branch=f.branch, exit_status=f.exit_status, signal_reason=f.signal_reason, retried=f.retried,
                    retry_type=f.retry_type, retry_rules=f.retry_rules, pull_request=f.pull_request, node=f.node,
                )
            out.append(job)
        return out

    def follow_up(self, plan: FollowupPlan, obs: Observations) -> Observations:
        now = obs.now
        by = {a.job_uuid: a for a in self.full if a.finished_at and a.finished_at <= now}
        enriched = tuple(by[u] for u in plan.enrich if u in by)
        logs = tuple(
            LogRead(r.job_uuid, r.build_number, True, logscan.scan([("\n".join(self.logs[r.job_uuid]) + "\n").encode()], keep=signatures.KEEP_PATTERNS))
            for r in plan.logs
            if r.job_uuid in self.logs
        )
        events = tuple(JobEvents(u, self.events[u]) for u in plan.events if u in self.events)
        return replace(obs, enrichments=enriched, logs=logs, events=events)


class OrderedSlack(RecordingSlackPort):
    """Every Slack call in order: (time, method, payload, ts)."""

    def __init__(self, clock: FixedClock) -> None:
        super().__init__(unique_ts=True)
        self.clock = clock
        self.calls: list[tuple[datetime, str, dict[str, Any], str | None]] = []

    def deliver(self, record: NotificationIntentRecord) -> str | None:
        ts = super().deliver(record)
        method = "reply" if "thread_ts" in record.payload else "post"
        self.calls.append((self.clock.now(), method, dict(record.payload), ts))
        return ts

    def update_message(self, *, channel: str, ts: str, payload: Any) -> None:
        super().update_message(channel=channel, ts=ts, payload=payload)
        self.calls.append((self.clock.now(), "update", dict(payload), ts))


def run_case(case: str) -> list[tuple[str, str, str, str, str]]:
    roots: dict[str, str] = {}
    out = []
    for at, method, payload, ts in slack_calls(case):
        first = payload["text"].split("\n", 1)[0]
        if method == "post":
            roots[ts or ""] = f"T{len(roots) + 1}"
            thread = roots[ts or ""]
        else:
            thread = roots.get(payload.get("thread_ts") or ts or "", "?")
        flags = ("B" if payload.get("reply_broadcast") else "") + ("@" if "<!subteam^S0ROCMCI>" in payload["text"] else "")
        out.append((at.strftime("%m-%d %H:%M"), method, thread, flags, first[:110]))
    return out


def slack_calls(case: str) -> list[tuple[datetime, str, dict[str, Any], str | None]]:
    """Every Slack call of one window: (time, post|reply|update, payload, ts)."""
    sources = FixtureSources(case)
    assert sources.start is not None and sources.end is not None
    clock = FixedClock(sources.start)
    executions, outbox = InMemoryAutomationExecutionStore(), InMemoryOutboxStore()
    store = InMemoryRocmStore(executions=executions, outbox=outbox)
    slack = OrderedSlack(clock)
    handler = RocmEvaluationHandler(
        store=store, sources=sources, rules=RocmRules(), clock=clock, cfg=Config(), channel="C0ROCM",
        owner="U0OWNER", mode=DeliveryMode.LIVE, group="S0ROCMCI",
    )
    runtime = AlertingRuntime(
        executions=executions, outbox=outbox, slack=slack, clock=clock,
        handlers={"rocm_evaluate": handler}, alert_path=AlertPath.ROCM, dispatch_rounds=3,
    )
    while clock.now() <= sources.end:
        runtime.process_command(ScheduledCommand(command_type="rocm_evaluate", target_time=clock.now()))
        runtime.dispatch_due_notifications()
        clock.advance(minutes=2)
    return slack.calls


def calls(case: str, *, updates: bool = False) -> list[tuple[str, str, str, str, str]]:
    return [c for c in run_case(case) if updates or c[1] != "update"]


CREDENTIALS = "ROCM P1 · look at the pipeline: the agent token lacks the permission write_build_metadata (cluster or queue to"
GATE_COUNT = "look at the pipeline or the image build: :docker: Ensure ROCm stack + runtime failed on "


def test_the_12_08_gate_outage() -> None:
    """The 403 `write_build_metadata` outage (2026-12-08).

    - 21:29:23 the first gate job ends with exit 1 and the 403 line; exit 1
      has no automatic retry, so it stays failed at once: its own message at
      P1 on the next tick (21:31), thread `pipeline/credentials`.
    - 21:36:55 the gate step's count reaches 3 and joins that thread as a
      plain reply (21:37); count 5 changes no tier.
    - 22:40:52 the count reaches 10: the thread's first P0, the group mention in a
      reply also sent to the channel (22:41).
    - 23:41:49 rule S (no ROCm GPU job of ci started for 2 hours, the last
      main gate job failed at 23:11 and its 30 minutes are over) opens its
      own `pipeline` thread at P0 and pages (threads page on
      their own); next tick 23:43.
    - both threads resolve at 00:31 (the replay: 00:30).
    The daily messages are posted at the first evaluation and at 00:05.
    """
    got = calls("gate_outage_1208")
    assert got == [
        ("12-08 21:01", "post", "T1", "", "ROCM · daily message 2026-12-08: 0 P2 lines"),
        ("12-08 21:31", "post", "T2", "", CREDENTIALS),
        ("12-08 21:37", "reply", "T2", "", ("ROCM P2 · " + GATE_COUNT + "3 pull reque")[:110]),
        ("12-08 22:41", "reply", "T2", "B@", ("<!subteam^S0ROCMCI> ROCM P0 · " + GATE_COUNT + "1")[:110]),
        ("12-08 23:43", "post", "T3", "@", "<!subteam^S0ROCMCI> ROCM P0 · look at agents, queues and the gate: no ROCm GPU job of ci has started"),
        ("12-09 00:05", "post", "T4", "", "ROCM · daily message 2026-12-09: 0 P2 lines"),
        ("12-09 00:31", "reply", "T3", "", "ROCM · Resolved after 0 h 48 min; peak P0; ended: a ROCm GPU job started"),
        ("12-09 00:31", "reply", "T2", "", "ROCM · Resolved after 3 h 0 min; peak P0; ended: 30 minutes without a matching job"),
    ]
    updates = [c for c in run_case("gate_outage_1208") if c[1] == "update"]
    assert len(updates) == 32 and {u[2] for u in updates} <= {"T1", "T2", "T3", "T4"}
    assert updates[-1][4].startswith("✅") or "resolved" in updates[-1][4]


def test_one_dpx_collision_incident() -> None:
    """The 10-08 17:04 MI355 DPX incident (section 14.6): its own P2 message
    at 17:04:00 (tick 17:05), P1 when a job with the line stays failed at
    17:10:18 (tick 17:11, a reply also sent to the channel), edits as jobs
    arrive and recover, and the resolve 60 minutes after the last matching
    job. No page: 25 attempts from 9 builds, 4 jobs stayed failed."""
    got = calls("dpx_collision_1008")
    hardware = "look at the hardware: MI355 DPX, the node gave GPU partition /dev/dri/renderD160 to two CI jobs at o"
    assert got == [
        ("10-08 16:51", "post", "T1", "", "ROCM · daily message 2026-10-08: 0 P2 lines"),
        ("10-08 17:05", "post", "T2", "", "ROCM P2 · " + hardware),
        ("10-08 17:11", "reply", "T2", "B", "ROCM P1 · " + hardware),
        ("10-08 18:25", "reply", "T2", "", "ROCM · Resolved after 1 h 20 min; peak P1; ended: 30 minutes without a matching job"),
    ]


def test_the_12_04_gate_queue_stall() -> None:
    """The 12-03/04 gate queue stall (section 14.8).

    - 23:31 rule C on MI250 holds already at the first evaluation (build
      107850's job, the replay's verified case); it ends 00:11, resolves 00:41.
    - 00:52:18 Q: a ci job on amd-cpu has waited over 60 minutes: P1, a new
      `pipeline` thread (tick 00:53).
    - 01:51:10 H joins it as a plain reply ("Nothing is running: the gate
      job of build 107942 has waited ... for an amd-cpu agent"), and at
      01:52:18 Q passes 120 minutes: P0, the group mention (both on tick 01:53).
    - Later incidents are their own messages: never-scheduled gate pods
      (04:35, P2; it stays open while retries of its jobs wait for the
      stalled queue, so the 06:10 pods incident joins it, also sent to the
      channel), a Docker Hub request failure (04:58, P2, then P1 at 04:59:04
      when its job stays failed), two checkout credential errors (05:09, P2,
      edited "recovered by retry").
    """
    got = calls("gate_queue_stall_1204")
    pods = "look at the pool's Kubernetes nodes or the image: amd-cpu, no node could take the pod (capacity, tai"
    docker = "look at the pipeline: the builder cannot reach Docker Hub"
    assert got == [
        ("12-03 23:31", "post", "T1", "", "ROCM P1 · look at the pool's capacity: MI250, 1 ci job waited 90+ min; the longest 241 min (amd_mi250)"),
        ("12-03 23:31", "post", "T2", "", "ROCM · daily message 2026-12-03: 0 P2 lines"),
        ("12-04 00:05", "post", "T3", "", "ROCM · daily message 2026-12-04: 0 P2 lines"),
        ("12-04 00:41", "reply", "T1", "", "ROCM · Resolved after 1 h 10 min; peak P1; ended: no ci job waits 30+ minutes at two scans in a row"),
        ("12-04 00:53", "post", "T4", "", "ROCM P1 · look at the gate agents: ci jobs wait on the gate queue (amd-cpu)"),
        ("12-04 01:53", "reply", "T4", "", "ROCM P1 · look at the gate: main held behind its gate job (1 build)"),
        ("12-04 01:53", "reply", "T4", "B@", "<!subteam^S0ROCMCI> ROCM P0 · look at the gate agents: ci jobs wait on the gate queue (amd-cpu)"),
        ("12-04 04:37", "post", "T5", "", "ROCM P2 · " + pods),
        ("12-04 04:59", "post", "T6", "", "ROCM P2 · " + docker),
        ("12-04 05:01", "reply", "T6", "B", "ROCM P1 · " + docker),
        ("12-04 05:11", "post", "T7", "", "ROCM P2 · look at the pipeline: GitHub refused the anonymous clone (rate limit or outage), or the node's mirro"),
        ("12-04 06:13", "reply", "T6", "", "ROCM · Resolved after 1 h 14 min; peak P1; ended: 30 minutes without a matching job"),
        ("12-04 06:13", "reply", "T5", "B", "ROCM P2 · " + pods),
        ("12-04 06:33", "reply", "T7", "", "ROCM · Resolved after 1 h 22 min; peak P2; ended: recovered by retry"),
    ]
    held = [c for c in run_case("gate_queue_stall_1204") if c[1] == "update" and c[2] == "T4"]
    assert held, "the Q thread's root is edited as waits grow"


def test_a_pull_request_failing_its_own_tests_on_12_pushes_gets_nothing() -> None:
    """Pull request 61582 (sanitised) failed `(MI355) EPLB Execution` and
    `(MI355) Elastic EP Scaling` on 12 of its builds over two days. One
    pull request is one unit, so no count, F, R or W, and no P2 line: the
    only Slack calls are the empty daily messages."""
    got = calls("pr_own_tests_61582", updates=True)
    assert got == [
        ("10-14 09:01", "post", "T1", "", "ROCM · daily message 2026-10-14: 0 P2 lines"),
        ("10-15 00:05", "post", "T2", "", "ROCM · daily message 2026-10-15: 0 P2 lines"),
        ("10-16 00:05", "post", "T3", "", "ROCM · daily message 2026-10-16: 0 P2 lines"),
    ]
    builds = {a["build"] for a in json.loads((FIXTURES / "pr_own_tests_61582.json").read_text())["attempts"]}
    assert len(builds) == 12


def test_every_alert_says_where_first_with_a_link_and_no_internal_key() -> None:
    """Owner feedback (2026-12-25): the first body line of an alert says what
    happened and where, with a link to the job (or build) that triggered
    it, and no message names a thread key such as `pool:MI355-DPX`."""
    seen = 0
    for case in ("gate_outage_1208", "dpx_collision_1008", "gate_queue_stall_1204"):
        for _, method, payload, _ in slack_calls(case):
            text = payload["text"]
            lines = text.split("\n")
            if method == "update" or "daily message" in lines[0] or len(lines) < 2:
                continue
            assert not re.search(r"(?:pool|capacity):\S", text), text
            if lines[1].startswith("Longest wait: a job · bucket job"):
                # A wait the fixture rebuilt from ci.vllm.ai counts: no job
                # or build behind it (scans always carry both).
                continue
            seen += 1
            assert "<https://buildkite.com/vllm/ci/builds/" in lines[1], lines[:2]
    assert seen >= 12


def test_thread_messages_use_plain_words_and_show_each_job_once() -> None:
    """Pilot feedback (2026-12-25): thread messages read like the daily
    lines. No internal term ("unit", "counted jobs", "the line"), no class
    key leading the title, and no job shown twice in one message."""
    jargon = re.compile(r"\bunits?\b|counted jobs|with the line|without the line|no log read yet")
    class_key = re.compile(r": (?:credentials|docker-hub|dns|hardware|pods|hugging-face), ")
    seen = 0
    for case in ("gate_outage_1208", "dpx_collision_1008", "gate_queue_stall_1204"):
        for _, _, payload, _ in slack_calls(case):
            text = payload["text"]
            if "daily message" in text.split("\n", 1)[0]:
                continue
            assert not jargon.search(text), text
            assert not class_key.search(text.split("\n", 1)[0]), text
            jobs = re.findall(r"/builds/\d+#([0-9a-f-]{36})\|", text)
            assert len(jobs) == len(set(jobs)), text
            seen += 1
    assert seen >= 30
