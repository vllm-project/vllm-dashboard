"""Retention pruning deletes only rows past the window."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from alerting.retention import RETENTION, prune_fast_failure_events, prune_rocm

NOW = datetime(2026, 8, 28, 12, 0, tzinfo=timezone.utc)


class FakeCursor:
    def __init__(self, rowcount: int) -> None:
        self.rowcount = rowcount


class FakeConnection:
    def __init__(self, rowcount: int = 0) -> None:
        self.statements: list[tuple[str, Any]] = []
        self.rowcount = rowcount
        self.transaction_depth = 0

    def transaction(self) -> "FakeConnection":
        return self

    def __enter__(self) -> "FakeConnection":
        self.transaction_depth += 1
        return self

    def __exit__(self, *args: Any) -> None:
        self.transaction_depth -= 1

    def execute(self, sql: str, params: Any) -> FakeCursor:
        self.statements.append((sql, params))
        assert self.transaction_depth == 1
        return FakeCursor(self.rowcount)


def test_prune_deletes_events_older_than_seven_days_inside_a_transaction() -> None:
    connection = FakeConnection(rowcount=3)

    pruned = prune_fast_failure_events(connection, now=NOW)

    assert pruned == 3
    assert connection.transaction_depth == 0
    sql, params = connection.statements[0]
    assert sql == (
        "DELETE FROM alerting_fast_failure_events WHERE finished_at < %s"
    )
    assert params == (NOW - timedelta(days=7),)


def test_retention_window_is_seven_days() -> None:
    assert RETENTION == timedelta(days=7)


def test_rocm_ledgers_keep_fifteen_days_and_history_half_a_year() -> None:
    connection = FakeConnection(rowcount=2)

    counts = prune_rocm(connection, now=NOW)

    assert counts == {
        "rocm attempts": 2,
        "rocm group results": 2,
        "rocm episodes": 2,
        "rocm threads": 2,
        "rocm day messages": 2,
    }
    bounds = connection.statements[0][1]
    assert bounds == {"ledger": NOW - timedelta(days=15), "history": NOW - timedelta(days=180)}
    episodes, threads = connection.statements[2][0], connection.statements[3][0]
    # Ended episodes go first, and a thread an episode still names stays.
    assert "status = 'ended'" in episodes
    assert "NOT EXISTS" in threads and "status = 'resolved'" in threads
