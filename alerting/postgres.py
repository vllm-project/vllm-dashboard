"""Postgres adapter for execution, alert state, and notification outbox."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from alerting.analyzer import (
    AnalyzerRunner,
    CauseCategory,
    CheckpointRef,
    ComparisonContext,
    CompletedAnalysis,
    FailureCache,
    FailureCondition,
    FailureLifecycle,
    PullRequestRef,
    SuspiciousPR,
)
from alerting.commands import ScheduledCommand
from alerting.fast_ci import (
    STALE_NOTIFICATION_AGE,
    BatchFactory,
    FastFailureEvent,
    FastFailureState,
    ordered_unique_events,
    recovery_notification,
)
from alerting.full_ci import (
    FullCIReconciliationState,
    FullCIRun,
    ordered_unique_runs,
)
from alerting.infra import (
    DCGM_LIVE_WINDOW,
    HANG_UNBROKEN,
    READING_MAX_AGE,
    DiskMountObservation,
    GpuCountObservation,
    GpuDeadMemoryObservation,
    GpuFaultObservation,
    GpuTemperatureObservation,
    HostFaultObservation,
    HostReport,
    InfraAlertEpisode,
    normalize_hostname,
    InfraNotificationFactory,
    InfraScanPlan,
    InfraStateSnapshot,
    InfraSubjectState,
    InfraThreshold,
    QuarantineDecision,
    QuarantineStageChange,
    TRIGGER_XIDS,
    XidEvent,
)
from alerting.main_ci import (
    MainCIJobObservation,
    MainCILatestBuildRef,
    MainCIOpenAlertRef,
    image_build_notice,
    ordered_unique_observations,
)
from alerting.main_ci_analysis import (
    MainCIAnalysisRunner,
    MainCIAnalysisTarget,
    MainCIJobAnalysis,
)
from alerting.ports import (
    AlertPath,
    ClaimOutcome,
    Clock,
    DeliveryMode,
    DestinationMode,
    AutomationExecution,
    AutomationExecutionStatus,
    NotificationIntent,
    NotificationIntentRecord,
    OutboxStatus,
    SlackPort,
)
from alerting.runtime import AlertingRuntime
from alerting.selector_health import (
    FullRunRecord,
    RunComponent,
    SelectorAlertEpisode,
    SelectorDecision,
    SelectorHealthPlan,
    SelectorHealthState,
    SelectorNotificationFactory,
)

if TYPE_CHECKING:
    from alerting.daily_summary import ScrapeBuckets
    from alerting.migration import ImportedFastCIJob


def _executemany(connection: Any, sql: str, rows: list[tuple[Any, ...]]) -> None:
    """psycopg3 exposes executemany on cursors, not connections."""
    with connection.cursor() as cursor:
        cursor.executemany(sql, rows)


class PostgresAlertStore:
    """One database-backed implementation of all transactional alert stores."""

    def __init__(self, connection_factory: Callable[[], Any]) -> None:
        self._connection_factory = connection_factory

    @classmethod
    def from_database_url(cls, database_url: str) -> PostgresAlertStore:
        import psycopg

        return cls(
            lambda: psycopg.connect(
                database_url,
                autocommit=True,
                prepare_threshold=None,
            )
        )

    def claim(
        self, command: ScheduledCommand, *, now: datetime, lease_until: datetime
    ) -> ClaimOutcome:
        with self._connection_factory() as connection:
            with connection.transaction():
                inserted = connection.execute(
                    """
                    INSERT INTO alerting_automation_executions (
                        idempotency_key, command_type, schema_version, target_time,
                        status, attempts, lease_expires_at
                    ) VALUES (%s, %s, %s, %s, 'running', 1, %s)
                    ON CONFLICT (idempotency_key) DO NOTHING
                    RETURNING idempotency_key
                    """,
                    (
                        command.idempotency_key,
                        command.command_type,
                        command.schema_version,
                        command.target_time,
                        lease_until,
                    ),
                ).fetchone()
                if inserted is not None:
                    return ClaimOutcome.CLAIMED

                row = connection.execute(
                    """
                    SELECT status, lease_expires_at
                    FROM alerting_automation_executions
                    WHERE idempotency_key = %s
                    FOR UPDATE
                    """,
                    (command.idempotency_key,),
                ).fetchone()
                if row[0] == AutomationExecutionStatus.COMPLETED.value:
                    return ClaimOutcome.ALREADY_COMPLETED
                if (
                    row[0] == AutomationExecutionStatus.RUNNING.value
                    and row[1] is not None
                    and row[1] > now
                ):
                    return ClaimOutcome.LEASE_HELD
                connection.execute(
                    """
                    UPDATE alerting_automation_executions
                    SET status = 'running', attempts = attempts + 1,
                        lease_expires_at = %s, last_error = NULL
                    WHERE idempotency_key = %s
                    """,
                    (lease_until, command.idempotency_key),
                )
                return ClaimOutcome.CLAIMED

    def complete(self, idempotency_key: str, *, now: datetime) -> None:
        with self._connection_factory() as connection:
            connection.execute(
                """
                UPDATE alerting_automation_executions
                SET status = 'completed', completed_at = %s,
                    lease_expires_at = NULL, last_error = NULL
                WHERE idempotency_key = %s
                """,
                (now, idempotency_key),
            )

    def fail(self, idempotency_key: str, error: str, *, now: datetime) -> None:
        with self._connection_factory() as connection:
            connection.execute(
                """
                UPDATE alerting_automation_executions
                SET status = 'failed', last_error = %s, lease_expires_at = NULL
                WHERE idempotency_key = %s AND status <> 'completed'
                """,
                (error, idempotency_key),
            )

    def get(self, idempotency_key: str) -> AutomationExecution | None:
        with self._connection_factory() as connection:
            row = connection.execute(
                """
                SELECT idempotency_key, command_type, schema_version, target_time,
                       status, attempts, lease_expires_at, last_error, completed_at
                FROM alerting_automation_executions
                WHERE idempotency_key = %s
                """,
                (idempotency_key,),
            ).fetchone()
        if row is None:
            return None
        return AutomationExecution(
            idempotency_key=row[0],
            command_type=row[1],
            schema_version=row[2],
            target_time=row[3],
            status=AutomationExecutionStatus(row[4]),
            attempts=row[5],
            lease_expires_at=row[6],
            last_error=row[7],
            completed_at=row[8],
        )

    def enqueue(
        self,
        message: NotificationIntent,
        *,
        now: datetime,
        next_attempt_at: datetime | None = None,
    ) -> None:
        with self._connection_factory() as connection:
            self._enqueue(
                connection,
                message,
                next_attempt_at=next_attempt_at or now,
            )

    @staticmethod
    def _enqueue(
        connection: Any,
        message: NotificationIntent,
        *,
        next_attempt_at: datetime,
    ) -> None:
        if message.thread_parent is None and message.edit_of is None:
            connection.execute(
                """
                INSERT INTO alerting_notification_outbox (
                    delivery_id, alert_ref, alert_path, delivery_mode,
                    destination_mode, destination, payload, next_attempt_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb, %s)
                ON CONFLICT (delivery_id) DO NOTHING
                """,
                (
                    message.delivery_id,
                    message.alert_ref,
                    message.alert_path.value,
                    message.delivery_mode.value,
                    message.destination_mode.value,
                    message.destination,
                    json.dumps(message.payload),
                    next_attempt_at,
                ),
            )
            return
        # Thread replies and edits (migration 0054). A new edit supersedes
        # the target's still-pending edits, so only the latest one posts.
        inserted = connection.execute(
            """
            INSERT INTO alerting_notification_outbox (
                delivery_id, alert_ref, alert_path, delivery_mode,
                destination_mode, destination, payload, next_attempt_at,
                thread_parent, edit_of
            ) VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s, %s)
            ON CONFLICT (delivery_id) DO NOTHING
            RETURNING delivery_id
            """,
            (
                message.delivery_id,
                message.alert_ref,
                message.alert_path.value,
                message.delivery_mode.value,
                message.destination_mode.value,
                message.destination,
                json.dumps(message.payload),
                next_attempt_at,
                message.thread_parent,
                message.edit_of,
            ),
        ).fetchone()
        if inserted is not None and message.edit_of is not None:
            connection.execute(
                """
                UPDATE alerting_notification_outbox
                SET superseded_by = %s
                WHERE edit_of = %s
                  AND delivery_id <> %s
                  AND status IN ('pending', 'retrying')
                  AND superseded_by IS NULL
                """,
                (message.delivery_id, message.edit_of, message.delivery_id),
            )

    def lease_due(
        self,
        *,
        now: datetime,
        lease_until: datetime,
        limit: int,
        alert_path: AlertPath | None = None,
    ) -> list[NotificationIntentRecord]:
        with self._connection_factory() as connection:
            with connection.transaction():
                rows = connection.execute(
                    """
                    WITH due AS (
                        SELECT o.delivery_id
                        FROM alerting_notification_outbox AS o
                        WHERE o.status IN ('pending', 'retrying')
                          AND o.delivery_mode = 'live'
                          AND (%s::text IS NULL OR o.alert_path = %s)
                          AND o.superseded_by IS NULL
                          AND o.next_attempt_at <= %s
                          AND (o.lease_expires_at IS NULL OR o.lease_expires_at <= %s)
                          -- A thread reply or edit waits for its target.
                          AND (
                              COALESCE(o.thread_parent, o.edit_of) IS NULL
                              OR NOT EXISTS (
                                  SELECT 1
                                  FROM alerting_notification_outbox AS target
                                  WHERE target.delivery_id
                                        = COALESCE(o.thread_parent, o.edit_of)
                                    AND target.status IN ('pending', 'retrying')
                                    AND target.delivery_mode = 'live'
                              )
                          )
                        ORDER BY o.next_attempt_at, o.created_at, o.delivery_id
                        FOR UPDATE OF o SKIP LOCKED
                        LIMIT %s
                    )
                    UPDATE alerting_notification_outbox AS outbox
                    SET lease_expires_at = %s, attempts = outbox.attempts + 1
                    FROM due
                    WHERE outbox.delivery_id = due.delivery_id
                    RETURNING outbox.delivery_id, outbox.alert_ref,
                              outbox.alert_path, outbox.delivery_mode,
                              outbox.destination_mode, outbox.destination,
                              outbox.payload, outbox.status, outbox.attempts,
                              outbox.next_attempt_at, outbox.lease_expires_at,
                              outbox.slack_ts, outbox.last_error,
                              outbox.created_at, outbox.superseded_by,
                              outbox.thread_parent, outbox.edit_of
                    """,
                    (
                        alert_path.value if alert_path is not None else None,
                        alert_path.value if alert_path is not None else None,
                        now,
                        now,
                        limit,
                        lease_until,
                    ),
                ).fetchall()
        return [self._outbox_record(row) for row in rows]

    @staticmethod
    def _outbox_record(row: Any) -> NotificationIntentRecord:
        return NotificationIntentRecord(
            delivery_id=row[0],
            alert_ref=row[1],
            alert_path=AlertPath(row[2]),
            delivery_mode=DeliveryMode(row[3]),
            destination_mode=DestinationMode(row[4]),
            destination=row[5],
            payload=dict(row[6]),
            status=OutboxStatus(row[7]),
            attempts=row[8],
            next_attempt_at=row[9],
            created_at=row[13],
            lease_expires_at=row[10],
            slack_ts=row[11],
            last_error=row[12],
            superseded_by=row[14],
            thread_parent=row[15] if len(row) > 15 else None,
            edit_of=row[16] if len(row) > 16 else None,
        )

    def mark_delivered(
        self, delivery_id: str, *, slack_ts: str | None, now: datetime
    ) -> None:
        self._update_outbox(
            delivery_id,
            """
            status = 'delivered', slack_ts = %s, lease_expires_at = NULL,
            last_error = NULL
            """,
            (slack_ts,),
        )

    def mark_retrying(
        self,
        delivery_id: str,
        *,
        error: str,
        next_attempt_at: datetime,
        now: datetime,
    ) -> None:
        self._update_outbox(
            delivery_id,
            """
            status = 'retrying', last_error = %s, next_attempt_at = %s,
            lease_expires_at = NULL
            """,
            (error, next_attempt_at),
            guard_delivered=True,
        )

    def mark_dead_letter(self, delivery_id: str, *, error: str, now: datetime) -> None:
        self._update_outbox(
            delivery_id,
            "status = 'dead_letter', last_error = %s, lease_expires_at = NULL",
            (error,),
            guard_delivered=True,
        )

    def _update_outbox(
        self,
        delivery_id: str,
        assignments: str,
        values: tuple[Any, ...],
        *,
        guard_delivered: bool = False,
    ) -> None:
        delivered_guard = "AND status <> 'delivered'" if guard_delivered else ""
        with self._connection_factory() as connection:
            connection.execute(
                f"""
                UPDATE alerting_notification_outbox
                SET {assignments}
                WHERE delivery_id = %s {delivered_guard}
                """,
                (*values, delivery_id),
            )

    def get_outbox(self, delivery_id: str) -> NotificationIntentRecord | None:
        with self._connection_factory() as connection:
            row = connection.execute(
                """
                SELECT delivery_id, alert_ref, alert_path, delivery_mode,
                       destination_mode, destination,
                       payload, status, attempts, next_attempt_at,
                       lease_expires_at, slack_ts, last_error, created_at,
                       superseded_by, thread_parent, edit_of
                FROM alerting_notification_outbox
                WHERE delivery_id = %s
                """,
                (delivery_id,),
            ).fetchone()
        return self._outbox_record(row) if row is not None else None

    def shadow_outputs(
        self, *, alert_path: AlertPath, limit: int
    ) -> list[NotificationIntentRecord]:
        with self._connection_factory() as connection:
            rows = connection.execute(
                """
                SELECT delivery_id, alert_ref, alert_path, delivery_mode,
                       destination_mode, destination, payload, status, attempts,
                       next_attempt_at, lease_expires_at, slack_ts, last_error,
                       created_at, superseded_by, thread_parent, edit_of
                FROM alerting_notification_outbox
                WHERE alert_path = %s AND delivery_mode = 'shadow'
                ORDER BY created_at DESC, delivery_id DESC
                LIMIT %s
                """,
                (alert_path.value, limit),
            ).fetchall()
        return [self._outbox_record(row) for row in rows]

    def runs_missing_commit_pull_request(
        self, *, limit: int
    ) -> list[tuple[str, str]]:
        """Analyzed runs whose commit was never resolved to a pull request.

        Rows analyzed before the run carried those columns keep a null there
        forever, since an analysis never runs twice for the same build.
        """
        with self._connection_factory() as connection:
            rows = connection.execute(
                """
                SELECT buildkite_build_id, commit_sha
                FROM alerting_full_ci_runs
                WHERE commit_pr_number IS NULL
                ORDER BY scheduled_at DESC
                LIMIT %s
                """,
                (limit,),
            ).fetchall()
        return [(str(row[0]), str(row[1])) for row in rows]

    def record_commit_pull_request(
        self, *, build_id: str, number: int, url: str, title: str
    ) -> None:
        with self._connection_factory() as connection:
            connection.execute(
                """
                UPDATE alerting_full_ci_runs
                SET commit_pr_number = %s,
                    commit_pr_url = %s,
                    commit_pr_title = %s
                WHERE buildkite_build_id = %s
                """,
                (number, url, title, build_id),
            )

    def archive_pending_live(self, *, alert_path: AlertPath) -> int:
        with self._connection_factory() as connection:
            result = connection.execute(
                """
                UPDATE alerting_notification_outbox
                SET delivery_mode = 'shadow', lease_expires_at = NULL
                WHERE alert_path = %s
                  AND delivery_mode = 'live'
                  AND status IN ('pending', 'retrying')
                """,
                (alert_path.value,),
            )
        return int(result.rowcount)

    def consolidate_stale_notifications(self, *, now: datetime) -> None:
        stale_before = now - STALE_NOTIFICATION_AGE
        with self._connection_factory() as connection:
            with connection.transaction():
                rows = connection.execute(
                    """
                    WITH stale_fast_ci_outbox AS (
                        SELECT outbox.delivery_id
                        FROM alerting_notification_outbox AS outbox
                        WHERE outbox.status IN ('pending', 'retrying')
                          AND outbox.delivery_mode = 'live'
                          AND outbox.superseded_by IS NULL
                          AND outbox.created_at <= %s
                          AND (
                              outbox.lease_expires_at IS NULL
                              OR outbox.lease_expires_at <= %s
                          )
                          AND outbox.delivery_id LIKE 'fast-ci:%%'
                          AND outbox.delivery_id NOT LIKE 'fast-ci-recovery:%%'
                          AND EXISTS (
                              SELECT 1
                              FROM alerting_fast_failure_notifications AS linked
                              WHERE linked.delivery_id = outbox.delivery_id
                          )
                        ORDER BY outbox.created_at, outbox.delivery_id
                        FOR UPDATE SKIP LOCKED
                    )
                    SELECT stale.delivery_id, event.buildkite_job_id,
                           event.job_name, event.job_url, event.state,
                           event.soft_failed, event.duration_seconds,
                           event.finished_at, event.build_url, event.message,
                           event.commit_sha, event.branch, event.author,
                           event.pr_number, event.pipeline
                    FROM stale_fast_ci_outbox AS stale
                    JOIN alerting_fast_failure_notifications AS linked
                      ON linked.delivery_id = stale.delivery_id
                    JOIN alerting_fast_failure_events AS event
                      ON event.buildkite_job_id = linked.buildkite_job_id
                    ORDER BY event.finished_at, event.buildkite_job_id
                    """,
                    (stale_before, now),
                ).fetchall()
                if not rows:
                    return

                stale_delivery_ids = sorted({row[0] for row in rows})
                events = [
                    FastFailureEvent(
                        job_id=row[1],
                        job_name=row[2],
                        job_url=row[3],
                        state=FastFailureState(row[4]),
                        soft_failed=row[5],
                        duration_seconds=row[6],
                        finished_at=row[7],
                        build_url=row[8],
                        message=row[9],
                        commit_sha=row[10],
                        branch=row[11],
                        author=row[12],
                        pr_number=row[13],
                        pipeline=row[14],
                    )
                    for row in rows
                ]
                summary = recovery_notification(events, stale_delivery_ids)
                self._enqueue(connection, summary.message, next_attempt_at=now)
                _executemany(connection,
                    """
                    INSERT INTO alerting_fast_failure_notifications (
                        buildkite_job_id, delivery_id
                    ) VALUES (%s, %s)
                    ON CONFLICT (buildkite_job_id, delivery_id) DO NOTHING
                    """,
                    [
                        (job_id, summary.message.delivery_id)
                        for job_id in summary.job_ids
                    ],
                )
                connection.execute(
                    """
                    UPDATE alerting_notification_outbox
                    SET superseded_by = %s, lease_expires_at = NULL,
                        last_error = %s
                    WHERE delivery_id = ANY(%s)
                    """,
                    (
                        summary.message.delivery_id,
                        "consolidated into recovery summary "
                        f"{summary.message.delivery_id}",
                        stale_delivery_ids,
                    ),
                )

    def scan_cursor(self) -> datetime | None:
        with self._connection_factory() as connection:
            row = connection.execute(
                """
                SELECT scanned_through
                FROM alerting_fast_ci_scan_cursors
                WHERE cursor_name = 'fast_ci'
                """
            ).fetchone()
        return row[0] if row is not None else None

    def import_legacy_state(
        self,
        *,
        baseline_run: FullCIRun,
        failure_cache: FailureCache,
        reported_build_numbers: tuple[int, ...],
        checkpoint: CheckpointRef,
        fast_ci_jobs: tuple[ImportedFastCIJob, ...],
        now: datetime,
    ) -> None:
        """Atomically reference uploaded legacy state and seed deduplication."""
        cache_payload = _cache_payload(failure_cache)
        with self._connection_factory() as connection:
            with connection.transaction():
                connection.execute(
                    """
                    SELECT pg_advisory_xact_lock(
                        hashtext('alerting_legacy_state_import')
                    )
                    """
                )
                existing = connection.execute(
                    """
                    SELECT buildkite_build_id, failure_cache,
                           reported_build_numbers
                    FROM alerting_full_ci_import_baselines
                    WHERE singleton = true
                    FOR UPDATE
                    """
                ).fetchone()
                if existing is not None:
                    seed_checkpoint = connection.execute(
                        """
                        SELECT s3_uri, sha256, schema_version
                        FROM alerting_analyzer_checkpoints
                        WHERE current_build_id IS NULL
                        ORDER BY checkpoint_id
                        LIMIT 1
                        """
                    ).fetchone()
                    if (
                        existing[0] != baseline_run.build_id
                        or _failure_cache(existing[1]) != failure_cache
                        or tuple(existing[2]) != reported_build_numbers
                        or seed_checkpoint
                        != (
                            checkpoint.s3_uri,
                            checkpoint.sha256,
                            checkpoint.schema_version,
                        )
                    ):
                        raise RuntimeError(
                            "legacy Full CI state was already imported with "
                            "different baseline or checkpoint"
                        )
                else:
                    started = connection.execute(
                        """
                        SELECT EXISTS (
                            SELECT 1 FROM alerting_full_ci_comparisons
                            UNION ALL
                            SELECT 1 FROM alerting_full_ci_analyses
                            UNION ALL
                            SELECT 1 FROM alerting_analyzer_checkpoints
                        )
                        """
                    ).fetchone()
                    if started is not None and started[0]:
                        raise RuntimeError(
                            "legacy Full CI state must be imported before "
                            "comparisons, analyses, or checkpoints exist"
                        )
                    connection.execute(
                        """
                        INSERT INTO alerting_full_ci_runs (
                            buildkite_build_id, build_number, scheduled_at,
                            commit_sha, message, state
                        ) VALUES (%s, %s, %s, %s, %s, %s)
                        ON CONFLICT DO NOTHING
                        RETURNING buildkite_build_id
                        """,
                        (
                            baseline_run.build_id,
                            baseline_run.build_number,
                            baseline_run.scheduled_at,
                            baseline_run.commit_sha,
                            baseline_run.message,
                            baseline_run.state,
                        ),
                    )
                    stored_run = connection.execute(
                        """
                        SELECT build_number, scheduled_at, commit_sha, message, state
                        FROM alerting_full_ci_runs
                        WHERE buildkite_build_id = %s
                        """,
                        (baseline_run.build_id,),
                    ).fetchone()
                    expected_run = (
                        baseline_run.build_number,
                        baseline_run.scheduled_at,
                        baseline_run.commit_sha,
                        baseline_run.message,
                        baseline_run.state,
                    )
                    if stored_run != expected_run:
                        raise RuntimeError(
                            "Buildkite baseline identity conflicts with an existing run"
                        )
                    if baseline_run.jobs:
                        _executemany(connection,
                            """
                            INSERT INTO alerting_full_ci_job_outcomes (
                                buildkite_build_id, job_name, state, soft_failed
                            ) VALUES (%s, %s, %s, %s)
                            ON CONFLICT (buildkite_build_id, job_name) DO NOTHING
                            """,
                            [
                                (
                                    baseline_run.build_id,
                                    job.name,
                                    job.state,
                                    job.soft_failed,
                                )
                                for job in baseline_run.jobs
                            ],
                        )
                    connection.execute(
                        """
                        INSERT INTO alerting_analyzer_checkpoints (
                            current_build_id, s3_uri, sha256,
                            schema_version, created_at
                        ) VALUES (NULL, %s, %s, %s, %s)
                        """,
                        (
                            checkpoint.s3_uri,
                            checkpoint.sha256,
                            checkpoint.schema_version,
                            now,
                        ),
                    )
                    connection.execute(
                        """
                        INSERT INTO alerting_full_ci_import_baselines (
                            buildkite_build_id, failure_cache,
                            reported_build_numbers, imported_at
                        ) VALUES (%s, %s::jsonb, %s, %s)
                        """,
                        (
                            baseline_run.build_id,
                            json.dumps(cache_payload),
                            list(reported_build_numbers),
                            now,
                        ),
                    )
                if fast_ci_jobs:
                    _executemany(connection,
                        """
                        INSERT INTO alerting_fast_ci_imported_deduplication_keys (
                            buildkite_job_id, finished_at, imported_at
                        ) VALUES (%s, %s, %s)
                        ON CONFLICT (buildkite_job_id) DO NOTHING
                        """,
                        [(job.job_id, job.finished_at, now) for job in fast_ci_jobs],
                    )

    def commit_scan(
        self,
        *,
        command: ScheduledCommand,
        observations: list[FastFailureEvent],
        scanned_through: datetime,
        now: datetime,
        batch_factory: BatchFactory,
    ) -> None:
        with self._connection_factory() as connection:
            with connection.transaction():
                ordered = ordered_unique_events(observations)
                imported_job_ids: set[str] = set()
                if ordered:
                    imported_job_ids = {
                        row[0]
                        for row in connection.execute(
                            """
                            SELECT buildkite_job_id
                            FROM alerting_fast_ci_imported_deduplication_keys
                            WHERE buildkite_job_id = ANY(%s)
                            """,
                            ([event.job_id for event in ordered],),
                        ).fetchall()
                    }
                new_events: list[FastFailureEvent] = []
                for event in ordered:
                    if event.job_id in imported_job_ids:
                        continue
                    inserted = connection.execute(
                        """
                        INSERT INTO alerting_fast_failure_events (
                            buildkite_job_id, job_name, job_url, state, soft_failed,
                            duration_seconds, finished_at, build_url, message,
                            commit_sha, branch, author, pr_number, pipeline
                        ) VALUES (
                            %s, %s, %s, %s, %s, %s, %s,
                            %s, %s, %s, %s, %s, %s, %s
                        )
                        ON CONFLICT (buildkite_job_id) DO NOTHING
                        RETURNING buildkite_job_id
                        """,
                        (
                            event.job_id,
                            event.job_name,
                            event.job_url,
                            event.state.value,
                            event.soft_failed,
                            event.duration_seconds,
                            event.finished_at,
                            event.build_url,
                            event.message,
                            event.commit_sha,
                            event.branch,
                            event.author,
                            event.pr_number,
                            event.pipeline,
                        ),
                    ).fetchone()
                    if inserted is not None:
                        new_events.append(event)

                for batch in batch_factory(new_events):
                    self._enqueue(connection, batch.message, next_attempt_at=now)
                    _executemany(connection,
                        """
                        INSERT INTO alerting_fast_failure_notifications (
                            buildkite_job_id, delivery_id
                        ) VALUES (%s, %s)
                        ON CONFLICT (buildkite_job_id, delivery_id) DO NOTHING
                        """,
                        [
                            (job_id, batch.message.delivery_id)
                            for job_id in batch.job_ids
                        ],
                    )

                connection.execute(
                    """
                    INSERT INTO alerting_fast_ci_scan_cursors (
                        cursor_name, scanned_through
                    ) VALUES ('fast_ci', %s)
                    ON CONFLICT (cursor_name) DO UPDATE
                    SET scanned_through = GREATEST(
                        alerting_fast_ci_scan_cursors.scanned_through,
                        EXCLUDED.scanned_through
                    )
                    """,
                    (scanned_through,),
                )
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
                    raise RuntimeError("Fast CI execution was not running at commit")

    def reconciliation_state(self) -> FullCIReconciliationState:
        with self._connection_factory() as connection:
            rows = connection.execute(
                """
                SELECT buildkite_build_id, scheduled_at
                FROM alerting_full_ci_runs
                """
            ).fetchall()
        return FullCIReconciliationState(
            start_time=min((row[1] for row in rows), default=None),
            processed_build_ids=frozenset(row[0] for row in rows),
        )

    def _enqueue_image_build_notice(
        self,
        connection: Any,
        *,
        alert_id: int,
        first_failure_build_number: int,
        first_failure_build_url: str,
        last_failure_build_number: int,
        observation: MainCIJobObservation,
        delivery_mode: DeliveryMode,
        now: datetime,
    ) -> None:
        notice = image_build_notice(
            alert_id=alert_id,
            job_key=observation.job_key,
            job_name=observation.job_name,
            first_failure_build_number=first_failure_build_number,
            first_failure_build_url=first_failure_build_url,
            last_failure_build_number=last_failure_build_number,
            observation=observation,
            delivery_mode=delivery_mode,
        )
        if notice is not None:
            self._enqueue(connection, notice, next_attempt_at=now)

    def main_ci_scan_cursor(self) -> datetime | None:
        with self._connection_factory() as connection:
            row = connection.execute(
                """
                SELECT scanned_through
                FROM alerting_main_ci_scan_cursors
                WHERE cursor_name = 'main_ci'
                """
            ).fetchone()
        return row[0] if row is not None else None

    def commit_main_ci_scan(
        self,
        *,
        command: ScheduledCommand,
        observations: list[MainCIJobObservation],
        scanned_through: datetime,
        now: datetime,
        delivery_mode: DeliveryMode,
    ) -> None:
        with self._connection_factory() as connection:
            with connection.transaction():
                connection.execute(
                    """
                    SELECT pg_advisory_xact_lock(
                        hashtext('alerting_main_ci_reconcile')
                    )
                    """
                )
                for observation in ordered_unique_observations(observations):
                    current = connection.execute(
                        """
                        SELECT latest_build_number, latest_finished_at,
                               latest_job_id
                        FROM alerting_main_ci_job_states
                        WHERE job_key = %s
                        FOR UPDATE
                        """,
                        (observation.job_key,),
                    ).fetchone()
                    if current is not None and (
                        current[0], current[1], current[2]
                    ) >= observation.order:
                        continue

                    # A job keeps its id when a change to how keys are built
                    # (#209, #237) gives it a new key: move its row, or the
                    # unique latest_job_id rejects the insert and the whole
                    # reconcile fails.
                    connection.execute(
                        """
                        DELETE FROM alerting_main_ci_job_states
                        WHERE latest_job_id = %s AND job_key <> %s
                        """,
                        (observation.job_id, observation.job_key),
                    )
                    connection.execute(
                        """
                        INSERT INTO alerting_main_ci_job_states (
                            job_key, job_name, latest_job_id, latest_job_state,
                            latest_finished_at, latest_build_id,
                            latest_build_number, latest_build_url,
                            latest_job_url, latest_commit_sha, updated_at
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                        ON CONFLICT (job_key) DO UPDATE
                        SET job_name = EXCLUDED.job_name,
                            latest_job_id = EXCLUDED.latest_job_id,
                            latest_job_state = EXCLUDED.latest_job_state,
                            latest_finished_at = EXCLUDED.latest_finished_at,
                            latest_build_id = EXCLUDED.latest_build_id,
                            latest_build_number = EXCLUDED.latest_build_number,
                            latest_build_url = EXCLUDED.latest_build_url,
                            latest_job_url = EXCLUDED.latest_job_url,
                            latest_commit_sha = EXCLUDED.latest_commit_sha,
                            updated_at = EXCLUDED.updated_at
                        """,
                        (
                            observation.job_key,
                            observation.job_name,
                            observation.job_id,
                            observation.state,
                            observation.finished_at,
                            observation.build_id,
                            observation.build_number,
                            observation.build_url,
                            observation.job_url,
                            observation.commit_sha,
                            now,
                        ),
                    )

                    if observation.failed:
                        updated = connection.execute(
                            """
                            UPDATE alerting_main_ci_job_alerts
                            SET job_name = %s,
                                last_failed_at = %s,
                                last_failure_job_id = %s,
                                last_failure_state = %s,
                                last_failure_build_id = %s,
                                last_failure_build_number = %s,
                                last_failure_build_url = %s,
                                last_failure_job_url = %s,
                                last_failure_commit_sha = %s,
                                failure_count = failure_count + 1,
                                updated_at = %s
                            WHERE job_key = %s AND status = 'open'
                            RETURNING alert_id, first_failure_build_number,
                                      first_failure_build_url
                            """,
                            (
                                observation.job_name,
                                observation.finished_at,
                                observation.job_id,
                                observation.state,
                                observation.build_id,
                                observation.build_number,
                                observation.build_url,
                                observation.job_url,
                                observation.commit_sha,
                                now,
                                observation.job_key,
                            ),
                        ).fetchone()
                        if updated is not None:
                            self._enqueue_image_build_notice(
                                connection,
                                alert_id=updated[0],
                                first_failure_build_number=updated[1],
                                first_failure_build_url=updated[2],
                                last_failure_build_number=observation.build_number,
                                observation=observation,
                                delivery_mode=delivery_mode,
                                now=now,
                            )
                        else:
                            connection.execute(
                                """
                                INSERT INTO alerting_main_ci_job_alerts (
                                    job_key, job_name, status, opened_at,
                                    first_failure_job_id, first_failure_state,
                                    first_failure_build_id,
                                    first_failure_build_number,
                                    first_failure_build_url,
                                    first_failure_job_url,
                                    first_failure_commit_sha,
                                    last_failed_at, last_failure_job_id,
                                    last_failure_state, last_failure_build_id,
                                    last_failure_build_number,
                                    last_failure_build_url, last_failure_job_url,
                                    last_failure_commit_sha, failure_count,
                                    created_at, updated_at
                                ) VALUES (
                                    %s, %s, 'open', %s, %s, %s, %s, %s, %s,
                                    %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                                    1, %s, %s
                                )
                                """,
                                (
                                    observation.job_key,
                                    observation.job_name,
                                    observation.finished_at,
                                    observation.job_id,
                                    observation.state,
                                    observation.build_id,
                                    observation.build_number,
                                    observation.build_url,
                                    observation.job_url,
                                    observation.commit_sha,
                                    observation.finished_at,
                                    observation.job_id,
                                    observation.state,
                                    observation.build_id,
                                    observation.build_number,
                                    observation.build_url,
                                    observation.job_url,
                                    observation.commit_sha,
                                    now,
                                    now,
                                ),
                            )
                    else:
                        resolved = connection.execute(
                            """
                            UPDATE alerting_main_ci_job_alerts
                            SET status = 'resolved', resolved_at = %s,
                                resolution_job_id = %s,
                                resolution_build_id = %s,
                                resolution_build_number = %s,
                                resolution_build_url = %s,
                                resolution_job_url = %s,
                                resolution_commit_sha = %s,
                                updated_at = %s
                            WHERE job_key = %s AND status = 'open'
                            RETURNING alert_id, first_failure_build_number,
                                      first_failure_build_url,
                                      last_failure_build_number
                            """,
                            (
                                observation.finished_at,
                                observation.job_id,
                                observation.build_id,
                                observation.build_number,
                                observation.build_url,
                                observation.job_url,
                                observation.commit_sha,
                                now,
                                observation.job_key,
                            ),
                        ).fetchone()
                        if resolved is not None:
                            self._enqueue_image_build_notice(
                                connection,
                                alert_id=resolved[0],
                                first_failure_build_number=resolved[1],
                                first_failure_build_url=resolved[2],
                                last_failure_build_number=resolved[3],
                                observation=observation,
                                delivery_mode=delivery_mode,
                                now=now,
                            )

                connection.execute(
                    """
                    INSERT INTO alerting_main_ci_scan_cursors (
                        cursor_name, scanned_through
                    ) VALUES ('main_ci', %s)
                    ON CONFLICT (cursor_name) DO UPDATE
                    SET scanned_through = GREATEST(
                        alerting_main_ci_scan_cursors.scanned_through,
                        EXCLUDED.scanned_through
                    )
                    """,
                    (scanned_through,),
                )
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
                    raise RuntimeError("Main CI execution was not running at commit")

    def open_main_ci_alert_builds(self) -> list[MainCIOpenAlertRef]:
        with self._connection_factory() as connection:
            rows = connection.execute(
                """
                SELECT DISTINCT job_key, last_failure_build_number
                FROM alerting_main_ci_job_alerts
                WHERE status = 'open'
                ORDER BY job_key
                """
            ).fetchall()
        return [
            MainCIOpenAlertRef(job_key=row[0], build_number=int(row[1]))
            for row in rows
        ]

    def latest_finished_main_ci_build(self) -> MainCILatestBuildRef | None:
        with self._connection_factory() as connection:
            row = connection.execute(
                """
                SELECT latest_build_number
                FROM alerting_main_ci_job_states
                ORDER BY latest_build_number DESC
                LIMIT 1
                """
            ).fetchone()
        if row is None:
            return None
        return MainCILatestBuildRef(build_number=int(row[0]))

    def infra_thresholds(self) -> list[InfraThreshold]:
        with self._connection_factory() as connection:
            rows = connection.execute(
                """
                SELECT alert_type, threshold_value, threshold_unit,
                       consecutive_scans, enabled
                FROM alert_thresholds
                """
            ).fetchall()
        return [
            InfraThreshold(
                alert_type=str(row[0]),
                threshold_value=float(row[1]),
                threshold_unit=str(row[2]),
                consecutive_scans=int(row[3]),
                enabled=bool(row[4]),
            )
            for row in rows
        ]

    def latest_reports(self) -> list[HostReport]:
        """Newest gpu or host rollup receipt per hostname.

        Reads the five-minute rollups, not the raw snapshots: reporters
        write both in one transaction, and a DISTINCT ON over
        gpu_snapshots (10M+ rows) intermittently blows the statement
        timeout when the database is under load. Both sides are bounded
        at twice the 7-day retirement age: older last-reports belong to
        hosts that have already retired.

        The gpu rollup has no per-sample timestamp, so its last report
        is the bucket start — up to five minutes earlier than the true
        last sample. Detection granularity is already the five-minute
        scan cadence, and the bias is toward alerting slightly early on
        a host that has actually gone silent. The host side keeps its
        exact per-sample timestamp, but finds it by aggregating only the
        index-covered bucket column and joining the newest bucket back
        by primary key: aggregating the per-sample column itself forced
        a heap fetch of every rollup row in the window and
        intermittently blew the statement timeout when the database's
        disk was under load.
        """
        with self._connection_factory() as connection:
            rows = connection.execute(
                """
                WITH gpu AS (
                    SELECT hostname, max(time_bucket) AS reported_at
                    FROM gpu_history_5m
                    WHERE time_bucket >= now() - interval '14 days'
                    GROUP BY hostname
                ),
                host AS (
                    -- Newest bucket per host, index-only, then the exact
                    -- per-sample timestamp from that one row by primary
                    -- key (see the docstring). The window bound on the join
                    -- keeps even a mis-estimated plan inside the window.
                    SELECT h.hostname, h.latest_reported_at AS reported_at
                    FROM (
                        SELECT hostname, max(time_bucket) AS time_bucket
                        FROM host_history_5m
                        WHERE time_bucket >= now() - interval '14 days'
                        GROUP BY hostname
                    ) newest
                    JOIN host_history_5m h USING (time_bucket, hostname)
                    WHERE h.time_bucket >= now() - interval '14 days'
                )
                SELECT COALESCE(gpu.hostname, host.hostname),
                       GREATEST(gpu.reported_at, host.reported_at)
                FROM gpu
                FULL OUTER JOIN host ON host.hostname = gpu.hostname
                """
            ).fetchall()
        return [HostReport(hostname=row[0], reported_at=row[1]) for row in rows]

    def recent_gpu_hosts(self, *, since: datetime) -> frozenset[str]:
        # The 5-minute rollup, not gpu_snapshots: the reporter writes both in
        # one transaction, so they name the same hosts, but distinct over 7
        # days of 30-second per-GPU rows read from disk and timed out first
        # whenever the database's disk was saturated.
        with self._connection_factory() as connection:
            rows = connection.execute(
                """
                SELECT DISTINCT hostname
                FROM gpu_history_5m
                WHERE time_bucket >= %s
                """,
                (since,),
            ).fetchall()
        return frozenset(str(row[0]) for row in rows)

    def disk_mounts(self) -> list[DiskMountObservation]:
        """Every mount from each host's latest host_snapshots disk detail.

        Loose index scan over idx_host_snapshots_host: one index descent per
        hostname instead of a DISTINCT ON plan whose plain index scan heap-
        fetches every row of the table (wide disks jsonb included), which
        intermittently exceeds the two-minute statement timeout.
        """
        with self._connection_factory() as connection:
            rows = connection.execute(
                """
                WITH RECURSIVE latest AS (
                    (
                        SELECT hostname, disks, reported_at
                        FROM host_snapshots
                        ORDER BY hostname, reported_at DESC
                        LIMIT 1
                    )
                    UNION ALL
                    SELECT following.hostname, following.disks,
                           following.reported_at
                    FROM latest
                    CROSS JOIN LATERAL (
                        SELECT s.hostname, s.disks, s.reported_at
                        FROM host_snapshots s
                        WHERE s.hostname > latest.hostname
                        ORDER BY s.hostname, s.reported_at DESC
                        LIMIT 1
                    ) following
                )
                SELECT latest.hostname,
                       mount->>'mount_point',
                       mount->>'device',
                       mount->>'fstype',
                       mount->>'role',
                       (mount->>'used_bytes')::bigint,
                       (mount->>'total_bytes')::bigint,
                       mount->>'error',
                       latest.reported_at
                FROM latest,
                LATERAL jsonb_array_elements(latest.disks) AS mount
                WHERE latest.disks IS NOT NULL
                """
            ).fetchall()
        return [
            DiskMountObservation(
                hostname=str(row[0]),
                mount_point=str(row[1] or ""),
                device=str(row[2] or ""),
                fstype=str(row[3] or ""),
                role=str(row[4] or ""),
                used_bytes=int(row[5] or 0),
                total_bytes=int(row[6] or 0),
                error=str(row[7]) if row[7] is not None else None,
                reported_at=row[8],
            )
            for row in rows
        ]

    def gpu_temperatures(self) -> list[GpuTemperatureObservation]:
        with self._connection_factory() as connection:
            rows = connection.execute(
                """
                SELECT DISTINCT ON (hostname, gpu_index)
                       hostname, gpu_index, temperature_c, reported_at
                FROM gpu_snapshots
                -- Stale readings must not sustain temperature breaches (a
                -- silent host is the unreporting alert's job). The bound is
                -- 15 minutes, as in gpu_counts: two days was ~1M rows sorted
                -- on disk every scan and blew the statement timeout under
                -- load.
                WHERE temperature_c IS NOT NULL
                  AND reported_at >= now() - interval '15 minutes'
                ORDER BY hostname, gpu_index, reported_at DESC
                """
            ).fetchall()
        return [
            GpuTemperatureObservation(
                hostname=str(row[0]),
                gpu_index=int(row[1]),
                temperature_c=float(row[2]),
                reported_at=row[3],
            )
            for row in rows
        ]

    def gpu_dead_memory(self) -> list[GpuDeadMemoryObservation]:
        with self._connection_factory() as connection:
            rows = connection.execute(
                """
                SELECT DISTINCT ON (hostname, gpu_index)
                       hostname, gpu_index, dead_proc_mem_mb, reported_at
                FROM gpu_snapshots
                -- Stale readings must not sustain breaches (a silent host is
                -- the unreporting alert's job). 15 minutes for the same
                -- reason as gpu_temperatures.
                WHERE dead_proc_mem_mb IS NOT NULL
                  AND reported_at >= now() - interval '15 minutes'
                ORDER BY hostname, gpu_index, reported_at DESC
                """
            ).fetchall()
        return [
            GpuDeadMemoryObservation(
                hostname=str(row[0]),
                gpu_index=int(row[1]),
                dead_proc_mem_mb=float(row[2]),
                reported_at=row[3],
            )
            for row in rows
        ]

    def gpu_counts(self) -> list[GpuCountObservation]:
        with self._connection_factory() as connection:
            rows = connection.execute(
                """
                SELECT hostname, count(DISTINCT gpu_index) AS observed_gpus,
                       max(reported_at) AS reported_at
                FROM gpu_snapshots
                -- A GPU that falls off the bus stops appearing here at all,
                -- so only fresh rows may be counted: a stale reading would
                -- keep a dead GPU in the tally forever. The narrow window
                -- also keeps the scan off 8M+ rows of history (see the
                -- statement-timeout incident) and drops silent hosts out
                -- entirely, which is the unreporting alert's job, not this
                -- one.
                WHERE reported_at >= now() - interval '15 minutes'
                GROUP BY hostname
                """
            ).fetchall()
        return [
            GpuCountObservation(
                hostname=str(row[0]),
                observed_gpus=int(row[1]),
                reported_at=row[2],
            )
            for row in rows
        ]

    def gpu_faults(self) -> list[GpuFaultObservation]:
        with self._connection_factory() as connection:
            rows = connection.execute(
                """
                SELECT DISTINCT ON (hostname, gpu_index)
                       hostname, gpu_index, recovery_action,
                       remapped_rows_failure, reported_at
                FROM gpu_snapshots
                -- Only a fresh reading can trip a rule (READING_MAX_AGE);
                -- the bound keeps the scan on the newest rows, as in
                -- gpu_counts.
                WHERE reported_at >= now() - interval '10 minutes'
                ORDER BY hostname, gpu_index, reported_at DESC
                """
            ).fetchall()
        return [
            GpuFaultObservation(
                hostname=str(row[0]),
                gpu_index=int(row[1]),
                recovery_action=str(row[2]) if row[2] is not None else None,
                remapped_rows_failure=bool(row[3]) if row[3] is not None else None,
                reported_at=row[4],
            )
            for row in rows
        ]

    def host_faults(self) -> list[HostFaultObservation]:
        with self._connection_factory() as connection:
            rows = connection.execute(
                """
                WITH latest AS (
                    SELECT DISTINCT ON (hostname)
                           hostname, gpu_query_hung, network_probes,
                           root_owned_slots, reported_at, docker_ok,
                           docker_error, fabric_ok, fabric_error,
                           -- Only the k8s reporter sends node_conditions.
                           -- Ready=Unknown arrives as ready=null and is not serving.
                           CASE
                             WHEN node_conditions IS NULL THEN NULL
                             ELSE COALESCE((node_conditions->>'ready')::boolean, false)
                               AND NOT COALESCE((node_conditions->>'unschedulable')::boolean, false)
                           END AS serving
                    FROM host_snapshots
                    -- Bounded for the same reason as gpu_faults.
                    WHERE reported_at >= now() - interval '10 minutes'
                    ORDER BY hostname, reported_at DESC
                ),
                -- GPUs whose power reading changed within DCGM_LIVE_WINDOW.
                live AS (
                    SELECT hostname, count(*) AS live_gpus
                    FROM (
                        SELECT hostname, gpu_index
                        FROM gpu_snapshots
                        WHERE reported_at >= now() - %s
                        GROUP BY hostname, gpu_index
                        HAVING count(DISTINCT power_draw_w) > 1
                    ) changing
                    GROUP BY hostname
                ),
                -- The newest answered GPU query within HANG_UNBROKEN of a
                -- fresh reading.
                answered AS (
                    SELECT hostname, max(reported_at) AS last_answered_at
                    FROM host_snapshots
                    WHERE reported_at >= now() - %s
                      AND gpu_query_hung IS FALSE
                    GROUP BY hostname
                )
                SELECT latest.*, live.live_gpus, answered.last_answered_at
                FROM latest
                LEFT JOIN live USING (hostname)
                LEFT JOIN answered USING (hostname)
                ORDER BY latest.hostname
                """,
                (DCGM_LIVE_WINDOW, HANG_UNBROKEN + READING_MAX_AGE),
            ).fetchall()
        return [
            HostFaultObservation(
                hostname=str(row[0]),
                gpu_query_hung=bool(row[1]) if row[1] is not None else None,
                network_probes=list(row[2]) if row[2] is not None else None,
                root_owned_slots=(
                    [str(slot) for slot in row[3]] if row[3] is not None else None
                ),
                reported_at=row[4],
                docker_ok=bool(row[5]) if row[5] is not None else None,
                docker_error=str(row[6]) if row[6] is not None else None,
                fabric_ok=bool(row[7]) if row[7] is not None else None,
                fabric_error=str(row[8]) if row[8] is not None else None,
                serving=bool(row[9]) if row[9] is not None else None,
                live_gpus=int(row[10]) if row[10] is not None else None,
                last_answered_at=row[11],
            )
            for row in rows
        ]

    def xid_events(
        self, *, hostnames: Iterable[str], since: datetime
    ) -> list[XidEvent]:
        with self._connection_factory() as connection:
            rows = connection.execute(
                """
                SELECT hostname, bus_id, xid, at
                FROM gpu_xid_events
                -- idx_gpu_xid_events_host_at: one range per pilot host.
                WHERE hostname = ANY(%s) AND at >= %s AND xid = ANY(%s)
                ORDER BY hostname, at
                """,
                (list(hostnames), since, sorted(TRIGGER_XIDS)),
            ).fetchall()
        return [
            XidEvent(
                hostname=str(row[0]), bus_id=str(row[1]), xid=int(row[2]), at=row[3]
            )
            for row in rows
        ]

    def agents_polled_at(self) -> datetime | None:
        with self._connection_factory() as connection:
            # One descent of idx_buildkite_agent_snapshots_polled.
            row = connection.execute(
                "SELECT max(polled_at) FROM buildkite_agent_snapshots"
            ).fetchone()
        return row[0] if row else None

    def agent_queues(self) -> list[tuple[str, str]]:
        with self._connection_factory() as connection:
            rows = connection.execute(
                """
                SELECT DISTINCT hostname, queue
                FROM buildkite_agent_snapshots, unnest(queues) AS queue
                -- The dashboard's poll-metrics cron samples connected agents
                -- every five minutes; three polls ride out one failure.
                WHERE polled_at >= now() - interval '15 minutes'
                  AND hostname IS NOT NULL
                """
            ).fetchall()
        return [(str(row[0]), str(row[1])) for row in rows]

    def episodes_since(self, since: datetime) -> list[InfraAlertEpisode]:
        with self._connection_factory() as connection:
            rows = connection.execute(
                """
                SELECT alert_id, alert_type, subject_key, opened_at,
                       resolved_at, details
                FROM alerting_infra_alerts
                WHERE alert_type IN ('quarantine', 'gpu_count', 'unreporting')
                  AND (status = 'open' OR opened_at >= %s OR resolved_at >= %s)
                """,
                (since, since),
            ).fetchall()
        return [
            InfraAlertEpisode(
                alert_id=int(row[0]),
                alert_type=row[1],
                subject_key=row[2],
                opened_at=row[3],
                resolved_at=row[4],
                details=dict(row[5]),
            )
            for row in rows
        ]

    def expected_gpu_exceptions(self) -> dict[str, int]:
        with self._connection_factory() as connection:
            rows = connection.execute(
                "SELECT host, expected_gpus FROM alerting_expected_gpu_exceptions"
            ).fetchall()
        return {str(row[0]).lower(): int(row[1]) for row in rows}

    def scrape_buckets(self, since: datetime) -> ScrapeBuckets:
        from alerting.daily_summary import ScrapeBuckets

        with self._connection_factory() as connection:
            # gpu_history_5m, not gpu_snapshots: one row per host per bucket.
            # One two-day scan per host: its buckets in the window, and
            # whether it has a bucket in the day before the window (eligible
            # = expected from the window's start if it reports in the window).
            rows = connection.execute(
                """
                SELECT hostname,
                       array_agg(DISTINCT time_bucket) FILTER (WHERE time_bucket >= %s),
                       bool_or(time_bucket < %s)
                FROM gpu_history_5m
                WHERE time_bucket >= %s
                GROUP BY hostname
                """,
                (since, since, since - timedelta(days=1)),
            ).fetchall()
        by_host: dict[str, set[datetime]] = {}
        eligible: set[str] = set()
        # Grouped by hostname as stored: the same host under different
        # casings merges its buckets, and is eligible if any casing is.
        for hostname, buckets, is_eligible in rows:
            host = str(hostname).lower()
            if buckets:
                by_host.setdefault(host, set()).update(buckets)
            if is_eligible:
                eligible.add(host)
        return ScrapeBuckets(
            by_host={host: frozenset(buckets) for host, buckets in by_host.items()},
            eligible=frozenset(eligible),
        )

    def last_agent_queues(
        self, hostnames: Iterable[str], *, since: datetime | None = None
    ) -> list[tuple[str, str]]:
        # One probe per host of idx_buildkite_agent_snapshots_short_host
        # (short lower-case name, polled_at DESC): an agent matches its host
        # however Buildkite stored the name (any case, with or without any
        # domain), and the cost is the host count, not the table, which holds
        # a hostname per CI pod agent. An IPv4 name has no short form to match.
        names = sorted({normalize_hostname(host) for host in hostnames})
        with self._connection_factory() as connection:
            rows = connection.execute(
                """
                SELECT newest.hostname, queue
                FROM unnest(%s::text[]) AS c(name)
                CROSS JOIN LATERAL (
                    SELECT hostname, queues FROM buildkite_agent_snapshots
                    WHERE split_part(lower(hostname), '.', 1) = c.name
                      -- In the index condition, so a host whose agents left
                      -- before `since` costs one index descent, not a walk
                      -- through its history.
                      AND polled_at >= coalesce(%s::timestamptz, '-infinity')
                    ORDER BY polled_at DESC LIMIT 1
                ) newest,
                unnest(newest.queues) AS queue
                """,
                (names, since),
            ).fetchall()
        return [(str(row[0]), str(row[1])) for row in rows]

    def allocatable_gpus(self) -> dict[str, tuple[int, int]]:
        with self._connection_factory() as connection:
            rows = connection.execute(
                """
                SELECT DISTINCT ON (hostname)
                       hostname, allocatable_gpus, capacity_gpus
                FROM host_snapshots
                -- Fresh readings only, as in host_faults; H200 hosts leave
                -- both columns NULL.
                WHERE reported_at >= now() - interval '10 minutes'
                  AND allocatable_gpus IS NOT NULL
                  AND capacity_gpus IS NOT NULL
                ORDER BY hostname, reported_at DESC
                """
            ).fetchall()
        return {str(row[0]).lower(): (int(row[1]), int(row[2])) for row in rows}

    def cordoned_hosts(self) -> dict[str, datetime]:
        with self._connection_factory() as connection:
            rows = connection.execute(
                """
                SELECT latest.hostname, COALESCE(
                    -- The cordon started in the first five-minute bucket
                    -- after the node was last seen schedulable.
                    (
                        SELECT min(h.time_bucket) FROM host_history_5m h
                        WHERE h.hostname = lower(latest.hostname)
                          AND h.time_bucket > COALESCE(
                              (
                                  SELECT max(u.time_bucket) FROM host_history_5m u
                                  WHERE u.hostname = lower(latest.hostname)
                                    AND (u.node_conditions->>'unschedulable')::boolean IS FALSE
                              ),
                              '-infinity'
                          )
                    ),
                    latest.reported_at
                )
                FROM (
                    SELECT DISTINCT ON (hostname)
                           hostname, reported_at, node_conditions
                    FROM host_snapshots
                    -- Only the k8s reporter sends node_conditions.
                    WHERE reported_at >= now() - interval '10 minutes'
                      AND node_conditions IS NOT NULL
                    ORDER BY hostname, reported_at DESC
                ) latest
                WHERE (latest.node_conditions->>'unschedulable')::boolean
                """
            ).fetchall()
        return {str(row[0]).lower(): row[1] for row in rows}

    def infra_state(self) -> InfraStateSnapshot:
        with self._connection_factory() as connection:
            state_rows = connection.execute(
                """
                SELECT alert_type, subject_key, consecutive_breaches,
                       last_reported_at, retired_at, details
                FROM alerting_infra_host_states
                """
            ).fetchall()
            episode_rows = connection.execute(
                """
                SELECT alert_id, alert_type, subject_key, opened_at, details
                FROM alerting_infra_alerts
                WHERE status = 'open'
                """
            ).fetchall()
        return InfraStateSnapshot(
            states=tuple(
                InfraSubjectState(
                    alert_type=row[0],
                    subject_key=row[1],
                    consecutive_breaches=int(row[2]),
                    last_reported_at=row[3],
                    retired_at=row[4],
                    details=dict(row[5]),
                )
                for row in state_rows
            ),
            open_episodes=tuple(
                InfraAlertEpisode(
                    alert_id=int(row[0]),
                    alert_type=row[1],
                    subject_key=row[2],
                    opened_at=row[3],
                    details=dict(row[4]),
                )
                for row in episode_rows
            ),
        )

    def commit_infra_scan(
        self,
        *,
        command: ScheduledCommand,
        plan: InfraScanPlan,
        now: datetime,
        notification_factory: InfraNotificationFactory,
    ) -> None:
        with self._connection_factory() as connection:
            with connection.transaction():
                connection.execute(
                    """
                    SELECT pg_advisory_xact_lock(
                        hashtext('alerting_infra_scan')
                    )
                    """
                )
                for state in plan.states:
                    connection.execute(
                        """
                        INSERT INTO alerting_infra_host_states (
                            alert_type, subject_key, consecutive_breaches,
                            last_reported_at, retired_at, details, updated_at
                        ) VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s)
                        ON CONFLICT (alert_type, subject_key) DO UPDATE
                        SET consecutive_breaches = EXCLUDED.consecutive_breaches,
                            last_reported_at = EXCLUDED.last_reported_at,
                            retired_at = EXCLUDED.retired_at,
                            details = EXCLUDED.details,
                            updated_at = EXCLUDED.updated_at
                        """,
                        (
                            state.alert_type,
                            state.subject_key,
                            state.consecutive_breaches,
                            state.last_reported_at,
                            state.retired_at,
                            json.dumps(state.details),
                            now,
                        ),
                    )
                opened: list[InfraAlertEpisode] = []
                for episode in plan.opened:
                    inserted = connection.execute(
                        """
                        INSERT INTO alerting_infra_alerts (
                            alert_type, subject_key, status, opened_at,
                            details, created_at, updated_at
                        ) VALUES (%s, %s, 'open', %s, %s::jsonb, %s, %s)
                        ON CONFLICT (alert_type, subject_key)
                        WHERE status = 'open' DO NOTHING
                        """,
                        (
                            episode.alert_type,
                            episode.subject_key,
                            episode.opened_at,
                            json.dumps(episode.details),
                            now,
                            now,
                        ),
                    )
                    if inserted.rowcount == 1:
                        opened.append(episode)
                resolved: list[InfraAlertEpisode] = []
                for episode in plan.resolved:
                    updated = connection.execute(
                        """
                        UPDATE alerting_infra_alerts
                        SET status = 'resolved', resolved_at = %s,
                            details = %s::jsonb, updated_at = %s
                        WHERE alert_type = %s AND subject_key = %s
                          AND status = 'open'
                        """,
                        (
                            episode.resolved_at,
                            json.dumps(episode.details),
                            now,
                            episode.alert_type,
                            episode.subject_key,
                        ),
                    )
                    if updated.rowcount == 1:
                        resolved.append(episode)
                # The dashboard writes these rows too (operator resolve,
                # actuator reports), so a stage change merges only its own
                # keys and applies only if the stage is still the one read.
                changed: list[QuarantineStageChange] = []
                for change in plan.stage_changes:
                    episode = change.episode
                    guard = (
                        " AND (details->>'host_locked_alert_id')"
                        " IS DISTINCT FROM alert_id::text"
                        if change.patch.get("host_marker_unconfirmed")
                        else ""
                    )
                    updated = connection.execute(
                        f"""
                        UPDATE alerting_infra_alerts
                        SET status = %s, resolved_at = %s,
                            details = details || %s::jsonb, updated_at = %s
                        WHERE alert_type = %s AND subject_key = %s
                          AND status = 'open' AND details->>'stage' = %s{guard}
                        """,
                        (
                            episode.status,
                            episode.resolved_at,
                            json.dumps(change.patch),
                            now,
                            episode.alert_type,
                            episode.subject_key,
                            change.from_stage,
                        ),
                    )
                    if updated.rowcount == 1:
                        changed.append(change)
                applied = InfraScanPlan(
                    states=plan.states,
                    opened=tuple(opened),
                    resolved=tuple(resolved),
                    stage_changes=tuple(changed),
                )
                for message in notification_factory(applied):
                    self._enqueue(connection, message, next_attempt_at=now)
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
                    raise RuntimeError("Infra execution was not running at commit")

    # Rows past this age are pruned in the scan transaction: the page shows
    # 14 days and the conditions read at most 24 hours of decisions.
    _SELECTOR_RETENTION = timedelta(days=30)

    def selector_health_state(
        self, *, runs_since: datetime, decisions_since: datetime
    ) -> SelectorHealthState:
        with self._connection_factory() as connection:
            run_rows = connection.execute(
                """
                SELECT build_number, kind, created_at, commit_sha, build_state,
                       settled
                FROM alerting_selector_full_runs
                WHERE created_at >= %s
                ORDER BY created_at, build_number
                """,
                (runs_since,),
            ).fetchall()
            component_rows = connection.execute(
                """
                SELECT c.build_number, c.component, c.status, c.job_state,
                       c.soft_failed, c.exit_status, c.expected_jobs,
                       c.delivered_jobs, c.row_count, c.verdict, c.published,
                       c.published_commit, c.source, c.usable_rows,
                       c.rows_not_passed, c.rows_trace_incomplete,
                       c.rows_dropped, c.rows_incomplete, c.map_objects,
                       c.map_device_objects, c.map_symbols, c.map_sources,
                       c.collected, c.rows_degraded
                FROM alerting_selector_run_components c
                JOIN alerting_selector_full_runs r USING (build_number)
                WHERE r.created_at >= %s
                ORDER BY c.build_number, c.component
                """,
                (runs_since,),
            ).fetchall()
            decision_rows = connection.execute(
                """
                SELECT build_number, created_at, branch, outcome, pull_request,
                       reason, seconds, fnrec_build, kernrec_build,
                       ci_infra_commit, kernrec_rocm_build, kernel_backends
                FROM alerting_selector_decisions
                WHERE created_at >= %s
                """,
                (decisions_since,),
            ).fetchall()
            episode_rows = connection.execute(
                """
                SELECT alert_id, condition, subject_key, opened_at, details
                FROM alerting_selector_alerts
                WHERE status = 'open'
                """
            ).fetchall()
        components: dict[int, list[RunComponent]] = {}
        for row in component_rows:
            components.setdefault(int(row[0]), []).append(
                RunComponent(
                    component=row[1],
                    status=row[2],
                    job_state=row[3],
                    soft_failed=bool(row[4]),
                    exit_status=row[5],
                    expected_jobs=row[6],
                    delivered_jobs=row[7],
                    rows=row[8],
                    verdict=row[9],
                    published=bool(row[10]),
                    published_commit=row[11],
                    source=row[12],
                    usable_rows=row[13],
                    rows_not_passed=row[14],
                    rows_trace_incomplete=row[15],
                    rows_dropped=row[16],
                    rows_incomplete=row[17],
                    map_objects=row[18],
                    map_device_objects=row[19],
                    map_symbols=row[20],
                    map_sources=row[21],
                    collected=bool(row[22]),
                    rows_degraded=row[23],
                )
            )
        return SelectorHealthState(
            runs=tuple(
                FullRunRecord(
                    build_number=int(row[0]),
                    kind=row[1],
                    created_at=row[2],
                    commit_sha=row[3],
                    build_state=row[4],
                    settled=bool(row[5]),
                    components=tuple(components.get(int(row[0]), [])),
                )
                for row in run_rows
            ),
            decisions=tuple(
                SelectorDecision(
                    build_number=int(row[0]),
                    created_at=row[1],
                    branch=row[2],
                    outcome=row[3],
                    pull_request=row[4],
                    reason=row[5],
                    seconds=row[6],
                    fnrec_build=row[7],
                    kernrec_build=row[8],
                    ci_infra_commit=row[9],
                    kernrec_rocm_build=row[10],
                    kernel_backends=tuple(row[11] or ()),
                )
                for row in decision_rows
            ),
            open_episodes=tuple(
                SelectorAlertEpisode(
                    alert_id=int(row[0]),
                    condition=row[1],
                    subject_key=row[2],
                    opened_at=row[3],
                    details=dict(row[4]),
                )
                for row in episode_rows
            ),
        )

    def commit_selector_health(
        self,
        *,
        command: ScheduledCommand,
        plan: SelectorHealthPlan,
        now: datetime,
        notification_factory: SelectorNotificationFactory,
    ) -> None:
        with self._connection_factory() as connection:
            with connection.transaction():
                # The twice-daily and hourly scans share these rows.
                connection.execute(
                    "SELECT pg_advisory_xact_lock(hashtext('alerting_selector_health'))"
                )
                for run in plan.runs:
                    connection.execute(
                        """
                        INSERT INTO alerting_selector_full_runs (
                            build_number, kind, created_at, commit_sha,
                            build_state, settled, updated_at
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s)
                        ON CONFLICT (build_number) DO UPDATE
                        SET build_state = EXCLUDED.build_state,
                            settled = EXCLUDED.settled,
                            updated_at = EXCLUDED.updated_at
                        """,
                        (
                            run.build_number,
                            run.kind,
                            run.created_at,
                            run.commit_sha,
                            run.build_state,
                            run.settled,
                            now,
                        ),
                    )
                    for item in run.components:
                        connection.execute(
                            """
                            INSERT INTO alerting_selector_run_components (
                                build_number, component, status, job_state,
                                soft_failed, exit_status, expected_jobs,
                                delivered_jobs, row_count, verdict, published,
                                published_commit, source, usable_rows,
                                rows_not_passed, rows_trace_incomplete,
                                rows_dropped, rows_incomplete, map_objects,
                                map_device_objects, map_symbols, map_sources,
                                collected, rows_degraded
                            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                                      %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                                      %s, %s, %s, %s)
                            ON CONFLICT (build_number, component) DO UPDATE
                            SET status = EXCLUDED.status,
                                job_state = EXCLUDED.job_state,
                                soft_failed = EXCLUDED.soft_failed,
                                exit_status = EXCLUDED.exit_status,
                                expected_jobs = EXCLUDED.expected_jobs,
                                delivered_jobs = EXCLUDED.delivered_jobs,
                                row_count = EXCLUDED.row_count,
                                verdict = EXCLUDED.verdict,
                                published = EXCLUDED.published,
                                published_commit = EXCLUDED.published_commit,
                                source = EXCLUDED.source,
                                usable_rows = EXCLUDED.usable_rows,
                                rows_not_passed = EXCLUDED.rows_not_passed,
                                rows_trace_incomplete =
                                    EXCLUDED.rows_trace_incomplete,
                                rows_dropped = EXCLUDED.rows_dropped,
                                rows_incomplete = EXCLUDED.rows_incomplete,
                                map_objects = EXCLUDED.map_objects,
                                map_device_objects = EXCLUDED.map_device_objects,
                                map_symbols = EXCLUDED.map_symbols,
                                map_sources = EXCLUDED.map_sources,
                                collected = EXCLUDED.collected,
                                rows_degraded = EXCLUDED.rows_degraded
                            """,
                            (
                                run.build_number,
                                item.component,
                                item.status,
                                item.job_state,
                                item.soft_failed,
                                item.exit_status,
                                item.expected_jobs,
                                item.delivered_jobs,
                                item.rows,
                                item.verdict,
                                item.published,
                                item.published_commit,
                                item.source,
                                item.usable_rows,
                                item.rows_not_passed,
                                item.rows_trace_incomplete,
                                item.rows_dropped,
                                item.rows_incomplete,
                                item.map_objects,
                                item.map_device_objects,
                                item.map_symbols,
                                item.map_sources,
                                item.collected,
                                item.rows_degraded,
                            ),
                        )
                for decision in plan.decisions:
                    connection.execute(
                        """
                        INSERT INTO alerting_selector_decisions (
                            build_number, created_at, branch, pull_request,
                            outcome, reason, seconds, fnrec_build,
                            kernrec_build, ci_infra_commit, observed_at,
                            kernrec_rocm_build, kernel_backends
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                                  %s, %s)
                        ON CONFLICT (build_number) DO NOTHING
                        """,
                        (
                            decision.build_number,
                            decision.created_at,
                            decision.branch,
                            decision.pull_request,
                            decision.outcome,
                            decision.reason,
                            decision.seconds,
                            decision.fnrec_build,
                            decision.kernrec_build,
                            decision.ci_infra_commit,
                            now,
                            decision.kernrec_rocm_build,
                            list(decision.kernel_backends),
                        ),
                    )
                cutoff = now - self._SELECTOR_RETENTION
                connection.execute(
                    "DELETE FROM alerting_selector_decisions WHERE created_at < %s",
                    (cutoff,),
                )
                connection.execute(
                    "DELETE FROM alerting_selector_full_runs WHERE created_at < %s",
                    (cutoff,),
                )
                opened: list[SelectorAlertEpisode] = []
                for episode in plan.opened:
                    inserted = connection.execute(
                        """
                        INSERT INTO alerting_selector_alerts (
                            condition, subject_key, status, opened_at,
                            details, created_at, updated_at
                        ) VALUES (%s, %s, 'open', %s, %s::jsonb, %s, %s)
                        ON CONFLICT (condition, subject_key)
                        WHERE status = 'open' DO NOTHING
                        """,
                        (
                            episode.condition,
                            episode.subject_key,
                            episode.opened_at,
                            json.dumps(episode.details),
                            now,
                            now,
                        ),
                    )
                    if inserted.rowcount == 1:
                        opened.append(episode)
                resolved: list[SelectorAlertEpisode] = []
                for episode in plan.resolved:
                    updated = connection.execute(
                        """
                        UPDATE alerting_selector_alerts
                        SET status = 'resolved', resolved_at = %s,
                            updated_at = %s
                        WHERE condition = %s AND subject_key = %s
                          AND status = 'open'
                        """,
                        (
                            episode.resolved_at,
                            now,
                            episode.condition,
                            episode.subject_key,
                        ),
                    )
                    if updated.rowcount == 1:
                        resolved.append(episode)
                applied = SelectorHealthPlan(
                    runs=plan.runs,
                    decisions=plan.decisions,
                    opened=tuple(opened),
                    resolved=tuple(resolved),
                )
                for message in notification_factory(applied):
                    self._enqueue(connection, message, next_attempt_at=now)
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
                    raise RuntimeError(
                        "Selector health execution was not running at commit"
                    )

    def pending_main_ci_analyses(self, *, limit: int) -> list[MainCIAnalysisTarget]:
        with self._connection_factory() as connection:
            rows = connection.execute(
                """
                SELECT a.alert_id, a.job_key, a.job_name, a.opened_at,
                       a.last_failed_at, a.failure_count, a.last_failure_job_id,
                       a.last_failure_build_number, a.last_failure_build_url,
                       a.last_failure_job_url, a.last_failure_commit_sha
                FROM alerting_main_ci_job_alerts AS a
                LEFT JOIN alerting_main_ci_job_analysis AS an
                    ON an.alert_id = a.alert_id
                WHERE a.status = 'open'
                  AND (an.alert_id IS NULL
                       OR an.analyzed_failure_job_id <> a.last_failure_job_id)
                ORDER BY a.last_failed_at DESC, a.alert_id DESC
                LIMIT %s
                """,
                (limit,),
            ).fetchall()
        return [
            MainCIAnalysisTarget(
                alert_id=int(row[0]),
                job_key=row[1],
                job_name=row[2],
                opened_at=row[3],
                last_failed_at=row[4],
                failure_count=int(row[5]),
                failure_job_id=row[6],
                failure_build_number=int(row[7]),
                failure_build_url=row[8],
                failure_job_url=row[9],
                failure_commit_sha=row[10],
            )
            for row in rows
        ]

    def commit_main_ci_analysis(
        self, *, analysis: MainCIJobAnalysis, now: datetime
    ) -> None:
        with self._connection_factory() as connection:
            with connection.transaction():
                current = connection.execute(
                    """
                    SELECT last_failure_job_id
                    FROM alerting_main_ci_job_alerts
                    WHERE alert_id = %s
                    FOR UPDATE
                    """,
                    (analysis.alert_id,),
                ).fetchone()
                # The reconcile slice may have observed a newer failure while
                # this analysis ran; a diagnosis of an old job must not win.
                if current is None or current[0] != analysis.analyzed_failure_job_id:
                    return
                connection.execute(
                    """
                    INSERT INTO alerting_main_ci_job_analysis (
                        alert_id, analyzed_failure_job_id, classification,
                        confidence, summary, evidence_urls, recommended_action,
                        suspected_fix_prs, model_version, analyzed_at, updated_at
                    ) VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s, %s::jsonb, %s, %s, %s)
                    ON CONFLICT (alert_id) DO UPDATE
                    SET analyzed_failure_job_id = EXCLUDED.analyzed_failure_job_id,
                        classification = EXCLUDED.classification,
                        confidence = EXCLUDED.confidence,
                        summary = EXCLUDED.summary,
                        evidence_urls = EXCLUDED.evidence_urls,
                        recommended_action = EXCLUDED.recommended_action,
                        suspected_fix_prs = EXCLUDED.suspected_fix_prs,
                        model_version = EXCLUDED.model_version,
                        analyzed_at = EXCLUDED.analyzed_at,
                        updated_at = EXCLUDED.updated_at
                    """,
                    (
                        analysis.alert_id,
                        analysis.analyzed_failure_job_id,
                        analysis.classification,
                        analysis.confidence,
                        analysis.summary,
                        json.dumps(list(analysis.evidence_urls)),
                        analysis.recommended_action,
                        json.dumps(
                            [
                                {"url": pr.url, "number": pr.number, "title": pr.title}
                                for pr in analysis.suspected_fix_prs
                            ]
                        ),
                        analysis.model_version,
                        now,
                        now,
                    ),
                )

    def commit_reconciliation(
        self,
        *,
        command: ScheduledCommand,
        observations: list[FullCIRun],
        now: datetime,
    ) -> None:
        with self._connection_factory() as connection:
            with connection.transaction():
                connection.execute(
                    """
                    SELECT pg_advisory_xact_lock(
                        hashtext('alerting_full_ci_reconcile')
                    )
                    """
                )
                for run in ordered_unique_runs(observations):
                    run_order = (run.scheduled_at, run.build_number)
                    previous = connection.execute(
                        """
                        SELECT buildkite_build_id
                        FROM alerting_full_ci_runs
                        WHERE (scheduled_at, build_number) < (%s, %s)
                        ORDER BY scheduled_at DESC, build_number DESC
                        LIMIT 1
                        """,
                        run_order,
                    ).fetchone()
                    following = connection.execute(
                        """
                        SELECT buildkite_build_id
                        FROM alerting_full_ci_runs
                        WHERE (scheduled_at, build_number) > (%s, %s)
                        ORDER BY scheduled_at, build_number
                        LIMIT 1
                        """,
                        run_order,
                    ).fetchone()
                    inserted = connection.execute(
                        """
                        INSERT INTO alerting_full_ci_runs (
                            buildkite_build_id, build_number, scheduled_at,
                            commit_sha, message, state
                        ) VALUES (%s, %s, %s, %s, %s, %s)
                        ON CONFLICT (buildkite_build_id) DO NOTHING
                        RETURNING buildkite_build_id
                        """,
                        (
                            run.build_id,
                            run.build_number,
                            run.scheduled_at,
                            run.commit_sha,
                            run.message,
                            run.state,
                        ),
                    ).fetchone()
                    if inserted is None:
                        continue

                    jobs_by_name = {job.name: job for job in run.jobs}
                    if jobs_by_name:
                        _executemany(connection,
                            """
                            INSERT INTO alerting_full_ci_job_outcomes (
                                buildkite_build_id, job_name, state, soft_failed
                            ) VALUES (%s, %s, %s, %s)
                            ON CONFLICT (buildkite_build_id, job_name) DO UPDATE
                            SET state = EXCLUDED.state,
                                soft_failed = EXCLUDED.soft_failed
                            """,
                            [
                                (
                                    run.build_id,
                                    job.name,
                                    job.state,
                                    job.soft_failed,
                                )
                                for job in jobs_by_name.values()
                            ],
                        )
                    if previous is not None:
                        connection.execute(
                            """
                            INSERT INTO alerting_full_ci_comparisons (
                                current_build_id, previous_build_id
                            ) VALUES (%s, %s)
                            ON CONFLICT (current_build_id) DO NOTHING
                            """,
                            (run.build_id, previous[0]),
                        )
                    if following is not None:
                        connection.execute(
                            """
                            INSERT INTO alerting_full_ci_comparisons (
                                current_build_id, previous_build_id
                            ) VALUES (%s, %s)
                            ON CONFLICT (current_build_id) DO UPDATE
                            SET previous_build_id = EXCLUDED.previous_build_id
                            """,
                            (following[0], run.build_id),
                        )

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
                    raise RuntimeError("Full CI execution was not running at commit")

    def pending_comparisons(self) -> list[ComparisonContext]:
        with self._connection_factory() as connection:
            rows = connection.execute(
                """
                SELECT c.previous_build_id, r.buildkite_build_id, r.build_number,
                       r.scheduled_at, r.commit_sha, r.message, r.state
                FROM alerting_full_ci_comparisons AS c
                JOIN alerting_full_ci_runs AS r
                    ON r.buildkite_build_id = c.current_build_id
                WHERE NOT EXISTS (
                    SELECT 1 FROM alerting_full_ci_analyses AS a
                    WHERE a.current_build_id = c.current_build_id
                )
                ORDER BY r.scheduled_at, r.build_number
                """
            ).fetchall()
            contexts: list[ComparisonContext] = []
            for row in rows:
                contexts.append(
                    ComparisonContext(
                        previous_build_id=row[0],
                        # Job outcomes come from the fresh Buildkite fetch at
                        # analysis time, not this durable snapshot.
                        current=FullCIRun(
                            build_id=row[1],
                            build_number=row[2],
                            scheduled_at=row[3],
                            commit_sha=row[4],
                            message=row[5],
                            state=row[6],
                            jobs=(),
                        ),
                    )
                )
        return contexts

    def failure_cache_before(self, scheduled_at: datetime) -> FailureCache:
        with self._connection_factory() as connection:
            row = connection.execute(
                """
                WITH failure_baselines AS (
                    SELECT r.scheduled_at, r.build_number, a.failure_cache
                    FROM alerting_full_ci_analyses AS a
                    JOIN alerting_full_ci_runs AS r
                        ON r.buildkite_build_id = a.current_build_id
                    UNION ALL
                    SELECT r.scheduled_at, r.build_number, imported.failure_cache
                    FROM alerting_full_ci_import_baselines AS imported
                    JOIN alerting_full_ci_runs AS r
                        ON r.buildkite_build_id = imported.buildkite_build_id
                )
                SELECT failure_cache
                FROM failure_baselines
                WHERE scheduled_at < %s
                ORDER BY scheduled_at DESC, build_number DESC
                LIMIT 1
                """,
                (scheduled_at,),
            ).fetchone()
        return _failure_cache(row[0]) if row is not None else FailureCache.empty()

    def latest_analysis_at(self) -> datetime | None:
        with self._connection_factory() as connection:
            row = connection.execute(
                "SELECT max(analyzed_at) FROM alerting_full_ci_analyses"
            ).fetchone()
        return row[0] if row is not None else None

    def latest_checkpoint(self) -> CheckpointRef | None:
        # Insertion order is chronological: the imported seed is the first row
        # and each committed analysis appends its own checkpoint.
        with self._connection_factory() as connection:
            row = connection.execute(
                """
                SELECT s3_uri, sha256, schema_version
                FROM alerting_analyzer_checkpoints
                ORDER BY checkpoint_id DESC
                LIMIT 1
                """
            ).fetchone()
        if row is None:
            return None
        return CheckpointRef(s3_uri=row[0], sha256=row[1], schema_version=row[2])

    def prior_condition(
        self, job_name: str, *, before: datetime
    ) -> FailureCondition | None:
        with self._connection_factory() as connection:
            row = connection.execute(
                """
                SELECT fc.job_name, fc.lifecycle, fc.cause, fc.summary,
                       fc.culprit_pr_number, fc.culprit_pr_url, fc.culprit_pr_title,
                       fc.fixing_pr_number, fc.fixing_pr_url, fc.fixing_pr_title
                FROM alerting_full_ci_failure_conditions AS fc
                JOIN alerting_full_ci_analyses AS a
                    ON a.current_build_id = fc.current_build_id
                JOIN alerting_full_ci_runs AS r
                    ON r.buildkite_build_id = a.current_build_id
                WHERE fc.job_name = %s AND r.scheduled_at < %s
                ORDER BY r.scheduled_at DESC, r.build_number DESC
                LIMIT 1
                """,
                (job_name, before),
            ).fetchone()
        return _condition(row) if row is not None else None

    def commit_analysis(
        self,
        *,
        analysis: CompletedAnalysis,
        notifications: tuple[NotificationIntent, ...],
        now: datetime,
    ) -> None:
        with self._connection_factory() as connection:
            with connection.transaction():
                inserted = connection.execute(
                    """
                    INSERT INTO alerting_full_ci_analyses (
                        current_build_id, previous_build_id, report_text,
                        failure_cache, suspicious_prs, analyzed_at
                    ) VALUES (%s, %s, %s, %s::jsonb, %s::jsonb, %s)
                    ON CONFLICT (current_build_id) DO NOTHING
                    RETURNING current_build_id
                    """,
                    (
                        analysis.current_build_id,
                        analysis.previous_build_id,
                        analysis.report_text,
                        json.dumps(_cache_payload(analysis.failure_cache)),
                        json.dumps(_suspicious_payload(analysis.suspicious_prs)),
                        now,
                    ),
                ).fetchone()
                if inserted is None:
                    return  # already committed by an earlier attempt
                if analysis.commit_pull_request is not None:
                    # The run row is written at ingest, before anything has
                    # asked GitHub what its commit belongs to, so the pull
                    # request lands here where the answer already exists.
                    connection.execute(
                        """
                        UPDATE alerting_full_ci_runs
                        SET commit_pr_number = %s,
                            commit_pr_url = %s,
                            commit_pr_title = %s
                        WHERE buildkite_build_id = %s
                        """,
                        (
                            analysis.commit_pull_request.number,
                            analysis.commit_pull_request.url,
                            analysis.commit_pull_request.title,
                            analysis.current_build_id,
                        ),
                    )
                if analysis.conditions:
                    _executemany(connection,
                        """
                        INSERT INTO alerting_full_ci_failure_conditions (
                            current_build_id, job_name, lifecycle, cause, summary,
                            culprit_pr_number, culprit_pr_url, culprit_pr_title,
                            fixing_pr_number, fixing_pr_url, fixing_pr_title
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                        """,
                        [
                            (
                                analysis.current_build_id,
                                condition.job_name,
                                condition.lifecycle.value,
                                condition.cause.value,
                                condition.summary,
                                _pr_number(condition.culprit_pr),
                                _pr_url(condition.culprit_pr),
                                _pr_title(condition.culprit_pr),
                                _pr_number(condition.fixing_pr),
                                _pr_url(condition.fixing_pr),
                                _pr_title(condition.fixing_pr),
                            )
                            for condition in analysis.conditions
                        ],
                    )
                connection.execute(
                    """
                    INSERT INTO alerting_analyzer_checkpoints (
                        current_build_id, s3_uri, sha256, schema_version, created_at
                    ) VALUES (%s, %s, %s, %s, %s)
                    """,
                    (
                        analysis.current_build_id,
                        analysis.checkpoint.s3_uri,
                        analysis.checkpoint.sha256,
                        analysis.checkpoint.schema_version,
                        now,
                    ),
                )
                for notification in notifications:
                    self._enqueue(connection, notification, next_attempt_at=now)


def _cache_payload(cache: FailureCache) -> dict[str, Any]:
    return {
        "build_number": cache.build_number,
        "commit": cache.commit,
        "failed_tests": list(cache.failed_tests),
    }


def _failure_cache(payload: Any) -> FailureCache:
    return FailureCache(
        build_number=payload.get("build_number"),
        commit=payload.get("commit"),
        failed_tests=tuple(str(name) for name in payload.get("failed_tests", [])),
    )


def _suspicious_payload(
    suspicious_prs: tuple[SuspiciousPR, ...],
) -> list[dict[str, Any]]:
    return [
        {
            "pr_number": pr.pr_number,
            "pr_url": pr.pr_url,
            "pr_title": pr.pr_title,
            "failure_count": pr.failure_count,
            "failed_tests": list(pr.failed_tests),
            "summary": pr.summary,
        }
        for pr in suspicious_prs
    ]


def _pr_number(pr: PullRequestRef | None) -> int | None:
    return pr.number if pr is not None else None


def _pr_url(pr: PullRequestRef | None) -> str | None:
    return pr.url if pr is not None else None


def _pr_title(pr: PullRequestRef | None) -> str | None:
    return pr.title if pr is not None else None


def _condition(row: Any) -> FailureCondition:
    culprit = (
        PullRequestRef(number=row[4], url=row[5], title=row[6])
        if row[4] is not None
        else None
    )
    fixing = (
        PullRequestRef(number=row[7], url=row[8], title=row[9])
        if row[7] is not None
        else None
    )
    return FailureCondition(
        job_name=row[0],
        lifecycle=FailureLifecycle(row[1]),
        cause=CauseCategory(row[2]),
        summary=row[3],
        culprit_pr=culprit,
        fixing_pr=fixing,
    )


def build_fast_ci_runtime(
    *,
    database_url: str,
    clickhouse_url: str,
    clickhouse_user: str,
    clickhouse_password: str,
    slack: SlackPort,
    clock: Clock,
    delivery_mode: DeliveryMode = DeliveryMode.LIVE,
) -> AlertingRuntime:
    """Wire production Fast CI source and Postgres state into the runtime."""
    from alerting.fast_ci import (
        ClickHouseQueryClient,
        FastCIScanHandler,
        WarehouseFastCISource,
    )

    store = PostgresAlertStore.from_database_url(database_url)
    source = WarehouseFastCISource(
        ClickHouseQueryClient(
            url=clickhouse_url,
            user=clickhouse_user,
            password=clickhouse_password,
        )
    )
    handler = FastCIScanHandler(
        source=source,
        store=store,
        clock=clock,
        delivery_mode=delivery_mode,
    )
    return AlertingRuntime(
        executions=store,
        outbox=store,
        slack=slack,
        clock=clock,
        handlers={"fast_ci_scan": handler},
        stale_notifications=store,
        alert_path=AlertPath.FAST_CI,
    )


def build_full_ci_runtime(
    *,
    database_url: str,
    buildkite_token: str,
    slack: SlackPort,
    clock: Clock,
    delivery_mode: DeliveryMode = DeliveryMode.LIVE,
) -> AlertingRuntime:
    """Wire production Full CI source and Postgres state into the runtime."""
    from alerting.full_ci import (
        BuildkiteFullCISource,
        BuildkiteRestClient,
        FullCIReconciliationHandler,
    )

    store = PostgresAlertStore.from_database_url(database_url)
    source = BuildkiteFullCISource(BuildkiteRestClient(token=buildkite_token))
    handler = FullCIReconciliationHandler(source=source, store=store, clock=clock)
    return AlertingRuntime(
        executions=store,
        outbox=store,
        slack=slack,
        clock=clock,
        handlers={"full_ci_reconcile": handler},
        alert_path=AlertPath.FULL_CI,
    )


def build_main_ci_runtime(
    *,
    database_url: str,
    buildkite_token: str,
    slack: SlackPort,
    clock: Clock,
    delivery_mode: DeliveryMode,
) -> AlertingRuntime:
    """Wire Main CI exact-job lifecycle reconciliation into the runtime."""
    from alerting.full_ci import BuildkiteRestClient
    from alerting.main_ci import BuildkiteMainCISource, MainCIReconciliationHandler

    store = PostgresAlertStore.from_database_url(database_url)
    source = BuildkiteMainCISource(BuildkiteRestClient(token=buildkite_token))
    handler = MainCIReconciliationHandler(
        source=source, store=store, clock=clock, delivery_mode=delivery_mode
    )
    return AlertingRuntime(
        executions=store,
        outbox=store,
        slack=slack,
        clock=clock,
        handlers={"main_ci_reconcile": handler},
        alert_path=AlertPath.MAIN_CI,
    )


def build_main_ci_backstop_runtime(
    *,
    database_url: str,
    buildkite_token: str,
    slack: SlackPort,
    clock: Clock,
    delivery_mode: DeliveryMode,
) -> AlertingRuntime:
    """Wire the hourly Main CI retry-resolution backstop into the runtime."""
    from alerting.full_ci import BuildkiteRestClient
    from alerting.main_ci import MainCIBackstopHandler

    store = PostgresAlertStore.from_database_url(database_url)
    handler = MainCIBackstopHandler(
        builds=BuildkiteRestClient(token=buildkite_token),
        store=store,
        clock=clock,
        delivery_mode=delivery_mode,
    )
    return AlertingRuntime(
        executions=store,
        outbox=store,
        slack=slack,
        clock=clock,
        handlers={"main_ci_backstop": handler},
        alert_path=AlertPath.MAIN_CI,
    )


def build_infra_runtime(
    *,
    database_url: str,
    kubeconfigs: list[str],
    slack: SlackPort,
    clock: Clock,
    delivery_mode: DeliveryMode = DeliveryMode.LIVE,
    quarantine_live_clusters: frozenset[str] = frozenset(),
    buildkite_token: str | None = None,
    operator_destination: str | None = None,
) -> AlertingRuntime:
    """Wire the infra health scan: optional kubectl nodes + Postgres, and the
    job-failure quarantine trigger when a Buildkite token is set.

    The expected-hosts roster is reporter-derived (see InfraScanHandler):
    the Buildkite gpu-queue agents list was dropped because the fleet's
    queue is ephemeral pods and autoscaled CI instances that never run
    reporters, so it only produced never-reported noise.
    """
    from alerting.infra import (
        InfraScanHandler,
        KubectlNodesSource,
        UnionExpectedHostSource,
    )

    store = PostgresAlertStore.from_database_url(database_url)
    hosts = UnionExpectedHostSource(
        [*(KubectlNodesSource(kubeconfig=path) for path in kubeconfigs)]
    )
    job_failure_decisions = None
    if buildkite_token:
        from alerting.full_ci import BuildkiteRestClient
        from alerting.job_failure_trigger import dry_run_decisions

        buildkite = BuildkiteRestClient(token=buildkite_token)

        def job_failure_decisions(now: datetime) -> list[QuarantineDecision]:
            return dry_run_decisions(buildkite, now=now)

    handler = InfraScanHandler(
        hosts=hosts,
        snapshots=store,
        store=store,
        clock=clock,
        delivery_mode=delivery_mode,
        job_failure_decisions=job_failure_decisions,
        quarantine_live_clusters=quarantine_live_clusters,
        operator_destination=operator_destination,
    )
    return AlertingRuntime(
        executions=store,
        outbox=store,
        slack=slack,
        clock=clock,
        handlers={"infra_scan": handler},
        alert_path=AlertPath.INFRA,
    )


def build_daily_summary_runtime(
    *,
    database_url: str,
    destination: str,
    slack: SlackPort,
    clock: Clock,
    delivery_mode: DeliveryMode = DeliveryMode.LIVE,
    quarantine_live_clusters: frozenset[str] = frozenset(),
) -> AlertingRuntime:
    """Wire the daily infra summary: Postgres reads, one outbox post."""
    from alerting.daily_summary import DailySummaryHandler

    store = PostgresAlertStore.from_database_url(database_url)
    handler = DailySummaryHandler(
        source=store,
        snapshots=store,
        store=store,
        outbox=store,
        clock=clock,
        destination=destination,
        delivery_mode=delivery_mode,
        quarantine_live_clusters=quarantine_live_clusters,
    )
    return AlertingRuntime(
        executions=store,
        outbox=store,
        slack=slack,
        clock=clock,
        handlers={"daily_summary": handler},
        alert_path=AlertPath.INFRA,
    )


def build_selector_health_runtime(
    *,
    database_url: str,
    buildkite_token: str,
    slack: SlackPort,
    clock: Clock,
    delivery_mode: DeliveryMode = DeliveryMode.LIVE,
    ingest_full_runs: bool = True,
) -> AlertingRuntime:
    """Wire CI selector health: Buildkite reads, Postgres state, the outbox.

    `ingest_full_runs=False` is the hourly PR scan: decisions only, planned
    against the stored runs.
    """
    from alerting.full_ci import BuildkiteRestClient
    from alerting.selector_health import (
        BuildkiteSelectorSource,
        SelectorHealthHandler,
    )

    store = PostgresAlertStore.from_database_url(database_url)
    handler = SelectorHealthHandler(
        source=BuildkiteSelectorSource(BuildkiteRestClient(token=buildkite_token)),
        store=store,
        clock=clock,
        delivery_mode=delivery_mode,
        ingest_full_runs=ingest_full_runs,
    )
    command_type = (
        "selector_health_scan" if ingest_full_runs else "selector_health_pr_scan"
    )
    return AlertingRuntime(
        executions=store,
        outbox=store,
        slack=slack,
        clock=clock,
        handlers={command_type: handler},
        alert_path=AlertPath.SELECTOR,
    )


def build_main_ci_analysis_runtime(
    *,
    database_url: str,
    buildkite_token: str,
    github_token: str,
    kimi_api_key: str,
    slack: SlackPort,
    clock: Clock,
    runner: MainCIAnalysisRunner | None = None,
    kimi_base_url: str = "https://api2.inferact.dev/v1",
    kimi_model: str = "moonshotai/Kimi-K3",
    kimi_timeout_seconds: int = 600,
    kimi_reasoning_effort: str = "low",
) -> AlertingRuntime:
    """Wire the Main CI analysis sidecar into the runtime.

    The sidecar never enqueues notifications and never writes alert state;
    it only reads open alerts and upserts rows in the analysis table.
    """
    from alerting.analyzer import GitHubRestClient
    from alerting.kimi import KimiCodeRunner
    from alerting.main_ci_analysis import (
        BuildkiteJobLogClient,
        BuildkiteStackErrorClient,
        MainCIAnalysisHandler,
    )

    store = PostgresAlertStore.from_database_url(database_url)
    handler = MainCIAnalysisHandler(
        store=store,
        logs=BuildkiteJobLogClient(token=buildkite_token),
        stack_errors=BuildkiteStackErrorClient(),
        github=GitHubRestClient(token=github_token),
        runner=runner
        if runner is not None
        else KimiCodeRunner(
            api_key=kimi_api_key,
            base_url=kimi_base_url,
            model=kimi_model,
            timeout_seconds=kimi_timeout_seconds,
            reasoning_effort=kimi_reasoning_effort,
        ),
        clock=clock,
        model_version=kimi_model,
    )
    return AlertingRuntime(
        executions=store,
        outbox=store,
        slack=slack,
        clock=clock,
        handlers={"main_ci_analyze": handler},
        alert_path=AlertPath.MAIN_CI,
    )

def build_full_ci_analysis_runtime(
    *,
    database_url: str,
    buildkite_token: str,
    github_token: str,
    checkpoint_bucket: str,
    kimi_api_key: str,
    slack: SlackPort,
    clock: Clock,
    kimi_base_url: str,
    kimi_model: str,
    runner: AnalyzerRunner | None = None,
    kimi_timeout_seconds: int = 3600,
    kimi_max_turns: int = 200,
    kimi_reasoning_effort: str = "low",
    kimi_request_timeout_seconds: float = 900.0,
    delivery_mode: DeliveryMode = DeliveryMode.LIVE,
    operator_destination: str | None = None,
) -> AlertingRuntime:
    """Wire the production analyzer compatibility adapter into the runtime."""
    from alerting.analyzer import (
        FullCIAnalysisHandler,
        GitHubRestClient,
        S3CheckpointStore,
    )
    from alerting.full_ci import BuildkiteRestClient
    from alerting.kimi import KimiCodeRunner

    store = PostgresAlertStore.from_database_url(database_url)
    handler = FullCIAnalysisHandler(
        store=store,
        builds=BuildkiteRestClient(token=buildkite_token),
        runner=runner
        if runner is not None
        else KimiCodeRunner(
            api_key=kimi_api_key,
            base_url=kimi_base_url,
            model=kimi_model,
            timeout_seconds=kimi_timeout_seconds,
            max_turns=kimi_max_turns,
            reasoning_effort=kimi_reasoning_effort,
            request_timeout_seconds=kimi_request_timeout_seconds,
        ),
        checkpoints=S3CheckpointStore(bucket=checkpoint_bucket),
        github=GitHubRestClient(token=github_token),
        clock=clock,
        delivery_mode=delivery_mode,
        operator_destination=operator_destination,
    )
    return AlertingRuntime(
        executions=store,
        outbox=store,
        slack=slack,
        clock=clock,
        handlers={"full_ci_analyze": handler},
        stale_notifications=store,
        alert_path=AlertPath.FULL_CI,
    )
