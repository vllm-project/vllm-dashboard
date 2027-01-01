"""The ROCm engine: purity, read planning, ledger ingestion, the good
evaluation, and the contract with the rules."""

from __future__ import annotations

import ast
import re
from collections.abc import Sequence
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from alerting.rocm import config
from alerting.rocm.config import Config
from alerting.rocm.engine import (
    Evaluation,
    NoRules,
    RuleOutcome,
    ingest,
    merge_attempt,
    plan_followups,
    plan_reads,
    step,
)
from alerting.rocm.model import (
    AttemptRow,
    AttemptSource,
    EngineState,
    JobAttempt,
    JobEvents,
    JobState,
    LogRead,
    Mention,
    Message,
    Observations,
    Post,
    ReadHints,
    ReadStatus,
    SourceHealth,
    StateRow,
    Tier,
    WaitingJob,
    WaitingScan,
)

NOW = datetime(2026, 12, 8, 21, 31, tzinfo=timezone.utc)
CFG = Config()
ROCM_DIR = Path(__file__).parents[1] / "rocm"
PURE = (
    "config",
    "model",
    "pools",
    "logscan",
    "render",
    "engine",
    "signatures",
    "facts",
    "findings",
    "context",
    "failures",
    "infra",
    "queues",
    "threads",
    "rules",
    "simulator",
)
ALLOWED_IMPORTS = {
    "__future__",
    "collections",
    "collections.abc",
    "copy",
    "hashlib",
    "itertools",
    "json",
    "dataclasses",
    "datetime",
    "enum",
    "re",
    "typing",
    # Pure helpers of shared modules: the enums of the outbox, Slack's
    # header and section builders, and Fast CI's mrkdwn escapes.
    "alerting.ports",
    "alerting.slack",
    "alerting.fast_ci",
}
FORBIDDEN_CALLS = {"now", "utcnow", "time", "sleep", "urlopen", "open", "getenv"}


@pytest.mark.parametrize("module", PURE)
def test_engine_modules_do_no_io(module: str) -> None:
    tree = ast.parse((ROCM_DIR / f"{module}.py").read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            names = [node.module or ""]
        else:
            names = []
        for name in names:
            assert name in ALLOWED_IMPORTS or (
                name.startswith("alerting.rocm") and name.split(".")[-1] in (*PURE, "rocm")
            ), f"{module}.py imports {name}"
        if isinstance(node, ast.Call):
            func = node.func
            called = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
            assert called not in FORBIDDEN_CALLS, f"{module}.py calls {called}()"
        if isinstance(node, ast.Attribute):
            assert node.attr != "environ", f"{module}.py reads the environment"


def attempt(
    uuid: str,
    *,
    queue: str = "amd_mi300_1",
    label: str = "(MI300) LoRA Shard 1/2",
    state: JobState = JobState.FAILED,
    source: AttemptSource = AttemptSource.OTEL,
    started: bool = True,
    finished: datetime = NOW - timedelta(minutes=3),
    branch: str = "main",
    step_key: str | None = "lora",
    **overrides: object,
) -> JobAttempt:
    return JobAttempt(
        job_uuid=uuid,
        pipeline="ci",
        build_number=109251,
        branch=branch,
        queue=queue,
        label=label,
        step_key=step_key,
        state=state,
        source=source,
        started_at=finished - timedelta(minutes=5) if started else None,
        finished_at=finished,
        **overrides,  # type: ignore[arg-type]
    )


def healthy(**overrides: object) -> tuple[SourceHealth, ...]:
    return (
        SourceHealth("otel", ok=True, required=True, newest_at=NOW - timedelta(minutes=1)),
        SourceHealth("fivetran", ok=True, required=True),
        SourceHealth("gate_feed", ok=True, required=True),
        SourceHealth("agents", ok=True, required=True, newest_at=NOW - timedelta(minutes=4)),
    )


def obs(**fields: object) -> Observations:
    base = Observations(now=NOW, health=healthy())
    return replace(base, **fields)  # type: ignore[arg-type]


def test_an_empty_state_reads_the_whole_look_back_and_every_queue() -> None:
    plan = plan_reads(EngineState(), NOW, CFG)

    assert plan.otel_since == NOW - timedelta(hours=96)
    assert plan.fivetran_since == NOW - timedelta(hours=96)
    assert plan.scan_queues[0] == "amd-cpu"
    assert set(config.GPU_QUEUES) <= set(plan.scan_queues)
    # The perf-eval queues after ci's, so ci's scans come first in the budget.
    assert plan.scan_queues[1 + len(config.GPU_QUEUES) :] == ("mi355_perf_eval", "mi300_perf_eval")
    assert plan.gate_stats


def test_cursors_overlap_and_gpu_queues_are_scanned_every_ten_minutes() -> None:
    state = EngineState(
        state=StateRow(
            otel_cursor=NOW - timedelta(minutes=2),
            fivetran_cursor=NOW - timedelta(minutes=30),
            waiting={"gpu_scanned_at": (NOW - timedelta(minutes=4)).isoformat()},
            gate_stats={"computed_at": (NOW - timedelta(minutes=20)).isoformat()},
        )
    )

    plan = plan_reads(state, NOW, CFG)

    assert plan.otel_since == NOW - timedelta(minutes=12)
    assert plan.fivetran_since == NOW - timedelta(minutes=70)
    assert plan.scan_queues == ("amd-cpu",)
    assert not plan.gate_stats
    later = plan_reads(state, NOW + timedelta(minutes=6), CFG)
    assert len(later.scan_queues) > 1


def test_followups_enrich_and_read_new_failures_gate_jobs_first() -> None:
    gpu = attempt("a" * 8 + "-0000-0000-0000-000000000001", finished=NOW - timedelta(minutes=9))
    gate = attempt(
        "a" * 8 + "-0000-0000-0000-000000000002",
        queue="amd-cpu",
        step_key="refresh-rocm-base-amd",
        label=":docker: Ensure ROCm stack + runtime",
    )
    old = attempt("a" * 8 + "-0000-0000-0000-000000000003", finished=NOW - timedelta(hours=5))
    passed = attempt("a" * 8 + "-0000-0000-0000-000000000004", state=JobState.PASSED)
    soft = attempt("a" * 8 + "-0000-0000-0000-000000000005", soft_failed=True)

    plan = plan_followups(
        EngineState(), obs(attempts=(gpu, gate, old, soft), passes=(passed,)), CFG, ReadHints()
    )

    assert set(plan.enrich) == {gpu.job_uuid, gate.job_uuid}
    assert [r.job_uuid for r in plan.logs] == [gate.job_uuid, gpu.job_uuid]
    assert plan.logs[0].gate


def test_jobs_that_never_started_get_events_three_per_pool() -> None:
    never = [
        attempt(f"b{i:07d}-0000-0000-0000-000000000000", started=False, exit_status=-1)
        for i in range(5)
    ]

    plan = plan_followups(EngineState(), obs(attempts=tuple(never)), CFG, ReadHints())

    assert plan.events == tuple(a.job_uuid for a in never[:3])
    assert plan.logs == ()


def test_a_ci_job_that_left_the_waiting_set_without_a_span_is_enriched() -> None:
    gone = "c" * 8 + "-0000-0000-0000-000000000001"
    still = "c" * 8 + "-0000-0000-0000-000000000002"
    state = EngineState(
        state=StateRow(waiting={"jobs": {gone: ["amd_mi250_1", None], still: ["amd_mi250_1", None]}})
    )
    waiting = WaitingJob(still, "ci", "amd_mi250_1", "RESERVED", 1, "main", None, "x", None, None)
    scan = WaitingScan("amd_mi250_1", NOW, (waiting,), complete=True)

    plan = plan_followups(state, obs(waiting=(scan,)), CFG, ReadHints())

    assert plan.enrich == (gone,)


def test_graphql_fields_win_and_missing_values_never_erase() -> None:
    otel = attempt("d" * 8 + "-0000-0000-0000-000000000001", exit_status=1, agent_name="agent-1")
    graphql = replace(
        otel,
        source=AttemptSource.GRAPHQL,
        exit_status=-1,
        signal_reason="agent_stop",
        agent_name=None,
        pull_request=61733,
        branch="author:topic",
    )

    merged = merge_attempt(otel, graphql)

    assert merged.source is AttemptSource.GRAPHQL
    assert (merged.exit_status, merged.signal_reason) == (-1, "agent_stop")
    assert merged.agent_name == "agent-1"
    assert merge_attempt(graphql, otel).exit_status == -1


def test_ingestion_derives_unit_group_pool_and_reads_due() -> None:
    pr = attempt(
        "e" * 8 + "-0000-0000-0000-000000000001",
        branch="author:topic",
        source=AttemptSource.GRAPHQL,
        pull_request=61733,
    )
    gate = attempt(
        "e" * 8 + "-0000-0000-0000-000000000002",
        queue="amd-cpu",
        step_key="refresh-rocm-base-amd",
        label=":docker: Ensure ROCm stack + runtime",
    )
    never = attempt("e" * 8 + "-0000-0000-0000-000000000003", started=False, exit_status=-1)

    rows = ingest(EngineState(), obs(attempts=(pr, gate, never)), CFG)

    assert (rows[pr.job_uuid].unit, rows[pr.job_uuid].grp, rows[pr.job_uuid].pool) == (
        "pr:61733",
        "(MI300) LoRA",
        "MI300",
    )
    assert (rows[gate.job_uuid].unit, rows[gate.job_uuid].grp) == (
        "main:109251",
        "refresh-rocm-base-amd",
    )
    assert rows[pr.job_uuid].read_status is ReadStatus.PENDING
    assert rows[never.job_uuid].read_status is ReadStatus.NONE


def test_out_of_scope_jobs_never_enter_the_ledger() -> None:
    others = (
        attempt("f" * 8 + "-0000-0000-0000-000000000001", queue="amd-zen5-cpu"),
        attempt("f" * 8 + "-0000-0000-0000-000000000002", queue="gpu_1_queue"),
        attempt("f" * 8 + "-0000-0000-0000-000000000003", step_key="rocm-image-cache-check"),
        replace(attempt("f" * 8 + "-0000-0000-0000-000000000004"), pipeline="amd-ci"),
        attempt("f" * 8 + "-0000-0000-0000-000000000005", state=JobState.CANCELED),
        replace(attempt("f" * 8 + "-0000-0000-0000-000000000006"), finished_at=None),
    )

    assert ingest(EngineState(), obs(attempts=others), CFG) == {}


def _perf(
    uuid: str,
    queue: str = "mi355_perf_eval",
    *,
    source: AttemptSource = AttemptSource.OTEL,
    started: bool = True,
    finished: datetime = NOW - timedelta(minutes=3),
    exit_status: int | None = None,
) -> JobAttempt:
    made = attempt(
        uuid,
        queue=queue,
        label=":amd: kimi_k3-mi355x",
        source=source,
        started=started,
        finished=finished,
        step_key=None,
    )
    return replace(made, pipeline="perf-eval", exit_status=exit_status)


def test_perf_eval_jobs_enter_the_ledger_on_their_own_pools_and_are_never_read() -> None:
    """Only perf-eval's jobs on its queues: fields and job events decide
    their rules, so no log is read."""
    ran = _perf("7" * 8 + "-0000-0000-0000-000000000001", exit_status=1)
    never = _perf("7" * 8 + "-0000-0000-0000-000000000002", queue="mi300_perf_eval", started=False, exit_status=-1)
    elsewhere = _perf("7" * 8 + "-0000-0000-0000-000000000003", queue="amd_mi355_4")
    ci_on_perf = attempt("7" * 8 + "-0000-0000-0000-000000000004", queue="mi355_perf_eval")
    seen = obs(attempts=(ran, never, elsewhere, ci_on_perf))

    rows = ingest(EngineState(), seen, CFG)
    plan = plan_followups(EngineState(), seen, CFG, ReadHints())

    assert {u: (r.pool, r.unit, r.read_status) for u, r in rows.items()} == {
        ran.job_uuid: ("MI355-PERF", "main:109251", ReadStatus.NONE),
        never.job_uuid: ("MI300-PERF", "main:109251", ReadStatus.NONE),
    }
    assert set(plan.enrich) == {ran.job_uuid, never.job_uuid}
    assert plan.logs == () and plan.events == (never.job_uuid,)


def test_a_perf_eval_finish_never_makes_the_evaluation_stale() -> None:
    """Freshness is ci's: a newer perf-eval finish without its span does not
    stop the ci rules."""
    quiet = (
        SourceHealth("otel", ok=True, required=True, newest_at=None),
        *[h for h in healthy() if h.name != "otel"],
    )
    state = EngineState(
        state=StateRow(health={"otel_newest_finished": (NOW - timedelta(hours=1)).isoformat()})
    )
    perf = _perf("8" * 8 + "-0000-0000-0000-000000000001", source=AttemptSource.GRAPHQL, finished=NOW - timedelta(minutes=10))

    assert step(state, obs(health=quiet, enrichments=(perf,)), CFG, NoRules(), live=False).good


def _row(a: JobAttempt, **fields: object) -> AttemptRow:
    row = AttemptRow(attempt=a, unit="main:1", is_main=True, grp="g", pool="MI300")
    return replace(row, **fields)  # type: ignore[arg-type]


def test_a_log_that_keeps_failing_is_marked_not_read_on_the_third_try() -> None:
    a = attempt("1" * 8 + "-0000-0000-0000-000000000001")
    state = EngineState(attempts=(_row(a, read_status=ReadStatus.PENDING, read_attempts=1),))
    failed = LogRead(a.job_uuid, a.build_number, ok=False, error="log HTTP 500")

    second = ingest(state, obs(logs=(failed,)), CFG)[a.job_uuid]
    third = ingest(EngineState(attempts=(second,)), obs(logs=(failed,)), CFG)[a.job_uuid]

    assert (second.read_status, second.read_attempts) == (ReadStatus.PENDING, 2)
    assert (third.read_status, third.read_attempts) == (ReadStatus.NOT_READ, 3)


def test_enrichment_that_shows_a_pass_skips_the_read_and_events_are_kept() -> None:
    a = attempt("2" * 8 + "-0000-0000-0000-000000000001")
    never = attempt("2" * 8 + "-0000-0000-0000-000000000002", started=False, exit_status=-1)
    state = EngineState(
        attempts=(_row(a, read_status=ReadStatus.PENDING), _row(never)),
    )
    shown = replace(a, source=AttemptSource.GRAPHQL, state=JobState.PASSED)

    rows = ingest(
        state,
        obs(
            enrichments=(shown,),
            events=(JobEvents(never.job_uuid, ("first", "Error: ImagePullBackOff")),),
        ),
        CFG,
    )

    assert rows[a.job_uuid].read_status is ReadStatus.SKIPPED
    assert rows[a.job_uuid].enriched_at == NOW
    assert rows[never.job_uuid].events_read
    assert rows[never.job_uuid].event_text == "Error: ImagePullBackOff"


class RecordingRules(NoRules):
    def __init__(self, outcome: RuleOutcome = RuleOutcome()) -> None:
        self.calls: list[tuple[str, Evaluation]] = []
        self.outcome = outcome

    @property
    def log_keep(self) -> Sequence[re.Pattern[str]]:
        return ()

    def evaluate(self, evaluation: Evaluation) -> RuleOutcome:
        self.calls.append(("evaluate", evaluation))
        return self.outcome

    def monitor(self, evaluation: Evaluation) -> RuleOutcome:
        self.calls.append(("monitor", evaluation))
        return RuleOutcome()


def test_a_good_evaluation_runs_every_rule_and_advances_the_monitor() -> None:
    rules = RecordingRules()
    a = attempt("3" * 8 + "-0000-0000-0000-000000000001")

    result = step(
        EngineState(), obs(attempts=(a,), otel_through=NOW - timedelta(seconds=30)), CFG, rules, live=False
    )

    assert result.good and result.reasons == ()
    assert [name for name, _ in rules.calls] == ["monitor", "evaluate"]
    evaluation = rules.calls[1][1]
    assert evaluation.bootstrap
    assert [row.job_uuid for row in evaluation.state.attempts] == [a.job_uuid]
    row = result.delta.state
    assert row.version == 1
    assert row.last_good_at == NOW and row.bootstrap_done_at == NOW
    assert row.otel_cursor == NOW - timedelta(seconds=30)
    assert row.delivery_mode == "shadow"
    assert [r.job_uuid for r in result.delta.attempts] == [a.job_uuid]


@pytest.mark.parametrize(
    ("health", "reason"),
    [
        (
            (SourceHealth("gate_feed", ok=False, required=True, error="HTTP 502"),),
            "gate_feed: HTTP 502",
        ),
        (
            (SourceHealth("agents", ok=True, required=True, newest_at=NOW - timedelta(minutes=20)),),
            "agents: queue snapshots older than 15 minutes",
        ),
    ],
)
def test_a_bad_read_runs_only_the_monitor(health: tuple[SourceHealth, ...], reason: str) -> None:
    rules = RecordingRules()
    names = {h.name for h in health}
    observed = obs(health=tuple(h for h in healthy() if h.name not in names) + health)

    result = step(EngineState(), observed, CFG, rules, live=True)

    assert not result.good and reason in result.reasons
    assert [name for name, _ in rules.calls] == ["monitor"]
    assert result.delta.state.last_good_at is None
    assert result.delta.state.bootstrap_done_at is None
    assert result.delta.state.last_eval_at == NOW


def test_stale_spans_are_bad_only_when_buildkite_shows_newer_finishes() -> None:
    quiet = (
        SourceHealth("otel", ok=True, required=True, newest_at=None),
        *[h for h in healthy() if h.name != "otel"],
    )
    state = EngineState(
        state=StateRow(health={"otel_newest_finished": (NOW - timedelta(hours=1)).isoformat()})
    )
    gate = attempt(
        "4" * 8 + "-0000-0000-0000-000000000001",
        queue="amd-cpu",
        state=JobState.PASSED,
        source=AttemptSource.GRAPHQL,
        finished=NOW - timedelta(minutes=10),
    )

    assert step(state, obs(health=quiet), CFG, NoRules(), live=False).good
    stale = step(state, obs(health=quiet, gate_jobs=(gate,)), CFG, NoRules(), live=False)
    assert not stale.good
    assert "Buildkite shows a ROCm job finished" in stale.reasons[0]


def test_at_channel_below_p0_is_refused() -> None:
    bad = Post("rocm:x:root", "x", Message(title="t", tier=Tier.P1, mention=Mention.GROUP))

    with pytest.raises(ValueError, match="below P0"):
        step(EngineState(), obs(), CFG, RecordingRules(RuleOutcome(actions=(bad,))), live=False)


def test_the_waiting_set_keeps_unscanned_queues_and_marks_the_gpu_scan() -> None:
    kept = "5" * 8 + "-0000-0000-0000-000000000001"
    state = EngineState(state=StateRow(waiting={"jobs": {kept: ["amd_mi355_1", None]}}))
    job = WaitingJob(
        "5" * 8 + "-0000-0000-0000-000000000002",
        "ci",
        "amd-cpu",
        "SCHEDULED",
        1,
        "main",
        "image-build-amd",
        "Build ROCm test image",
        NOW - timedelta(minutes=70),
        NOW - timedelta(minutes=65),
    )
    other = replace(job, job_uuid="6" * 8 + "-0000-0000-0000-000000000001", pipeline="amd-ci")
    scan = WaitingScan("amd-cpu", NOW, (job, other), complete=True)
    perf = replace(job, job_uuid="6" * 8 + "-0000-0000-0000-000000000002", pipeline="perf-eval", queue="mi355_perf_eval")
    perf_scan = WaitingScan("mi355_perf_eval", NOW, (perf, replace(perf, job_uuid="x", pipeline="ci")), complete=True)

    row = step(state, obs(waiting=(scan,)), CFG, NoRules(), live=False).delta.state
    with_perf = step(state, obs(waiting=(scan, perf_scan)), CFG, NoRules(), live=False).delta.state

    assert set(row.waiting["jobs"]) == {kept, job.job_uuid}
    # Perf-eval's jobs on its queues are watched too, and nothing else there.
    assert set(with_perf.waiting["jobs"]) == {kept, job.job_uuid, perf.job_uuid}
    # Build, branch and label are kept so a later message can name and link
    # a job from this scan.
    assert row.waiting["jobs"][job.job_uuid] == [
        "amd-cpu", (NOW - timedelta(minutes=65)).isoformat(), 1, "main", "Build ROCm test image"
    ]
    assert row.waiting["jobs"][kept] == ["amd_mi355_1", None]
    assert "gpu_scanned_at" not in row.waiting


def test_fivetran_cursor_moves_with_time_when_nothing_new_arrives() -> None:
    row = step(EngineState(), obs(), CFG, NoRules(), live=False).delta.state

    assert row.fivetran_cursor == NOW - CFG.fivetran_overlap
    assert row.otel_cursor is None
