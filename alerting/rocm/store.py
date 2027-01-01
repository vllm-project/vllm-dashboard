"""Postgres state of the ROCm alert path (migration 0054) and its wiring.

`load` reads what one evaluation needs; `commit` writes the evaluation's
delta, its outbox intents and the execution's completion in one
transaction, fenced by the state row's version.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Sequence
from dataclasses import asdict
from datetime import date, datetime, timedelta
from typing import Any, Protocol

from alerting.commands import ScheduledCommand
from alerting.ports import Clock, NotificationIntent, SlackPort
from alerting.postgres import PostgresAlertStore, _executemany
from alerting.runtime import AlertingRuntime
from alerting.rocm import config, signatures
from alerting.rocm.config import Config
from alerting.rocm.findings import lines_from, lines_json
from alerting.rocm.model import (
    AttemptRow,
    AttemptSource,
    DayMessageRow,
    EngineState,
    EpisodeRow,
    GroupResultRow,
    JobAttempt,
    JobState,
    PoolAgents,
    ReadStatus,
    RetryRule,
    RunningAgent,
    StateDelta,
    StateRow,
    ThreadRow,
    ThreadStatus,
    Tier,
)

_PIPELINE_FROM_URL = re.compile(r"^https://buildkite\.com/[^/]+/([^/]+)/builds/")
# The queues the snapshot reads cover: ROCm's, and perf-eval's.
_PERF_QUEUES = list(config.PERF_QUEUES)


class StaleStateError(RuntimeError):
    """Another evaluation committed first; this one must not overwrite it."""


class RocmStore(Protocol):
    def load(self, *, now: datetime, cfg: Config) -> EngineState: ...

    def commit(
        self,
        *,
        command: ScheduledCommand,
        delta: StateDelta,
        intents: Sequence[NotificationIntent],
        expected_version: int,
        now: datetime,
    ) -> None: ...

    def pool_agents(self, *, since: datetime) -> list[PoolAgents]: ...

    def running_agents(self, *, since: datetime) -> list[RunningAgent]: ...


def _encode(value: Any) -> Any:
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    raise TypeError(f"not JSON serializable: {type(value).__name__}")


def _no_nul(value: Any) -> Any:
    """Postgres text and jsonb reject NUL (0x00); strip it from text that
    came from logs, events or Buildkite fields."""
    if isinstance(value, str):
        return value.replace("\x00", "")
    if isinstance(value, dict):
        return {_no_nul(k): _no_nul(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_no_nul(v) for v in value]
    if isinstance(value, tuple):
        return tuple(_no_nul(v) for v in value)
    return value


def _write_many(connection: Any, sql: str, rows: list[tuple[Any, ...]]) -> None:
    _executemany(connection, sql, [tuple(_no_nul(v) for v in row) for row in rows])


def _json(value: Any) -> str:
    return json.dumps(_no_nul(json.loads(json.dumps(value, default=_encode))), sort_keys=True)


def _retry_rules(raw: Any) -> tuple[RetryRule, ...] | None:
    if not isinstance(raw, list):
        return None
    return tuple(
        RetryRule(
            exit_status=item.get("exit_status"),
            signal_reason=item.get("signal_reason"),
            limit=item.get("limit"),
        )
        for item in raw
        if isinstance(item, dict)
    )


_ATTEMPT_COLUMNS = (
    "job_uuid, build_number, branch, unit, is_main, source, step_key, label, grp,"
    " queue, pool, created_at, runnable_at, started_at, finished_at, state,"
    " exit_status, signal_reason, soft_failed, retried, retry_type, retry_source,"
    " retries_count, retry_rules, stays_failed, node, enriched_at, read_status,"
    " read_attempts, events_read, signature, signature_class, line, event_text,"
    " recovered_at, observed_at"
)
# retry_rules (the 24th column) is JSON.
_ATTEMPT_PLACEHOLDERS = ", ".join(
    "%s::jsonb" if index == 23 else "%s" for index in range(37)
)
_THREAD_COLUMNS = (
    "thread_uid, thread_key, class, subject, status, tier, peak_tier, opened_at,"
    " resolved_at, reopened_at, paged_at, re_mentioned_at, root_delivery_id,"
    " root_mode, reply_seq, edit_seq, members, details"
)
_EPISODE_COLUMNS = (
    "episode_uid, rule, subject, thread_uid, status, tier, started_at, ended_at,"
    " last_evidence_at, details"
)
_STATE_COLUMNS = (
    "version, otel_cursor, fivetran_cursor, waiting, gate_stats, budget,"
    " bootstrap_done_at, last_eval_at, last_good_at, last_log_read_ok_at,"
    " delivery_mode, health"
)


def _attempt_row(row: Sequence[Any]) -> AttemptRow:
    (
        job_uuid, build_number, branch, unit, is_main, source, step_key, label, grp,
        queue, pool, created_at, runnable_at, started_at, finished_at, state,
        exit_status, signal_reason, soft_failed, retried, retry_type, retry_source,
        retries_count, retry_rules, stays_failed, node, enriched_at, read_status,
        read_attempts, events_read, signature, signature_class, line, event_text,
        recovered_at, observed_at,
    ) = row
    attempt = JobAttempt(
        job_uuid=job_uuid,
        # No column of its own: only perf-eval's jobs on its queues and ci's
        # enter the ledger.
        pipeline=config.pipeline_of(queue),
        build_number=int(build_number),
        branch=branch,
        queue=queue,
        label=label,
        step_key=step_key,
        state=JobState(state),
        source=AttemptSource(source),
        soft_failed=bool(soft_failed),
        exit_status=exit_status,
        signal_reason=signal_reason,
        created_at=created_at,
        runnable_at=runnable_at,
        started_at=started_at,
        finished_at=finished_at,
        retried=retried,
        retries_count=retries_count,
        retry_type=retry_type,
        retry_source=retry_source,
        retry_rules=_retry_rules(retry_rules),
        # No column of its own: the unit holds it, and a re-read must not
        # turn `pr:<n>` into `branch:<name>`.
        pull_request=int(unit[3:]) if unit.startswith("pr:") and unit[3:].isdigit() else None,
        node=node,
    )
    return AttemptRow(
        attempt=attempt,
        unit=unit,
        is_main=bool(is_main),
        grp=grp,
        pool=pool,
        stays_failed=stays_failed,
        enriched_at=enriched_at,
        read_status=ReadStatus(read_status),
        read_attempts=int(read_attempts),
        events_read=bool(events_read),
        signature=signature,
        signature_class=signature_class,
        # Hints written before they left out the signature's name.
        line=signatures.without_name(line) if signature in (None, signatures.PRE_TEST_STOP) else line,
        event_text=event_text,
        recovered_at=recovered_at,
        observed_at=observed_at,
    )


def _attempt_values(row: AttemptRow, now: datetime) -> tuple[Any, ...]:
    a = row.attempt
    if a.finished_at is None:
        raise ValueError(f"attempt {a.job_uuid} has no finish time")
    return (
        a.job_uuid, a.build_number, a.branch, row.unit, row.is_main, a.source.value,
        a.step_key, a.label, row.grp, a.queue, row.pool, a.created_at, a.runnable_at,
        a.started_at, a.finished_at, a.state.value, a.exit_status, a.signal_reason,
        a.soft_failed, a.retried, a.retry_type, a.retry_source, a.retries_count,
        _json([asdict(rule) for rule in a.retry_rules]) if a.retry_rules is not None else None,
        row.stays_failed, a.node, row.enriched_at, row.read_status.value,
        row.read_attempts, row.events_read, row.signature, row.signature_class,
        row.line[:300] if row.line else row.line,
        row.event_text[:500] if row.event_text else row.event_text,
        row.recovered_at, row.observed_at or now, now,
    )


def _thread_row(row: Sequence[Any]) -> ThreadRow:
    return ThreadRow(
        thread_uid=row[0],
        thread_key=row[1],
        cls=row[2],
        subject=row[3],
        status=ThreadStatus(row[4]),
        tier=Tier(row[5]),
        peak_tier=Tier(row[6]),
        opened_at=row[7],
        resolved_at=row[8],
        reopened_at=row[9],
        paged_at=row[10],
        re_mentioned_at=row[11],
        root_delivery_id=row[12],
        root_mode=row[13],
        reply_seq=int(row[14]),
        edit_seq=int(row[15]),
        members=dict(row[16] or {}),
        details=dict(row[17] or {}),
    )


def _episode_row(row: Sequence[Any]) -> EpisodeRow:
    return EpisodeRow(
        episode_uid=row[0],
        rule=row[1],
        subject=row[2],
        thread_uid=row[3],
        status=row[4],
        tier=Tier(row[5]) if row[5] else None,
        started_at=row[6],
        ended_at=row[7],
        last_evidence_at=row[8],
        details=dict(row[9] or {}),
    )


def _state_row(row: Sequence[Any] | None) -> StateRow:
    if row is None:
        return StateRow()
    return StateRow(
        version=int(row[0]),
        otel_cursor=row[1],
        fivetran_cursor=row[2],
        waiting=dict(row[3] or {}),
        gate_stats=dict(row[4]) if row[4] is not None else None,
        budget=dict(row[5] or {}),
        bootstrap_done_at=row[6],
        last_eval_at=row[7],
        last_good_at=row[8],
        last_log_read_ok_at=row[9],
        delivery_mode=row[10],
        health=dict(row[11] or {}),
    )


class PostgresRocmStore:
    """Production `RocmStore` and the snapshot reads of the queue poll."""

    def __init__(self, connection_factory: Callable[[], Any]) -> None:
        self._connection_factory = connection_factory

    def load(self, *, now: datetime, cfg: Config) -> EngineState:
        since = now - cfg.lookback
        history = now - cfg.history
        with self._connection_factory() as connection:
            state = connection.execute(
                f"SELECT {_STATE_COLUMNS} FROM alerting_rocm_state WHERE id = 1"
            ).fetchone()
            attempts = connection.execute(
                f"""
                SELECT {_ATTEMPT_COLUMNS} FROM alerting_rocm_attempts
                WHERE finished_at >= %s
                ORDER BY finished_at, job_uuid
                """,
                (since,),
            ).fetchall()
            results = connection.execute(
                """
                SELECT grp, build_number, unit, is_main, result, tests_ran, at
                FROM alerting_rocm_group_results
                WHERE at >= %s
                ORDER BY at, grp, build_number
                """,
                (since,),
            ).fetchall()
            threads = connection.execute(
                f"""
                SELECT {_THREAD_COLUMNS} FROM alerting_rocm_threads
                WHERE status = 'open' OR resolved_at >= %s
                ORDER BY opened_at, thread_uid
                """,
                (now - cfg.thread_history,),
            ).fetchall()
            episodes = connection.execute(
                f"""
                SELECT {_EPISODE_COLUMNS} FROM alerting_rocm_episodes
                WHERE status = 'open' OR ended_at >= %s
                ORDER BY started_at, episode_uid
                """,
                (history,),
            ).fetchall()
            days = connection.execute(
                """
                SELECT day, root_delivery_id, root_mode, lines, summary, edit_seq
                FROM alerting_rocm_day_messages
                WHERE day >= %s
                ORDER BY day
                """,
                ((now - timedelta(days=1)).date(),),
            ).fetchall()
        return EngineState(
            state=_state_row(state),
            attempts=tuple(_attempt_row(row) for row in attempts),
            group_results=tuple(
                GroupResultRow(
                    grp=row[0],
                    build_number=int(row[1]),
                    unit=row[2],
                    is_main=bool(row[3]),
                    result=row[4],
                    tests_ran=bool(row[5]),
                    at=row[6],
                )
                for row in results
            ),
            threads=tuple(_thread_row(row) for row in threads),
            episodes=tuple(_episode_row(row) for row in episodes),
            days=tuple(
                DayMessageRow(
                    day=row[0],
                    root_delivery_id=row[1],
                    root_mode=row[2],
                    lines=lines_from(row[3] or []),
                    summary=dict(row[4]) if row[4] is not None else None,
                    edit_seq=int(row[5]),
                )
                for row in days
            ),
        )

    def commit(
        self,
        *,
        command: ScheduledCommand,
        delta: StateDelta,
        intents: Sequence[NotificationIntent],
        expected_version: int,
        now: datetime,
    ) -> None:
        with self._connection_factory() as connection:
            with connection.transaction():
                self._write_state(connection, delta.state, expected_version, now)
                if delta.attempts:
                    _write_many(
                        connection,
                        f"""
                        INSERT INTO alerting_rocm_attempts ({_ATTEMPT_COLUMNS}, updated_at)
                        VALUES ({_ATTEMPT_PLACEHOLDERS})
                        ON CONFLICT (job_uuid) DO UPDATE SET
                        {_update_set(_ATTEMPT_COLUMNS, skip=("job_uuid", "observed_at"))},
                            updated_at = EXCLUDED.updated_at
                        """,
                        [_attempt_values(row, now) for row in delta.attempts],
                    )
                if delta.group_results:
                    _write_many(
                        connection,
                        """
                        INSERT INTO alerting_rocm_group_results (
                            grp, build_number, unit, is_main, result, tests_ran, at
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s)
                        ON CONFLICT (grp, build_number, result) DO UPDATE SET
                            unit = EXCLUDED.unit, is_main = EXCLUDED.is_main,
                            tests_ran = EXCLUDED.tests_ran, at = EXCLUDED.at
                        """,
                        [
                            (r.grp, r.build_number, r.unit, r.is_main, r.result, r.tests_ran, r.at)
                            for r in delta.group_results
                        ],
                    )
                if delta.threads:
                    _write_many(
                        connection,
                        f"""
                        INSERT INTO alerting_rocm_threads ({_THREAD_COLUMNS}, updated_at)
                        VALUES ({", ".join(["%s"] * 16)}, %s::jsonb, %s::jsonb, %s)
                        ON CONFLICT (thread_uid) DO UPDATE SET
                        {_update_set(_THREAD_COLUMNS, skip=("thread_uid",))},
                            updated_at = EXCLUDED.updated_at
                        """,
                        [
                            (
                                t.thread_uid, t.thread_key, t.cls, t.subject, t.status.value,
                                t.tier.value, t.peak_tier.value, t.opened_at, t.resolved_at,
                                t.reopened_at, t.paged_at, t.re_mentioned_at,
                                t.root_delivery_id, t.root_mode, t.reply_seq, t.edit_seq,
                                _json(dict(t.members)), _json(dict(t.details)), now,
                            )
                            for t in delta.threads
                        ],
                    )
                if delta.episodes:
                    _write_many(
                        connection,
                        f"""
                        INSERT INTO alerting_rocm_episodes ({_EPISODE_COLUMNS}, updated_at)
                        VALUES ({", ".join(["%s"] * 9)}, %s::jsonb, %s)
                        ON CONFLICT (episode_uid) DO UPDATE SET
                        {_update_set(_EPISODE_COLUMNS, skip=("episode_uid",))},
                            updated_at = EXCLUDED.updated_at
                        """,
                        [
                            (
                                e.episode_uid, e.rule, e.subject, e.thread_uid, e.status,
                                e.tier.value if e.tier else None, e.started_at, e.ended_at,
                                e.last_evidence_at, _json(dict(e.details)), now,
                            )
                            for e in delta.episodes
                        ],
                    )
                if delta.days:
                    _write_many(
                        connection,
                        """
                        INSERT INTO alerting_rocm_day_messages (
                            day, root_delivery_id, root_mode, lines, summary, edit_seq,
                            updated_at
                        ) VALUES (%s, %s, %s, %s::jsonb, %s::jsonb, %s, %s)
                        ON CONFLICT (day) DO UPDATE SET
                            root_delivery_id = EXCLUDED.root_delivery_id,
                            root_mode = EXCLUDED.root_mode, lines = EXCLUDED.lines,
                            summary = EXCLUDED.summary, edit_seq = EXCLUDED.edit_seq,
                            updated_at = EXCLUDED.updated_at
                        """,
                        [
                            (
                                d.day, d.root_delivery_id, d.root_mode, _json(lines_json(d.lines)),
                                _json(dict(d.summary)) if d.summary is not None else None,
                                d.edit_seq, now,
                            )
                            for d in delta.days
                        ],
                    )
                for intent in intents:
                    PostgresAlertStore._enqueue(connection, intent, next_attempt_at=now)
                completed = connection.execute(
                    """
                    UPDATE alerting_automation_executions
                    SET status = 'completed', completed_at = %s,
                        lease_expires_at = NULL, last_error = NULL
                    WHERE idempotency_key = %s AND status = 'running'
                    """,
                    (now, command.idempotency_key),
                )
                if completed.rowcount != 1:
                    raise RuntimeError("ROCm evaluation was not running at commit")

    @staticmethod
    def _write_state(
        connection: Any, row: StateRow, expected_version: int, now: datetime
    ) -> None:
        values = (
            row.version, row.otel_cursor, row.fivetran_cursor, _json(dict(row.waiting)),
            _json(dict(row.gate_stats)) if row.gate_stats is not None else None,
            _json(dict(row.budget)), row.bootstrap_done_at, row.last_eval_at,
            row.last_good_at, row.last_log_read_ok_at, row.delivery_mode,
            _json(dict(row.health)), now,
        )
        written = connection.execute(
            f"""
            INSERT INTO alerting_rocm_state (id, {_STATE_COLUMNS}, updated_at)
            VALUES (1, %s, %s, %s, %s::jsonb, %s::jsonb, %s::jsonb, %s, %s, %s, %s,
                    %s, %s::jsonb, %s)
            ON CONFLICT (id) DO UPDATE SET
            {_update_set(_STATE_COLUMNS, skip=())},
                updated_at = EXCLUDED.updated_at
            WHERE alerting_rocm_state.version = %s
            RETURNING version
            """,
            (*values, expected_version),
        ).fetchone()
        if written is None:
            raise StaleStateError(
                f"ROCm state moved past version {expected_version}; not overwriting it"
            )

    def pool_agents(self, *, since: datetime) -> list[PoolAgents]:
        with self._connection_factory() as connection:
            rows = connection.execute(
                """
                SELECT queue, max(agents_total), max(agents_busy), max(jobs_running),
                       count(*), max(polled_at)
                FROM queue_snapshots
                WHERE polled_at >= %s
                  AND (queue = 'amd-cpu' OR starts_with(queue, 'amd_') OR queue = ANY(%s))
                GROUP BY queue
                ORDER BY queue
                """,
                (since, _PERF_QUEUES),
            ).fetchall()
        return [
            PoolAgents(
                queue=row[0],
                agents_total_peak=int(row[1]),
                agents_busy_peak=int(row[2]),
                jobs_running_peak=int(row[3]),
                samples=int(row[4]),
                newest_polled_at=row[5],
            )
            for row in rows
        ]

    def running_agents(self, *, since: datetime) -> list[RunningAgent]:
        with self._connection_factory() as connection:
            rows = connection.execute(
                """
                SELECT agent_name, queues, job_url, build_number, job_label,
                       min(polled_at), max(polled_at)
                FROM buildkite_agent_snapshots
                WHERE polled_at >= %s
                  AND job_url IS NOT NULL
                  AND EXISTS (
                      SELECT 1 FROM unnest(queues) AS q
                      WHERE q = 'amd-cpu' OR starts_with(q, 'amd_') OR q = ANY(%s)
                  )
                GROUP BY agent_name, queues, job_url, build_number, job_label
                ORDER BY min(polled_at), agent_name
                """,
                (since, _PERF_QUEUES),
            ).fetchall()
        agents = []
        for row in rows:
            match = _PIPELINE_FROM_URL.match(str(row[2] or ""))
            agents.append(
                RunningAgent(
                    agent_name=row[0],
                    queues=tuple(row[1] or ()),
                    pipeline=match.group(1) if match else None,
                    build_number=int(row[3]) if row[3] is not None else None,
                    job_label=row[4],
                    first_seen=row[5],
                    last_seen=row[6],
                )
            )
        return agents


def _update_set(columns: str, *, skip: Sequence[str]) -> str:
    names = [name.strip() for name in columns.split(",")]
    return ",\n".join(
        f"    {name} = EXCLUDED.{name}" for name in names if name and name not in skip
    )


def build_rocm_runtime(
    *,
    database_url: str,
    buildkite_token: str,
    clickhouse_url: str,
    clickhouse_user: str,
    clickhouse_password: str,
    slack: SlackPort,
    clock: Clock,
    channel: str | None,
    owner: str | None,
    live: bool,
    group: str | None = None,
) -> AlertingRuntime:
    """Wire one ROCm evaluation: Postgres, ClickHouse, Buildkite, the outbox."""
    import psycopg

    from alerting.fast_ci import ClickHouseQueryClient
    from alerting.ports import AlertPath, DeliveryMode
    from alerting.rocm.handler import RocmEvaluationHandler
    from alerting.rocm.rules import RocmRules
    from alerting.rocm.sources import (
        BuildkiteGraphQLClient,
        BuildkiteLogReader,
        PointBudget,
        RocmSources,
    )

    def connect() -> Any:
        return psycopg.connect(database_url, autocommit=True, prepare_threshold=None)

    outbox = PostgresAlertStore(connect)
    store = PostgresRocmStore(connect)
    rules = RocmRules()
    cfg = Config()

    def graphql(budget: PointBudget) -> BuildkiteGraphQLClient:
        return BuildkiteGraphQLClient(token=buildkite_token, budget=budget)

    sources = RocmSources(
        warehouse=ClickHouseQueryClient(
            url=clickhouse_url, user=clickhouse_user, password=clickhouse_password
        ),
        graphql=graphql,
        logs=BuildkiteLogReader(token=buildkite_token),
        snapshots=store,
        cfg=cfg,
        keep_patterns=rules.log_keep,
    )
    handler = RocmEvaluationHandler(
        store=store,
        sources=sources,
        rules=rules,
        clock=clock,
        cfg=cfg,
        channel=channel,
        owner=owner,
        group=group,
        mode=DeliveryMode.LIVE if live else DeliveryMode.SHADOW,
    )
    return AlertingRuntime(
        executions=outbox,
        outbox=outbox,
        slack=slack,
        clock=clock,
        handlers={"rocm_evaluate": handler},
        alert_path=AlertPath.ROCM,
        dispatch_rounds=3,
    )
