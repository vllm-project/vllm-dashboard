"""Prune alerting rows past their retention window.

Fast failure events are an operational feed, not an archive: the dashboard
reads a seven-day window, so a daily systemd timer on the worker host deletes
older rows. Notification rows cascade on the event delete.
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from typing import Any

RETENTION = timedelta(days=7)
PR_SECURITY_RETENTION = timedelta(days=30)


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


def prune_pr_security_records(
    connection: Any,
    *,
    now: datetime,
    retention: timedelta = PR_SECURITY_RETENTION,
) -> tuple[int, int]:
    """Delete benign PR security heads and Buildkite signals past retention.

    Confirmed attacks, needs-review records, maintainer allowlists, and scan
    cursors are intentionally preserved.
    """
    cutoff = now.astimezone(timezone.utc) - retention
    with connection.transaction():
        heads = connection.execute(
            "DELETE FROM alerting_pr_security_heads "
            "WHERE verdict = 'benign' AND evaluated_at < %s",
            (cutoff,),
        )
        signals = connection.execute(
            "DELETE FROM alerting_pr_security_buildkite_signals "
            "WHERE observed_at < %s",
            (cutoff,),
        )
        return int(heads.rowcount), int(signals.rowcount)


def main() -> int:
    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        raise RuntimeError("required environment variable is missing: DATABASE_URL")

    import psycopg

    now = datetime.now(timezone.utc)
    with psycopg.connect(database_url) as connection:
        pruned = prune_fast_failure_events(connection, now=now)
        pruned_heads, pruned_signals = prune_pr_security_records(connection, now=now)
    print(f"pruned {pruned} fast failure events past {RETENTION.days} days")
    print(
        f"pruned {pruned_heads} benign pr_security heads and "
        f"{pruned_signals} buildkite signals past {PR_SECURITY_RETENTION.days} days"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
