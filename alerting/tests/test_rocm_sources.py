"""ROCm reads: the GraphQL client and its budget, response parsing, the
streamed log reader, ClickHouse queries, and failure recording."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from collections.abc import Mapping
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from alerting.rocm import config, sources
from alerting.rocm.config import Config
from alerting.rocm.engine import assess, plan_reads
from alerting.rocm.model import (
    AttemptRow,
    AttemptSource,
    Budget,
    EngineState,
    FollowupPlan,
    JobAttempt,
    JobState,
    LogRead,
    LogRequest,
    Observations,
    PassCheckRequest,
    PoolAgents,
    ReadPlan,
    RunningAgent,
)
from alerting.rocm.sources import (
    BudgetExceeded,
    BuildkiteGraphQLClient,
    BuildkiteLogReader,
    PointBudget,
    RocmSources,
    SourceError,
)
from alerting.slack import HttpResponse

NOW = datetime(2026, 12, 8, 21, 31, tzinfo=timezone.utc)
TOKEN = "bkua_secret_token_value"
UUID_A = "01a258a5-7e2a-4fef-8586-58ae45c32abb"
UUID_B = "01a258a5-7e2a-4fef-8586-58ae45c32abc"

# The shape of a real `JobTypeCommand` answer (2026-12-09), with fake ids.
JOB_NODE: dict[str, Any] = {
    "uuid": UUID_A,
    "label": ":amd: (MI355 DPX) Spec Decode Eagle 1: DeepSeek + Qwen Shard 1/2",
    "state": "FINISHED",
    "passed": False,
    "softFailed": False,
    "exitStatus": "1",
    "signalReason": None,
    "retried": True,
    "retriesCount": 0,
    "retryType": None,
    "retryRules": {
        "automatic": [
            {"exitStatus": "*", "signalReason": "stack_error", "limit": "1"},
            {"exitStatus": "-1", "signalReason": "*", "limit": "1"},
        ]
    },
    "retrySource": None,
    "createdAt": "2026-12-09T02:30:00.000Z",
    "runnableAt": "2026-12-09T02:32:50.848Z",
    "startedAt": "2026-12-09T02:32:58.356Z",
    "finishedAt": "2026-12-09T02:48:54.321Z",
    "agentQueryRules": ["queue=amd_mi355_dpx"],
    "step": {"key": "amd-spec-decode-eagle-1"},
    "agent": {"name": "agent-1", "metaData": ["k8s:node=node-01", "queue=amd_mi355_dpx"]},
    "pipeline": {"slug": "ci"},
    "build": {"number": 109299, "branch": "author-01:topic", "pullRequest": {"id": "90001"}},
}


class FakeTransport:
    def __init__(self, responses: list[HttpResponse | Exception]) -> None:
        self.responses = list(responses)
        self.posts: list[dict[str, Any]] = []

    def post(
        self, url: str, *, headers: Mapping[str, str], payload: Mapping[str, Any]
    ) -> HttpResponse:
        self.posts.append({"url": url, "headers": dict(headers), "payload": dict(payload)})
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


def ok(data: dict[str, Any], points: int | None = None) -> HttpResponse:
    headers = {"RateLimit-Complexity-Actual": str(points)} if points is not None else {}
    return HttpResponse(200, headers, json.dumps({"data": data}).encode())


def client_for(
    transport: FakeTransport, *, spent: Budget = Budget(), cfg: Config = Config()
) -> tuple[BuildkiteGraphQLClient, list[float]]:
    sleeps: list[float] = []
    client = BuildkiteGraphQLClient(
        token=TOKEN,
        budget=PointBudget(spent=spent, now=NOW, cfg=cfg),
        transport=transport,
        sleep=sleeps.append,
    )
    return client, sleeps


def test_the_budget_counts_earlier_evaluations_inside_the_window() -> None:
    cfg = Config(points_per_evaluation=2000, points_per_window=5000)
    spent = Budget(
        spent=(
            (NOW - timedelta(minutes=4), 4800),
            (NOW - timedelta(minutes=6), 4000),  # outside the window
        )
    )
    budget = PointBudget(spent=spent, now=NOW, cfg=cfg)

    budget.reserve(200)
    with pytest.raises(BudgetExceeded):
        budget.reserve(201)
    budget.record(150)
    assert [points for _, points in budget.snapshot().spent] == [4800, 150]


def test_the_client_retries_rate_limits_and_records_the_actual_points() -> None:
    transport = FakeTransport(
        [
            HttpResponse(429, {"Retry-After": "120"}, b"slow down"),
            ok({"pipeline": {"jobs": {"edges": []}}}, points=230),
        ]
    )
    client, sleeps = client_for(transport)

    assert sources.fetch_gate_jobs(client) == []
    assert sleeps == [10.0]  # Retry-After is capped
    assert client.budget.used == 230
    assert transport.posts[0]["url"] == "https://graphql.buildkite.com/v1"
    assert transport.posts[0]["headers"]["Authorization"] == f"Bearer {TOKEN}"


def test_graphql_errors_fail_the_read_without_the_token() -> None:
    body = json.dumps({"data": None, "errors": [{"message": "Field 'x' doesn't exist"}]})
    client, _ = client_for(FakeTransport([HttpResponse(200, {}, body.encode())]))

    with pytest.raises(SourceError) as raised:
        sources.fetch_gate_jobs(client)
    assert "doesn't exist" in str(raised.value)
    assert TOKEN not in str(raised.value)


def test_a_network_error_fails_the_read_after_its_retries() -> None:
    transport = FakeTransport([OSError("reset"), OSError("reset"), OSError("reset")])
    client, sleeps = client_for(transport)

    with pytest.raises(SourceError, match="OSError"):
        sources.fetch_gate_jobs(client)
    assert len(sleeps) == 2


def test_a_job_node_parses_into_an_attempt() -> None:
    attempt = sources.attempt_from_graphql(JOB_NODE)

    assert attempt is not None
    assert attempt.source is AttemptSource.GRAPHQL
    assert attempt.state is JobState.FAILED and attempt.failed
    assert attempt.queue == "amd_mi355_dpx"
    assert attempt.exit_status == 1
    assert attempt.pull_request == 90001
    assert attempt.node == "node-01"
    assert attempt.retried is True
    assert attempt.retry_rules is not None
    assert [(r.exit_status, r.signal_reason, r.limit) for r in attempt.retry_rules] == [
        ("*", "stack_error", 1),
        ("-1", "*", 1),
    ]
    assert attempt.started_at == datetime(2026, 12, 9, 2, 32, 58, 356000, tzinfo=timezone.utc)


@pytest.mark.parametrize(
    ("state", "passed", "expected"),
    [
        ("FINISHED", True, JobState.PASSED),
        ("TIMED_OUT", None, JobState.TIMED_OUT),
        ("RESERVED", None, JobState.WAITING),
        ("RUNNING", None, JobState.RUNNING),
        ("WAITING_FAILED", None, JobState.BROKEN),
        ("EXPIRED", None, JobState.EXPIRED),
    ],
)
def test_graphql_states_map_to_one_vocabulary(
    state: str, passed: bool | None, expected: JobState
) -> None:
    attempt = sources.attempt_from_graphql({**JOB_NODE, "state": state, "passed": passed})
    assert attempt is not None and attempt.state is expected


def test_jobs_are_looked_up_by_uuid_in_aliased_batches() -> None:
    transport = FakeTransport(
        [ok({"j0": JOB_NODE, "j1": None}), ok({"j0": {**JOB_NODE, "uuid": UUID_B}})]
    )
    client, _ = client_for(transport)

    found = sources.fetch_jobs(client, [UUID_A, UUID_B, UUID_B], batch=2)

    assert [a.job_uuid for a in found] == [UUID_A, UUID_B]
    first = transport.posts[0]["payload"]
    assert first["variables"] == {"u0": UUID_A, "u1": UUID_B}
    assert UUID_A not in first["query"]  # values travel as variables only


def test_a_malformed_uuid_is_refused_before_any_request() -> None:
    transport = FakeTransport([])
    client, _ = client_for(transport)

    with pytest.raises(SourceError):
        sources.fetch_jobs(client, ['x") { secret }'], batch=25)
    assert transport.posts == []


def _waiting_page(uuids: list[str], next_page: bool, points: int | None = None) -> HttpResponse:
    return ok(
        {
            "organization": {
                "jobs": {
                    "pageInfo": {"hasNextPage": next_page, "endCursor": "c"},
                    "edges": [
                        {
                            "node": {
                                "uuid": uuid,
                                "label": "Build ROCm test image",
                                "state": "SCHEDULED",
                                "createdAt": "2026-12-08T20:00:00Z",
                                "runnableAt": "2026-12-08T20:01:00Z",
                                "agentQueryRules": ["queue=amd-cpu"],
                                "step": {"key": "image-build-amd"},
                                "pipeline": {"slug": "ci"},
                                "build": {"number": 109251, "branch": "main"},
                            }
                        }
                        for uuid in uuids
                    ],
                }
            }
        },
        points=points,
    )


def test_the_waiting_scan_pages_and_says_when_its_cap_cut_the_list() -> None:
    transport = FakeTransport([_waiting_page([UUID_A], True), _waiting_page([UUID_B], True)])
    client, _ = client_for(transport)

    scan = sources.fetch_waiting(
        client, "amd-cpu", now=NOW, cfg=Config(waiting_max_pages=2)
    )

    assert [job.job_uuid for job in scan.jobs] == [UUID_A, UUID_B]
    assert not scan.complete
    assert scan.jobs[0].runnable_at == datetime(2026, 12, 8, 20, 1, tzinfo=timezone.utc)
    variables = transport.posts[0]["payload"]["variables"]
    assert variables["rules"] == ["queue=amd-cpu"]
    assert variables["states"] == ["SCHEDULED", "RESERVED", "ASSIGNED", "ACCEPTED"]


class FakeResponse:
    def __init__(self, body: bytes, length: int | None) -> None:
        self._body = body
        self.headers = {"Content-Length": str(length)} if length is not None else {}

    def __enter__(self) -> FakeResponse:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def read(self, size: int) -> bytes:
        chunk, self._body = self._body[:size], self._body[size:]
        return chunk


def test_the_log_reader_streams_and_keeps_the_token_off_redirects() -> None:
    seen: list[urllib.request.Request] = []
    body = b"~~~ Running commands\n--- Test log\nok\n"

    def urlopen(request: urllib.request.Request, timeout: float) -> FakeResponse:
        seen.append(request)
        return FakeResponse(body, len(body))

    read = BuildkiteLogReader(token=TOKEN, urlopen=urlopen).read(
        LogRequest(UUID_A, 109251), max_bytes=1000
    )

    assert read.ok and read.excerpt is not None
    assert read.excerpt.test_index == 1
    request = seen[0]
    assert request.full_url == (
        "https://api.buildkite.com/v2/organizations/vllm/pipelines/ci"
        f"/builds/109251/jobs/{UUID_A}/log"
    )
    assert "Authorization" not in request.headers
    assert request.unredirected_hdrs["Authorization"] == f"Bearer {TOKEN}"


@pytest.mark.parametrize(
    ("body", "length", "cap", "error"),
    [
        (b"partial", 100, 1000, "ended after 7 of 100 bytes"),
        (b"x" * 50, 50, 10, "over the 10 cap"),
        (b"x" * 50, None, 10, "over the 10 byte cap"),
    ],
)
def test_short_or_oversized_logs_are_failed_reads(
    body: bytes, length: int | None, cap: int, error: str
) -> None:
    read = BuildkiteLogReader(
        token=TOKEN, urlopen=lambda request, timeout: FakeResponse(body, length)
    ).read(LogRequest(UUID_A, 1), max_bytes=cap)

    assert not read.ok and read.excerpt is None
    assert read.error is not None and error in read.error


def test_an_http_error_reports_only_its_status() -> None:
    def urlopen(request: urllib.request.Request, timeout: float) -> FakeResponse:
        raise urllib.error.HTTPError(request.full_url, 404, "Not Found", {}, None)  # type: ignore[arg-type]

    read = BuildkiteLogReader(token=TOKEN, urlopen=urlopen).read(
        LogRequest(UUID_A, 1), max_bytes=10
    )

    assert read == LogRead(UUID_A, 1, ok=False, error="log HTTP 404")


class FakeWarehouse:
    def __init__(self, rows: list[dict[str, Any]] | Exception) -> None:
        self.rows = rows
        self.queries: list[tuple[str, dict[str, str]]] = []

    def query(self, sql: str, params: Mapping[str, str] | None = None) -> list[dict[str, Any]]:
        self.queries.append((sql, dict(params or {})))
        if isinstance(self.rows, Exception):
            raise self.rows
        return list(self.rows)


def _span(**overrides: Any) -> dict[str, Any]:
    row = {
        "job_id": UUID_A,
        "step_key": "refresh-rocm-base-amd",
        "job_label": ":docker: Ensure ROCm stack + runtime",
        "build_number": "109251",
        "pipeline_slug": "ci",
        "agent_queue": "amd-cpu",
        "agent_name": "agent-1",
        "job_state": "finished",
        "job_passed": "false",
        "job_soft_failed": "false",
        "job_exit_status": "1",
        "start_time": "2026-12-08 21:27:00.000000",
        "end_time": "2026-12-08 21:29:20.000000",
        "received_at": "2026-12-08 21:29:22.000000",
        "branch": "main",
        "retries_count": "0",
        "retry_source": None,
    }
    row.update(overrides)
    return row


def test_otel_spans_split_into_attempts_and_starts_with_typed_parameters() -> None:
    warehouse = FakeWarehouse(
        [
            _span(),
            _span(job_id=UUID_B, job_passed="true", agent_queue="amd_mi300_1"),
            _span(job_id="other", pipeline_slug="amd-ci", agent_queue="amd_mi300_1"),
        ]
    )

    read = sources.fetch_otel(
        warehouse, received_after=NOW - timedelta(minutes=12), start_from=NOW - timedelta(hours=12)
    )

    assert [(a.job_uuid, a.state) for a in read.attempts] == [
        (UUID_A, JobState.FAILED),
        (UUID_B, JobState.PASSED),
    ]
    assert read.attempts[0].exit_status == 1 and read.attempts[0].branch == "main"
    assert [s.pipeline for s in read.starts] == ["ci", "amd-ci"]
    assert read.newest_received == datetime(2026, 12, 8, 21, 29, 22, tzinfo=timezone.utc)
    sql, params = warehouse.queries[0]
    assert params == {
        "received_after": "2026-12-08 21:19:00.000000",
        "start_from": "2026-12-08 09:31:00.000000",
    }
    assert "{received_after:DateTime64(6, 'UTC')}" in sql
    assert "2026-12-08" not in sql


def test_fivetran_rows_become_never_started_candidates() -> None:
    warehouse = FakeWarehouse(
        [
            {
                "job_id": UUID_A,
                "label": "(MI250) Kernels",
                "state": "failed",
                "soft_failed": False,
                "runnable_at": "2026-10-27 08:50:00",
                "finished_at": "2026-10-27 09:05:00",
                "build_number": 100,
                "branch": "main",
                "queue": "amd_mi250_1",
            },
            {"job_id": UUID_B, "build_number": 101, "queue": "amd-zen5-cpu", "state": "failed"},
        ]
    )

    found = sources.fetch_never_started(
        warehouse, finished_after=NOW, created_from=NOW - timedelta(days=2)
    )

    assert [(a.job_uuid, a.source, a.started_at) for a in found] == [
        (UUID_A, AttemptSource.FIVETRAN, None)
    ]
    assert found[0].never_started


def test_perf_eval_spans_of_its_queues_are_attempts_apart_from_cis_freshness() -> None:
    warehouse = FakeWarehouse(
        [
            _span(),
            _span(
                job_id=UUID_B,
                pipeline_slug="perf-eval",
                agent_queue="mi355_perf_eval",
                step_key=None,
                job_label=":amd: kimi_k3-mi355x",
                build_number="911",
                job_exit_status="-1",
                end_time="2026-12-08 21:30:50.000000",
            ),
            _span(job_id="other", pipeline_slug="amd-ci", agent_queue="mi355_perf_eval"),
            _span(job_id="cuda", pipeline_slug="perf-eval", agent_queue="b200-k8s"),
        ]
    )

    read = sources.fetch_otel(
        warehouse, received_after=NOW - timedelta(minutes=12), start_from=NOW - timedelta(hours=12)
    )

    assert [(a.job_uuid, a.pipeline, a.queue) for a in read.attempts] == [
        (UUID_A, "ci", "amd-cpu"),
        (UUID_B, "perf-eval", "mi355_perf_eval"),
    ]
    # Starts on the perf-eval queue count for its pool, whatever the pipeline.
    assert [(s.pipeline, s.queue) for s in read.starts] == [
        ("perf-eval", "mi355_perf_eval"),
        ("amd-ci", "mi355_perf_eval"),
    ]
    assert read.newest_finished == datetime(2026, 12, 8, 21, 29, 20, tzinfo=timezone.utc)
    assert "agent_queue IN ('mi355_perf_eval', 'mi300_perf_eval')" in warehouse.queries[0][0]


def test_fivetran_rows_of_perf_eval_keep_their_pipeline() -> None:
    row = {
        "job_id": UUID_A,
        "label": ":amd: minimax_m2_5-mi300x",
        "state": "failed",
        "soft_failed": False,
        "runnable_at": "2026-12-07 08:52:00",
        "finished_at": "2026-12-07 08:53:05",
        "build_number": 892,
        "branch": "main",
        "perf": 1,
        "queue": "mi300_perf_eval",
    }
    warehouse = FakeWarehouse(
        [
            row,
            {**row, "job_id": UUID_B, "queue": "amd_mi300_1"},
            {**row, "job_id": "ci-on-perf", "perf": 0},
        ]
    )

    found = sources.fetch_never_started(
        warehouse, finished_after=NOW, created_from=NOW - timedelta(days=2)
    )

    assert [(a.job_uuid, a.pipeline, a.queue) for a in found] == [
        (UUID_A, "perf-eval", "mi300_perf_eval")
    ]
    assert "name IN ('CI', 'perf-eval')" in warehouse.queries[0][0]


class FakeSnapshots:
    def pool_agents(self, *, since: datetime) -> list[PoolAgents]:
        return [PoolAgents("amd_mi300_1", 10, 4, 4, 6, NOW - timedelta(minutes=3))]

    def running_agents(self, *, since: datetime) -> list[RunningAgent]:
        return []


class FakeLogs:
    def __init__(self, size: int) -> None:
        self.size = size
        self.requests: list[tuple[LogRequest, int]] = []

    def read(self, request: LogRequest, *, max_bytes: int, keep: Any = ()) -> LogRead:
        self.requests.append((request, max_bytes))
        return LogRead(request.job_uuid, request.build_number, ok=True, bytes_read=self.size)


def _plan() -> ReadPlan:
    return ReadPlan(
        now=NOW,
        otel_since=NOW - timedelta(minutes=12),
        fivetran_since=NOW - timedelta(minutes=40),
        scan_queues=("amd-cpu",),
        gate_stats=False,
        agents_since=NOW - timedelta(minutes=30),
        running_since=NOW - timedelta(minutes=135),
    )


def _gate_node(uuid: str, build: int, branch: str, state: str, **extra: Any) -> dict[str, Any]:
    return {
        **JOB_NODE,
        "uuid": uuid,
        "label": ":docker: Ensure ROCm stack + runtime",
        "state": state,
        "passed": state == "FINISHED",
        "retried": False,
        "agentQueryRules": ["queue=amd-cpu"],
        "step": {"key": "refresh-rocm-base-amd"},
        "build": {"number": build, "branch": branch, "pullRequest": None},
        **extra,
    }


def test_main_gate_jobs_are_read_by_their_own_state_in_mains_concurrency_group() -> None:
    """Earlier main builds keep running their tests long after their gate
    step, so the held and running gate jobs are read by job state: the
    group comes from main's newest gate job, then every unfinished job of it."""
    group = "vllm/rocm/base/rocm/rocm/vllm-ci/false/main"
    newest = _gate_node(UUID_A, 109829, "main", "FINISHED", concurrency={"group": group})
    held = _gate_node(UUID_B, 109700, "main", "LIMITED")
    other = _gate_node("01a258a5-7e2a-4fef-8586-58ae45c32abd", 109701, "author-01:topic", "SCHEDULED")
    transport = FakeTransport(
        [
            ok({"pipeline": {"newest": {"edges": [{"node": {"jobs": {"edges": [{"node": newest}]}}}]}}}, points=95),
            ok({"pipeline": {"jobs": {"edges": [{"node": held}, {"node": other}]}}}, points=3),
        ]
    )
    client, _ = client_for(transport)

    jobs = sources.fetch_main_gate_jobs(client)

    assert sorted(j.job_uuid for j in jobs) == [UUID_A, UUID_B]
    assert next(j for j in jobs if j.job_uuid == UUID_B).state is JobState.WAITING
    variables = transport.posts[1]["payload"]["variables"]
    assert variables["groups"] == [group]
    assert "LIMITED" in variables["states"] and "FINISHED" not in variables["states"]
    assert client.budget.used == 98


MAIN_GROUP = "vllm/rocm/base/rocm/rocm/vllm-ci/false/main"
MAIN_NEWEST = _gate_node(UUID_B, 109829, "main", "FINISHED", concurrency={"group": MAIN_GROUP})


def _newest_without_gate_jobs() -> HttpResponse:
    return ok({"pipeline": {"newest": {"edges": [{"node": {"jobs": {"edges": []}}}] * 4}}}, points=20)


def test_main_gate_group_comes_from_more_builds_when_the_newest_have_no_gate_job() -> None:
    """A burst of merges whose pipeline upload still runs: the held gate job
    of an older build is still read."""
    held = _gate_node(UUID_A, 109700, "main", "RUNNING")
    older = {"node": {"jobs": {"edges": [{"node": {"concurrency": {"group": MAIN_GROUP}}}]}}}
    transport = FakeTransport(
        [
            _newest_without_gate_jobs(),
            ok({"pipeline": {"builds": {"edges": [{"node": {"jobs": {"edges": []}}}, older]}}}, points=101),
            ok({"pipeline": {"jobs": {"edges": [{"node": held}]}}}, points=3),
        ]
    )
    client, _ = client_for(transport)

    jobs = sources.fetch_main_gate_jobs(client)

    assert [j.job_uuid for j in jobs] == [UUID_A]
    assert transport.posts[2]["payload"]["variables"]["groups"] == [MAIN_GROUP]


def test_main_gate_read_without_a_concurrency_group_fails_and_the_evaluation_is_not_good() -> None:
    transport = FakeTransport(
        [
            ok({"pipeline": {"jobs": {"edges": [{"node": JOB_NODE}]}}}, points=200),
            _newest_without_gate_jobs(),
            ok({"pipeline": {"builds": {"edges": [{"node": {"jobs": {"edges": []}}}]}}}, points=40),
            _waiting_page([], False),
        ]
    )
    rocm = RocmSources(
        warehouse=FakeWarehouse([]),
        graphql=lambda budget: BuildkiteGraphQLClient(token=TOKEN, budget=budget, transport=transport),
        logs=FakeLogs(10),
        snapshots=FakeSnapshots(),
    )

    obs = rocm.gather(_plan(), budget=Budget())

    health = {h.name: h for h in obs.health}
    assert health["main_gate"].required and not health["main_gate"].ok
    assert "concurrency group" in str(health["main_gate"].error)
    good, reasons, _ = assess(EngineState(), obs, Config())
    assert not good and any(r.startswith("main_gate:") for r in reasons)


def test_build_states_say_when_a_build_finished_or_was_canceled() -> None:
    transport = FakeTransport(
        [
            ok(
                {
                    "b0": {"number": 109251, "state": "CANCELED", "finishedAt": None, "canceledAt": "2026-12-08T21:00:00Z"},
                    "b1": {"number": 109252, "state": "RUNNING", "finishedAt": None, "canceledAt": None},
                },
                points=4,
            )
        ]
    )
    client, _ = client_for(transport)

    states = sources.fetch_build_states(client, [109251, 109252])

    assert [(b.build_number, b.state, b.finished_at) for b in states] == [
        (109251, "CANCELED", datetime(2026, 12, 8, 21, 0, tzinfo=timezone.utc)),
        (109252, "RUNNING", None),
    ]
    assert 'build(slug: "vllm/ci/109251")' in transport.posts[0]["payload"]["query"]


def test_a_failed_read_is_recorded_and_the_others_still_run() -> None:
    transport = FakeTransport(
        [
            ok({"pipeline": {"jobs": {"edges": [{"node": JOB_NODE}]}}}, points=200),
            ok(
                {
                    "pipeline": {
                        "newest": {"edges": [{"node": {"jobs": {"edges": [{"node": MAIN_NEWEST}]}}}]},
                    }
                },
                points=37,
            ),
            ok({"pipeline": {"jobs": {"edges": []}}}, points=3),
            _waiting_page([], False),
        ]
    )
    rocm = RocmSources(
        warehouse=FakeWarehouse(RuntimeError("ClickHouse down")),
        graphql=lambda budget: BuildkiteGraphQLClient(
            token=TOKEN, budget=budget, transport=transport
        ),
        logs=FakeLogs(10),
        snapshots=FakeSnapshots(),
    )

    obs = rocm.gather(_plan(), budget=Budget())

    health = {h.name: h for h in obs.health}
    assert not health["otel"].ok and "ClickHouse down" in str(health["otel"].error)
    assert not health["fivetran"].ok
    assert health["gate_feed"].ok and health["gate_feed"].points == 200
    assert health["main_gate"].ok and health["main_gate"].points == 40
    assert health["waiting:amd-cpu"].ok
    assert health["agents"].newest_at == NOW - timedelta(minutes=3)
    # The newest-jobs feed and main's gate jobs are merged by uuid.
    assert sorted(a.job_uuid for a in obs.gate_jobs) == sorted([UUID_A, UUID_B])


@pytest.mark.parametrize("how", ["fails", "is deferred"])
def test_a_perf_eval_scan_that_fails_or_is_deferred_never_makes_the_evaluation_not_good(how: str) -> None:
    """Perf-eval never changes ci's alerts: its scans run after ci's, so
    they are the first reads the point budget defers."""
    error = HttpResponse(200, {}, json.dumps({"data": None, "errors": [{"message": "boom"}]}).encode())
    transport = FakeTransport(
        [
            ok({"pipeline": {"jobs": {"edges": []}}}, points=200),
            ok({"pipeline": {"newest": {"edges": [{"node": {"jobs": {"edges": [{"node": MAIN_NEWEST}]}}}]}}}, points=37),
            ok({"pipeline": {"jobs": {"edges": []}}}, points=3),
            _waiting_page([], False),
            *([error] if how == "fails" else []),
        ]
    )
    rocm = RocmSources(
        warehouse=FakeWarehouse([]),
        graphql=lambda budget: BuildkiteGraphQLClient(token=TOKEN, budget=budget, transport=transport),
        logs=FakeLogs(10),
        snapshots=FakeSnapshots(),
        cfg=Config(points_per_evaluation=500 if how == "is deferred" else 2000),
    )
    plan = replace(_plan(), scan_queues=("amd-cpu", "mi355_perf_eval"))

    obs = rocm.gather(plan, budget=Budget())

    health = {h.name: h for h in obs.health}
    perf = health["waiting:mi355_perf_eval"]
    assert not perf.required and perf.deferred == (how == "is deferred")
    assert health["waiting:amd-cpu"].required and health["waiting:amd-cpu"].ok
    good, reasons, _ = assess(EngineState(), obs, Config())
    assert good, reasons


def test_the_perf_eval_scans_come_after_every_ci_scan_so_they_are_the_first_deferred() -> None:
    """A ci job's `amd_` queue that the scan list does not name (learned
    from the ledger) is a required scan like the listed ones: with room for
    every ci scan and no more, the perf-eval scans are deferred, not it,
    and the evaluation stays good."""
    unlisted = JobAttempt(
        UUID_A, "ci", 109251, "main", "amd_mi325_1", "(MI325) LoRA", "lora", JobState.FAILED,
        AttemptSource.OTEL, finished_at=NOW - timedelta(minutes=3),
    )
    row = AttemptRow(unlisted, unit="main:109251", is_main=True, grp="(MI325) LoRA", pool="other")
    plan = plan_reads(EngineState(attempts=(row,)), NOW, Config())
    ci = [queue for queue in plan.scan_queues if not config.is_perf_queue(queue)]
    transport = FakeTransport(
        [
            ok({"pipeline": {"jobs": {"edges": []}}}, points=200),
            ok({"pipeline": {"newest": {"edges": [{"node": {"jobs": {"edges": [{"node": MAIN_NEWEST}]}}}]}}}, points=37),
            ok({"pipeline": {"jobs": {"edges": []}}}, points=3),
            *(_waiting_page([], False, points=10) for _ in plan.scan_queues),
        ]
    )
    # A page reserves 210 points before it is read: after the gate reads
    # (240) and every ci scan at 10, no further page fits.
    room = 240 + 10 * len(ci) + 205
    rocm = RocmSources(
        warehouse=FakeWarehouse([]),
        graphql=lambda budget: BuildkiteGraphQLClient(token=TOKEN, budget=budget, transport=transport),
        logs=FakeLogs(10),
        snapshots=FakeSnapshots(),
        cfg=Config(points_per_evaluation=room),
    )

    obs = rocm.gather(plan, budget=Budget())

    health = {h.name: h for h in obs.health}
    scan = health["waiting:amd_mi325_1"]
    assert scan.required and scan.ok and not scan.deferred
    assert [q for q in plan.scan_queues if health[f"waiting:{q}"].deferred] == list(config.PERF_QUEUES)
    good, reasons, _ = assess(EngineState(), obs, Config())
    assert good, reasons


def test_a_required_read_past_the_budget_is_deferred_and_not_ok() -> None:
    rocm = RocmSources(
        warehouse=FakeWarehouse([]),
        graphql=lambda budget: BuildkiteGraphQLClient(
            token=TOKEN, budget=budget, transport=FakeTransport([])
        ),
        logs=FakeLogs(10),
        snapshots=FakeSnapshots(),
        cfg=Config(points_per_evaluation=100),
    )

    obs = rocm.gather(_plan(), budget=Budget())

    gate = next(h for h in obs.health if h.name == "gate_feed")
    assert gate.deferred and not gate.ok


def test_log_reads_stop_at_the_count_and_byte_caps() -> None:
    logs = FakeLogs(size=60)
    rocm = RocmSources(
        warehouse=FakeWarehouse([]),
        graphql=lambda budget: BuildkiteGraphQLClient(
            token=TOKEN, budget=budget, transport=FakeTransport([])
        ),
        logs=logs,
        snapshots=FakeSnapshots(),
        cfg=Config(logs_per_evaluation=5, log_bytes_per_evaluation=100, log_bytes_per_job=80),
    )
    requests = tuple(LogRequest(UUID_A, n) for n in range(8))

    obs = rocm.follow_up(FollowupPlan(logs=requests), Observations(now=NOW))

    assert [max_bytes for _, max_bytes in logs.requests] == [80, 40]
    health = next(h for h in obs.health if h.name == "logs")
    assert health.ok and health.deferred and health.rows == 2


def test_both_read_phases_share_one_evaluation_budget() -> None:
    cfg = Config(points_per_evaluation=300)
    first = PointBudget(spent=Budget(), now=NOW, cfg=cfg)
    first.record(250)

    second = PointBudget(spent=first.snapshot(), now=NOW, cfg=cfg)

    assert second.used == 250
    with pytest.raises(BudgetExceeded):
        second.reserve(60)
    assert PointBudget(spent=first.snapshot(), now=NOW + timedelta(minutes=2), cfg=cfg).used == 0


def test_an_expired_job_ends_when_it_expired() -> None:
    attempt = sources.attempt_from_graphql(
        {**JOB_NODE, "state": "EXPIRED", "startedAt": None, "finishedAt": None,
         "expiredAt": "2026-12-09T03:00:00Z"}
    )

    assert attempt is not None and attempt.never_started
    assert attempt.finished_at == datetime(2026, 12, 9, 3, 0, tzinfo=timezone.utc)


def test_a_pass_check_read_is_required_only_as_its_request_says() -> None:
    rocm = RocmSources(
        warehouse=FakeWarehouse([]),
        graphql=lambda budget: BuildkiteGraphQLClient(
            token=TOKEN, budget=budget, transport=FakeTransport([ok({"build": None}), ok({"build": None})])
        ),
        logs=FakeLogs(10),
        snapshots=FakeSnapshots(),
    )
    plan = FollowupPlan(
        pass_checks=(PassCheckRequest(400001, ("lora",)), PassCheckRequest(400002, ("lora",), required=False))
    )

    obs = rocm.follow_up(plan, Observations(now=NOW))

    health = {h.name: (h.ok, h.required) for h in obs.health}
    assert health == {"pass_check:400001": (False, True), "pass_check:400002": (False, False)}
