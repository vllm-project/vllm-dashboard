"""The Postgres ROCm store through the connection seam: one transaction per
evaluation, the version fence, and outbox rows with their dependencies."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from alerting.commands import ScheduledCommand
from alerting.ports import AlertPath, DeliveryMode, DestinationMode, NotificationIntent
from alerting.rocm import render
from alerting.rocm import store as rocm_store
from alerting.rocm.config import Config
from alerting.rocm.model import (
    AttemptRow,
    AttemptSource,
    EpisodeRow,
    JobAttempt,
    JobState,
    ReadStatus,
    RetryRule,
    StateDelta,
    StateRow,
)
from alerting.rocm.store import PostgresRocmStore, StaleStateError
from alerting.runtime import AlertingRuntime

NOW = datetime(2026, 12, 8, 21, 31, tzinfo=timezone.utc)
COMMAND = ScheduledCommand(command_type="rocm_evaluate", target_time=NOW)


class Result:
    def __init__(self, row: tuple[Any, ...] | None = None, rowcount: int = 1) -> None:
        self._row = row
        self.rowcount = rowcount

    def fetchone(self) -> tuple[Any, ...] | None:
        return self._row

    def fetchall(self) -> list[tuple[Any, ...]]:
        return [self._row] if self._row is not None else []


class Cursor:
    def __init__(self, connection: Connection) -> None:
        self._connection = connection

    def __enter__(self) -> Cursor:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def executemany(self, sql: str, rows: list[tuple[Any, ...]]) -> None:
        for row in rows:
            self._connection.execute(sql, row)


class Connection:
    def __init__(self, *, state_written: bool = True) -> None:
        self.calls: list[tuple[str, tuple[Any, ...]]] = []
        self.in_transaction = False
        self.state_written = state_written

    def __enter__(self) -> Connection:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def transaction(self) -> Transaction:
        return Transaction(self)

    def cursor(self) -> Cursor:
        return Cursor(self)

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> Result:
        assert self.in_transaction, "every commit statement runs in the transaction"
        text = " ".join(sql.split())
        self.calls.append((text, params))
        if text.startswith("INSERT INTO alerting_rocm_state"):
            return Result((params[0],) if self.state_written else None)
        if "RETURNING delivery_id" in text:
            return Result((params[0],))
        return Result()


class Transaction:
    def __init__(self, connection: Connection) -> None:
        self._connection = connection

    def __enter__(self) -> None:
        self._connection.in_transaction = True

    def __exit__(self, *exc: object) -> None:
        self._connection.in_transaction = False


def _row() -> AttemptRow:
    attempt = JobAttempt(
        job_uuid="00000000-0000-0000-0000-000000000001",
        pipeline="ci",
        build_number=109251,
        branch="main",
        queue="amd-cpu",
        label=":docker: Ensure ROCm stack + runtime",
        step_key="refresh-rocm-base-amd",
        state=JobState.FAILED,
        source=AttemptSource.GRAPHQL,
        exit_status=1,
        started_at=NOW - timedelta(minutes=3),
        finished_at=NOW - timedelta(minutes=1),
        retry_rules=(RetryRule("75", "*", 2),),
    )
    return AttemptRow(
        attempt=attempt,
        unit="main:109251",
        is_main=True,
        grp="refresh-rocm-base-amd",
        pool="amd-cpu",
        read_status=ReadStatus.READ,
        line="x" * 400,
    )


def _intent(delivery_id: str, **links: str | None) -> NotificationIntent:
    return NotificationIntent(
        delivery_id=delivery_id,
        alert_ref="t",
        alert_path=AlertPath.ROCM,
        delivery_mode=DeliveryMode.SHADOW,
        destination_mode=DestinationMode.BOT_TOKEN,
        destination="unset",
        payload={"text": delivery_id},
        **links,
    )


def test_commit_writes_everything_and_completes_in_one_transaction() -> None:
    connection = Connection()
    store = PostgresRocmStore(lambda: connection)

    store.commit(
        command=COMMAND,
        delta=StateDelta(state=StateRow(version=4), attempts=(_row(),)),
        intents=(
            _intent("rocm:t:root"),
            _intent("rocm:t:r00001", thread_parent="rocm:t:root"),
            _intent("rocm:t:e00001", edit_of="rocm:t:root"),
        ),
        expected_version=3,
        now=NOW,
    )

    statements = [sql.split(" (")[0] for sql, _ in connection.calls]
    assert statements[0] == "INSERT INTO alerting_rocm_state"
    assert statements[1] == "INSERT INTO alerting_rocm_attempts"
    assert statements[-1].startswith("UPDATE alerting_automation_executions")
    state_sql, state_params = connection.calls[0]
    assert "WHERE alerting_rocm_state.version = %s" in state_sql
    assert state_params[0] == 4 and state_params[-1] == 3
    attempt_sql, attempt_params = connection.calls[1]
    assert attempt_sql.count("%s") == len(attempt_params) == 37
    assert len(attempt_params[32]) == 300  # the stored line is capped
    assert attempt_params[23] == '[{"exit_status": "75", "limit": 2, "signal_reason": "*"}]'
    reply = next(params for sql, params in connection.calls if params[:1] == ("rocm:t:r00001",))
    assert reply[-2:] == ("rocm:t:root", None)
    supersede = [sql for sql, _ in connection.calls if "SET superseded_by" in sql]
    assert len(supersede) == 1


def test_a_moved_state_version_refuses_the_commit() -> None:
    connection = Connection(state_written=False)
    store = PostgresRocmStore(lambda: connection)

    with pytest.raises(StaleStateError):
        store.commit(
            command=COMMAND,
            delta=StateDelta(state=StateRow(version=2)),
            intents=(_intent("rocm:t:root"),),
            expected_version=1,
            now=NOW,
        )
    assert len(connection.calls) == 1  # nothing after the fence


class LoadConnection:
    def __init__(self) -> None:
        self.params: list[tuple[Any, ...]] = []

    def __enter__(self) -> LoadConnection:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> Result:
        self.params.append(params)
        if "FROM alerting_rocm_state" in sql:
            return Result(
                (7, NOW, None, {"jobs": {}}, None, {}, NOW, NOW, NOW, None, "shadow", {})
            )
        if "FROM alerting_rocm_attempts" in sql:
            row = _row()
            a = row.attempt
            return Result(
                (
                    a.job_uuid, a.build_number, a.branch, row.unit, row.is_main,
                    a.source.value, a.step_key, a.label, row.grp, a.queue, row.pool,
                    None, None, a.started_at, a.finished_at, a.state.value, 1, None,
                    False, None, None, None, None,
                    [{"exit_status": "75", "signal_reason": "*", "limit": 2}],
                    None, None, None, "read", 1, False, None, None, "line", None, None, NOW,
                )
            )
        return Result()


def test_load_reads_the_look_back_and_maps_rows() -> None:
    connection = LoadConnection()
    state = PostgresRocmStore(lambda: connection).load(now=NOW, cfg=Config())

    assert state.state.version == 7 and state.state.waiting == {"jobs": {}}
    attempt = state.attempts[0]
    assert attempt.attempt.retry_rules == (RetryRule("75", "*", 2),)
    assert attempt.read_status is ReadStatus.READ
    assert connection.params[1] == (NOW - timedelta(hours=96),)
    # Resolved threads for 48 hours (a perf-eval thread reopens within 48),
    # ended episodes for 24.
    assert connection.params[3] == (NOW - timedelta(hours=48),)
    assert connection.params[4] == (NOW - timedelta(hours=24),)


def test_the_runtime_factory_builds_without_touching_the_network(monkeypatch: pytest.MonkeyPatch) -> None:
    import psycopg

    monkeypatch.setattr(psycopg, "connect", lambda *args, **kwargs: None)
    runtime = rocm_store.build_rocm_runtime(
        database_url="postgresql://example.invalid/alerting",
        buildkite_token="t",
        clickhouse_url="https://clickhouse.invalid",
        clickhouse_user="u",
        clickhouse_password="p",
        slack=None,  # type: ignore[arg-type]
        clock=None,  # type: ignore[arg-type]
        channel=None,
        owner=None,
        live=True,
    )

    assert isinstance(runtime, AlertingRuntime)


def test_a_loaded_pull_request_attempt_keeps_its_unit_on_a_re_read() -> None:
    """The table has no pull-request column; the unit carries it, so merging
    a re-read span (which has no pull request) keeps `pr:<n>`."""
    values = (
        "00000000-0000-4000-8000-000000000009", 109251, "author-01:topic", "pr:4242", False,
        "graphql", "lora", "(MI300) LoRA", "(MI300) LoRA", "amd_mi300_1", "MI300",
        None, None, NOW, NOW, "failed", 1, None,
        False, False, None, None, None, None,
        True, None, NOW, "read", 1, False, None, None, None, None, None, NOW,
    )
    row = rocm_store._attempt_row(values)
    assert row.attempt.pull_request == 4242 and row.unit == "pr:4242"


def test_a_loaded_perf_eval_attempt_stays_in_the_ledger_on_a_re_read() -> None:
    """The table has no pipeline column; the queue gives it, so a re-read
    span keeps a perf-eval row a perf-eval candidate."""
    from alerting.rocm.engine import ingest
    from alerting.rocm.model import EngineState, Observations

    values = (
        "00000000-0000-4000-8000-000000000010", 911, "main", "main:911", True,
        "graphql", None, ":amd: kimi_k3-mi355x", ":amd: kimi_k3-mi355x", "mi355_perf_eval", "MI355-PERF",
        None, None, NOW, NOW, "failed", -1, "PROCESS_RUN_ERROR",
        False, False, None, None, None, None,
        True, None, NOW, "none", 0, False, "containers_never_connected", "pods", None, None, None, NOW,
    )
    row = rocm_store._attempt_row(values)
    reread = replace(row.attempt, source=AttemptSource.OTEL, signal_reason=None)

    changed = ingest(EngineState(attempts=(row,)), Observations(now=NOW, attempts=(reread,)), Config())

    assert row.attempt.pipeline == "perf-eval"
    assert changed[row.job_uuid].read_status is ReadStatus.NONE
    assert changed[row.job_uuid].attempt.signal_reason == "PROCESS_RUN_ERROR"


def test_a_loaded_hint_written_with_a_signature_name_reads_without_it() -> None:
    """Rows written before hints left out the signature's name still show
    no internal key."""
    values = (
        "00000000-0000-4000-8000-000000000011", 112903, "main", "main:112903", True,
        "graphql", "image-build-amd", ":docker: Build ROCm test image", "image-build-amd", "amd-cpu", "amd-cpu",
        None, None, NOW, NOW, "failed", 1, None,
        False, False, None, None, None, None,
        True, None, NOW, "read", 1, False, None, None, "gpu_no_device: #38 5.543 Error: x", None, None, NOW,
    )
    assert rocm_store._attempt_row(values).line == "#38 5.543 Error: x"


def test_nul_bytes_are_stripped_from_every_value_written() -> None:
    connection = Connection()
    store = PostgresRocmStore(lambda: connection)
    row = _row()
    row = replace(row, line="boom\x00bad", event_text="ev\x00t", attempt=replace(row.attempt, label="L\x00"))
    episode = EpisodeRow("I:x", "I", "x", "open", NOW, NOW, details={"lines": [["a\x00b"]], "k\x00": 1})

    store.commit(
        command=COMMAND,
        delta=StateDelta(
            state=StateRow(version=4, health={"reasons": ["otel: \x00"]}),
            attempts=(row,),
            episodes=(episode,),
        ),
        intents=(),
        expected_version=3,
        now=NOW,
    )

    written = [value for _, params in connection.calls for value in params if isinstance(value, str)]
    assert written and not any("\x00" in value or "\\u0000" in value for value in written)


class DayConnection(LoadConnection):
    """A load that finds one daily message with the given stored lines."""

    def __init__(self, lines: list[Any]) -> None:
        super().__init__()
        self.lines = lines

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> Result:
        if "FROM alerting_rocm_day_messages" in sql:
            self.params.append(params)
            return Result((NOW.date(), "rocm:day:2026-12-08:root", "live", self.lines, {"ids": ["a", "b"]}, 3))
        return super().execute(sql, params)


def test_day_lines_load_old_strings_and_segment_lists_and_are_written_as_segment_lists() -> None:
    """Live rows written before day lines had segments hold plain strings:
    they load as text and render as it. New lines are JSON segment lists."""
    old = "00:01 gate: image-build-amd ended failed on main build 112903, exit 1, no known line"
    new = [["t", "19:33 "], ["s", "Pods"], ["t", " · MI355 DPX · "], ["b", 113163, "main build 113163", None]]
    day = PostgresRocmStore(lambda: DayConnection([old, new])).load(now=NOW, cfg=Config()).days[0]

    assert [render.line(line) for line in day.lines] == [
        old,
        "19:33 *Pods* · MI355 DPX · <https://buildkite.com/vllm/ci/builds/113163|main build 113163>",
    ]
    connection = Connection()
    PostgresRocmStore(lambda: connection).commit(
        command=COMMAND, delta=StateDelta(state=StateRow(version=4), days=(day,)), intents=(), expected_version=3, now=NOW
    )
    written = next(params for sql, params in connection.calls if sql.startswith("INSERT INTO alerting_rocm_day_messages"))
    assert json.loads(written[3]) == [[["t", old]], new]
