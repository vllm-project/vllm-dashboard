"""Prune alerting rows past their retention window.

Fast failure events are an operational feed, not an archive: the dashboard
reads a seven-day window, so a daily systemd timer on the worker host deletes
older rows. Notification rows cascade on the event delete.

The ROCm ledgers keep 15 days (rule K looks back 96 hours; the `new` line
compares 14 days of exit statuses); ended ROCm threads, episodes and day
messages keep 180 days for tuning.
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from typing import Any

RETENTION = timedelta(days=7)


def prune_fast_failure_events(
    connection: Any,
    *,
    now: datetime,
    retention: timedelta = RETENTION,
) -> int:
    """Delete fast failure events older than the retention window."""
    cutoff = now.astimezone(timezone.utc) - retention
    with connection.transaction():
        cursor = connection.execute(
            "DELETE FROM alerting_fast_failure_events WHERE finished_at < %s",
            (cutoff,),
        )
        return int(cursor.rowcount)


ROCM_LEDGER_RETENTION = timedelta(days=15)
ROCM_HISTORY_RETENTION = timedelta(days=180)

_ROCM_PRUNES = (
    (
        "rocm attempts",
        "DELETE FROM alerting_rocm_attempts WHERE finished_at < %(ledger)s",
    ),
    (
        "rocm group results",
        "DELETE FROM alerting_rocm_group_results WHERE at < %(ledger)s",
    ),
    (
        "rocm episodes",
        "DELETE FROM alerting_rocm_episodes"
        " WHERE status = 'ended' AND ended_at < %(history)s",
    ),
    (
        "rocm threads",
        "DELETE FROM alerting_rocm_threads AS t"
        " WHERE t.status = 'resolved' AND t.resolved_at < %(history)s"
        " AND NOT EXISTS (SELECT 1 FROM alerting_rocm_episodes AS e"
        " WHERE e.thread_uid = t.thread_uid)",
    ),
    (
        "rocm day messages",
        "DELETE FROM alerting_rocm_day_messages WHERE day < %(history)s::date",
    ),
)


def prune_rocm(connection: Any, *, now: datetime) -> dict[str, int]:
    """Delete ROCm rows past their windows; returns the count per table."""
    now = now.astimezone(timezone.utc)
    bounds = {
        "ledger": now - ROCM_LEDGER_RETENTION,
        "history": now - ROCM_HISTORY_RETENTION,
    }
    counts: dict[str, int] = {}
    with connection.transaction():
        for name, sql in _ROCM_PRUNES:
            counts[name] = int(connection.execute(sql, bounds).rowcount)
    return counts


def main() -> int:
    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        raise RuntimeError("required environment variable is missing: DATABASE_URL")

    import psycopg

    with psycopg.connect(database_url) as connection:
        pruned = prune_fast_failure_events(
            connection, now=datetime.now(timezone.utc)
        )
        print(f"pruned {pruned} fast failure events past {RETENTION.days} days")
        for name, count in prune_rocm(connection, now=datetime.now(timezone.utc)).items():
            print(f"pruned {count} {name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
