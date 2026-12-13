"""One ROCm evaluation through the runtime: load, read, evaluate, commit,
dispatch. A toy rule set stands in for the rules; what is checked is the
path's wiring, threading, inertness and transactionality."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from alerting.commands import ScheduledCommand
from alerting.memory import (
    FixedClock,
    InMemoryAutomationExecutionStore,
    InMemoryOutboxStore,
    InMemoryRocmStore,
    RecordingSlackPort,
)
from alerting.ports import AlertPath, DeliveryMode, OutboxStatus
from alerting.rocm.config import Config
from alerting.rocm.engine import Evaluation, NoRules, RuleOutcome
from alerting.rocm.handler import RocmEvaluationHandler
from alerting.rocm.model import (
    AttemptSource,
    Budget,
    Edit,
    FollowupPlan,
    JobAttempt,
    JobState,
    Mention,
    Message,
    Observations,
    PoolAgents,
    Post,
    ReadPlan,
    Reply,
    SourceHealth,
    StateDelta,
    Text,
    ThreadRow,
    ThreadStatus,
    Tier,
    edit_delivery_id,
    reply_delivery_id,
    root_delivery_id,
)
from alerting.rocm.store import StaleStateError
from alerting.runtime import AlertingRuntime, ProcessStatus

START = datetime(2026, 12, 8, 21, 29, tzinfo=timezone.utc)


def failure(n: int, at: datetime) -> JobAttempt:
    return JobAttempt(
        job_uuid=f"00000000-0000-0000-0000-{n:012d}",
        pipeline="ci",
        build_number=109250 + n,
        branch="main",
        queue="amd-cpu",
        label=":docker: Ensure ROCm stack + runtime",
        step_key="refresh-rocm-base-amd",
        state=JobState.FAILED,
        source=AttemptSource.OTEL,
        exit_status=1,
        started_at=at - timedelta(minutes=2),
        finished_at=at,
    )


class ScriptedSources:
    """Answers each evaluation from a script of failures by finish time."""

    def __init__(self, failures: list[JobAttempt], *, healthy: bool = True) -> None:
        self.failures = failures
        self.healthy = healthy
        self.plans: list[ReadPlan] = []

    def gather(self, plan: ReadPlan, *, budget: Budget) -> Observations:
        self.plans.append(plan)
        now = plan.now
        seen = tuple(
            a
            for a in self.failures
            if a.finished_at is not None and plan.otel_since < a.finished_at <= now
        )
        return Observations(
            now=now,
            attempts=seen,
            otel_through=max((a.finished_at for a in seen if a.finished_at), default=None),
            health=(
                SourceHealth("otel", ok=self.healthy, required=True, newest_at=now, error=None if self.healthy else "down"),
                SourceHealth("agents", ok=True, required=True, newest_at=now),
            ),
            agents=(PoolAgents("amd-cpu", 30, 10, 10, 6, now),),
        )

    def follow_up(self, plan: FollowupPlan, obs: Observations) -> Observations:
        return obs


class GateCountRules(NoRules):
    """Toy rules: a thread per gate step; P1 at 1 failure, P0 at 3."""

    def __init__(self) -> None:
        self.evaluations = 0

    def evaluate(self, evaluation: Evaluation) -> RuleOutcome:
        self.evaluations += 1
        count = sum(1 for row in evaluation.state.attempts if row.grp == "refresh-rocm-base-amd")
        if not count:
            return RuleOutcome()
        tier = Tier.P0 if count >= 3 else Tier.P1
        uid = "pipeline|refresh-rocm-base-amd"
        thread = next((t for t in evaluation.state.threads if t.thread_uid == uid), None)
        message = Message(
            title=f"look at the pipeline: gate failed {count} times",
            tier=tier,
            lines=((Text(f"count {count}"),),),
        )
        if thread is None:
            root = root_delivery_id(uid)
            return RuleOutcome(
                threads=(
                    ThreadRow(
                        thread_uid=uid,
                        thread_key="pipeline",
                        subject="refresh-rocm-base-amd",
                        status=ThreadStatus.OPEN,
                        tier=tier,
                        peak_tier=tier,
                        opened_at=evaluation.now,
                        root_delivery_id=root,
                        root_mode="live" if evaluation.live else "shadow",
                    ),
                ),
                actions=(Post(root, uid, message),),
            )
        if tier is thread.tier:
            return RuleOutcome()
        seq, edit = thread.reply_seq + 1, thread.edit_seq + 1
        return RuleOutcome(
            threads=(
                replace(
                    thread,
                    tier=tier,
                    peak_tier=tier,
                    reply_seq=seq,
                    edit_seq=edit,
                    paged_at=evaluation.now,
                ),
            ),
            actions=(
                Reply(
                    reply_delivery_id(uid, seq),
                    uid,
                    thread.root_delivery_id,
                    replace(message, mention=Mention.GROUP),
                    broadcast=True,
                ),
                Edit(edit_delivery_id(uid, edit), uid, thread.root_delivery_id, message),
            ),
        )


class Harness:
    def __init__(
        self,
        *,
        failures: list[JobAttempt],
        mode: DeliveryMode = DeliveryMode.LIVE,
        channel: str | None = "C0ROCM",
        healthy: bool = True,
    ) -> None:
        self.clock = FixedClock(START)
        self.executions = InMemoryAutomationExecutionStore()
        self.outbox = InMemoryOutboxStore()
        self.store = InMemoryRocmStore(executions=self.executions, outbox=self.outbox)
        self.slack = RecordingSlackPort(unique_ts=True)
        self.rules = GateCountRules()
        self.sources = ScriptedSources(failures, healthy=healthy)
        handler = RocmEvaluationHandler(
            store=self.store,
            sources=self.sources,
            rules=self.rules,
            clock=self.clock,
            cfg=Config(),
            channel=channel,
            owner=None,
            mode=mode,
            group="S0ROCMCI",
        )
        self.runtime = AlertingRuntime(
            executions=self.executions,
            outbox=self.outbox,
            slack=self.slack,
            clock=self.clock,
            handlers={"rocm_evaluate": handler},
            alert_path=AlertPath.ROCM,
            dispatch_rounds=3,
        )

    def tick(self) -> ProcessStatus:
        command = ScheduledCommand(command_type="rocm_evaluate", target_time=self.clock.now())
        result = self.runtime.process_command(command)
        self.runtime.dispatch_due_notifications()
        self.clock.advance(minutes=2)
        return result.status


def test_a_thread_opens_then_pages_in_its_thread_and_edits_its_root() -> None:
    h = Harness(
        failures=[
            failure(0, START - timedelta(seconds=30)),
            failure(1, START + timedelta(minutes=1)),
            failure(2, START + timedelta(minutes=1, seconds=5)),
        ]
    )

    assert h.tick() is ProcessStatus.COMPLETED
    assert h.tick() is ProcessStatus.COMPLETED

    root, page = h.slack.deliveries
    assert root.delivery_id == "rocm:pipeline|refresh-rocm-base-amd:root"
    assert root.payload["text"].startswith("ROCM P1 · look at the pipeline: gate failed 1 times")
    assert "thread_ts" not in root.payload
    assert page.payload["thread_ts"] == "1.000001"
    assert page.payload["reply_broadcast"] is True
    assert page.payload["text"].startswith("<!subteam^S0ROCMCI> ROCM P0 · ")
    assert [(u["ts"], u["payload"]["text"].split("\n")[0]) for u in h.slack.updates] == [
        ("1.000001", "ROCM P0 · look at the pipeline: gate failed 3 times")
    ]
    assert h.store.state.version == 2
    assert h.store.threads["pipeline|refresh-rocm-base-amd"].tier is Tier.P0


@pytest.mark.parametrize(
    ("mode", "channel", "posts"),
    [
        (DeliveryMode.LIVE, "C0ROCM", True),
        (DeliveryMode.LIVE, None, False),
        (DeliveryMode.SHADOW, "C0ROCM", False),
        (DeliveryMode.SHADOW, None, False),
    ],
)
def test_nothing_is_live_without_both_switches(
    mode: DeliveryMode, channel: str | None, posts: bool
) -> None:
    h = Harness(failures=[failure(1, START - timedelta(seconds=10))], mode=mode, channel=channel)

    h.tick()

    records = h.outbox.records()
    assert len(records) == 1
    assert (records[0].delivery_mode is DeliveryMode.LIVE) is posts
    assert bool(h.slack.deliveries) is posts
    assert h.store.state.delivery_mode == ("live" if posts else "shadow")


def test_a_failed_commit_leaves_nothing_and_the_retry_reuses_the_ids() -> None:
    h = Harness(failures=[failure(1, START - timedelta(seconds=10))])
    h.store.fail_next_commit()
    command = ScheduledCommand(command_type="rocm_evaluate", target_time=h.clock.now())

    assert h.runtime.process_command(command).status is ProcessStatus.FAILED
    assert h.outbox.records() == [] and h.store.attempts == {} and h.store.state.version == 0

    assert h.runtime.process_command(command).status is ProcessStatus.COMPLETED
    assert [r.delivery_id for r in h.outbox.records()] == [
        "rocm:pipeline|refresh-rocm-base-amd:root"
    ]


def test_an_overlapping_evaluation_cannot_overwrite_newer_state() -> None:
    h = Harness(failures=[])
    h.tick()
    loaded_version = h.store.state.version
    h.tick()

    with pytest.raises(StaleStateError):
        h.store.commit(
            command=ScheduledCommand(command_type="rocm_evaluate", target_time=START),
            delta=StateDelta(state=replace(h.store.state, version=loaded_version + 1)),
            intents=(),
            expected_version=loaded_version,
            now=h.clock.now(),
        )
    assert h.store.state.version == loaded_version + 1


def test_a_bad_evaluation_alerts_nothing_but_still_records() -> None:
    h = Harness(failures=[failure(1, START - timedelta(seconds=10))], healthy=False)

    assert h.tick() is ProcessStatus.COMPLETED

    assert h.rules.evaluations == 0
    assert h.outbox.records() == []
    assert h.store.state.last_good_at is None
    assert h.store.state.last_eval_at == START
    assert h.store.state.health["reasons"] == ["otel: down"]


def test_the_first_evaluation_backfills_and_later_ones_read_from_the_cursor() -> None:
    h = Harness(failures=[failure(1, START - timedelta(seconds=10))])

    h.tick()
    h.tick()

    first, second = h.sources.plans
    assert first.otel_since == START - timedelta(hours=96)
    assert second.otel_since == START - timedelta(seconds=10) - timedelta(minutes=10)
    assert h.executions.get(
        ScheduledCommand(command_type="rocm_evaluate", target_time=START).idempotency_key
    ) is not None
    assert all(r.status is OutboxStatus.DELIVERED for r in h.outbox.records())
