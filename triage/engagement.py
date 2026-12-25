"""Actor-attributed feedback, independent of assignment status and notifications.

GitHub reads are paginated and bounded. A partial/unavailable item is recorded
as a sync error, never as evidence of silence. The ledger is idempotent and keeps
original event times; edited comments don't become new engagement.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from triage.github import GitHubClient, GitHubError, _parse_time
from triage.store import PostgresTriageStore


@dataclass(frozen=True)
class Event:
    key: str
    actor: str
    kind: str
    at: datetime
    url: str
    detail: dict[str, Any]


def github_events(client: GitHubClient, repo: str, number: int, *, is_pr: bool) -> list[Event]:
    """Timeline includes submitted reviews; inline comments are a separate API."""
    events: list[Event] = []
    paths = [(f"/repos/{repo}/issues/{number}/timeline", False)]
    if is_pr:
        paths.append((f"/repos/{repo}/pulls/{number}/comments", True))
    for path, inline in paths:
        for page in range(1, 11):
            rows = client._get(path, {"per_page": 100, "page": page})
            if not isinstance(rows, list):
                raise GitHubError(f"Engagement unavailable: {repo}#{number}")
            for row in rows:
                kind = 'inline_comment' if inline else {
                    'commented': 'comment', 'reviewed': 'review', 'merged': 'merged',
                    'closed': 'closed', 'reopened': 'reopened',
                }.get(row.get('event', ''))
                actor = row.get('user') or row.get('actor') or {}
                at = _parse_time(row.get('submitted_at') if kind == 'review' else row.get('created_at'))
                if not kind or not at or not row.get('id') or not actor.get('login'):
                    continue
                if actor.get('type') == 'Bot' or actor['login'].endswith('[bot]'):
                    continue
                body = str(row.get('body') or '').strip()
                # Keep operational comments visible, but don't teach the relevance
                # model that running CI establishes subject-matter ownership.
                operational = kind == 'comment' and bool(re.fullmatch(r'/(?:ci|rerun|retest)\b[^\n]*', body))
                events.append(Event(
                    key=f"github:{repo}:{kind}:{row['id']}", actor=actor['login'], kind=kind, at=at,
                    url=row.get('html_url') or f"https://github.com/{repo}/{'pull' if is_pr else 'issues'}/{number}",
                    detail={'state': str(row.get('state') or '').lower(), 'operational': operational},
                ))
            if len(rows) < 100:
                break
        else:
            raise GitHubError(f"Engagement pagination limit: {repo}#{number}")
    return events


def visible_item_keys(payload: dict[str, Any]) -> set[str]:
    """Only item sections and their displayed fix links, not full-list overflow."""
    keys: set[str] = set()
    for block in payload.get('blocks', []):
        block_id = block.get('block_id', '')
        if not block_id.startswith('triage:item:'):
            continue
        keys.add(block_id.removeprefix('triage:item:'))
        for line in block.get('text', {}).get('text', '').splitlines():
            if line.lstrip().startswith('↳'):
                keys.update(f'{repo}#{number}' for repo, number in re.findall(
                    r'https://github\.com/([^/\s<>]+/[^/\s<>]+)/(?:pull|issues)/(\d+)', line))
    return keys


def link_delivery(c: Any, delivery_id: str, payload: dict[str, Any], assignment_ids: list[int]) -> None:
    c.execute(
        """INSERT INTO triage_delivery_items (delivery_id, assignment_id)
           SELECT %s, assignment_id FROM triage_routing_history
           WHERE assignment_id = ANY(%s) AND item_key = ANY(%s) ON CONFLICT DO NOTHING""",
        (delivery_id, assignment_ids, list(visible_item_keys(payload))),
    )


def backfill_deliveries(store: PostgresTriageStore, *, since: datetime) -> None:
    """Recover retained automated digest receipts; never guess manual sends.

    Match the recipient encoded in alert_ref and the latest routing at enqueue
    time. Actual delivery remains gated by the outbox receipt in the SQL view.
    """
    with store._connection_factory() as c:
        rows = c.execute(
            """SELECT delivery_id, payload, split_part(alert_ref, ':', 2), created_at
               FROM alerting_notification_outbox o
               WHERE alert_path = 'triage' AND alert_ref LIKE 'digest:%%'
                 AND created_at >= %s
                 AND NOT EXISTS (SELECT 1 FROM triage_delivery_items d
                                 WHERE d.delivery_id = o.delivery_id)""", (since,),
        ).fetchall()
        for delivery_id, payload, login, queued_at in rows:
            ids = c.execute(
                """SELECT DISTINCT ON (item_key) assignment_id FROM triage_routing_history
                   WHERE lower(maintainer) = lower(%s) AND assigned_at <= %s
                     AND item_key = ANY(%s)
                   ORDER BY item_key, assigned_at DESC, assignment_id DESC""",
                (login, queued_at, list(visible_item_keys(payload))),
            ).fetchall()
            link_delivery(c, delivery_id, payload, [r[0] for r in ids])


def sync_engagement(store: PostgresTriageStore, client: GitHubClient, *, now: datetime,
                    limit: int = 15) -> dict[str, Any]:
    """Rolling sweep of routed items, including closed ones for 60 days.

    All historical events on each item are read, but only events from a recorded
    recipient after their first assignment are persisted. Full pages are cheap
    for most threads and avoid missing inline reviews when comment counts don't
    change. Failure timestamps prevent a missing item starving the backlog.
    """
    backfill_deliveries(store, since=now - timedelta(days=60))
    with store._connection_factory() as c:
        rows = c.execute(
            """SELECT i.item_key, i.repo, i.number, i.kind,
                      jsonb_object_agg(lower(h.maintainer), h.first_assigned)
               FROM triage_items i
               JOIN (SELECT item_key, maintainer, min(assigned_at) first_assigned,
                            max(assigned_at) last_assigned FROM triage_routing_history
                     GROUP BY item_key, maintainer) h USING (item_key)
               LEFT JOIN triage_engagement_sync s USING (item_key)
               WHERE (i.state = 'open' OR h.last_assigned >= %s)
                 AND (s.attempted_at IS NULL OR s.attempted_at <= %s)
               GROUP BY i.item_key, s.attempted_at
               ORDER BY s.attempted_at NULLS FIRST, i.item_key LIMIT %s""",
            (now - timedelta(days=60), now - timedelta(hours=6), limit),
        ).fetchall()
    stats: dict[str, Any] = {'checked': 0, 'events': 0, 'errors': []}
    for key, repo, number, kind, owners in rows:
        try:
            events = github_events(client, repo, number, is_pr=kind == 'pr')
        except GitHubError as exc:
            error = str(exc)
            with store._connection_factory() as c:
                c.execute("""INSERT INTO triage_engagement_sync (item_key, attempted_at, error)
                             VALUES (%s,%s,%s) ON CONFLICT (item_key) DO UPDATE
                             SET attempted_at = EXCLUDED.attempted_at, error = EXCLUDED.error""",
                          (key, now, error))
            stats['errors'].append(error)
            continue
        with store._connection_factory() as c:
            with c.transaction():
                for event in events:
                    first = _parse_time(owners.get(event.actor.lower()))
                    if first is None or event.at < first or event.at > now:
                        continue
                    result = c.execute(
                        """INSERT INTO triage_engagement_events
                           (event_key, item_key, actor, kind, source, occurred_at, observed_at, evidence_url, detail)
                           VALUES (%s,%s,%s,%s,'github',%s,%s,%s,%s::jsonb)
                           ON CONFLICT (event_key) DO UPDATE SET detail = EXCLUDED.detail
                           WHERE triage_engagement_events.detail IS DISTINCT FROM EXCLUDED.detail""",
                        (event.key, key, event.actor, event.kind, event.at, now, event.url, json.dumps(event.detail)),
                    )
                    stats['events'] += result.rowcount
                c.execute("""INSERT INTO triage_engagement_sync (item_key, attempted_at, checked_at)
                             VALUES (%s,%s,%s) ON CONFLICT (item_key) DO UPDATE
                             SET attempted_at = EXCLUDED.attempted_at, checked_at = EXCLUDED.checked_at, error = NULL""",
                          (key, now, now))
        stats['checked'] += 1
    return stats


def engagement_report(store: PostgresTriageStore, *, since: datetime) -> list[dict[str, Any]]:
    """Item counts, not clicks. Silence is deliberately not a negative label."""
    with store._connection_factory() as c:
        rows = c.execute(
            """SELECT lower(actor), kind, source, count(DISTINCT item_key),
                      count(DISTINCT item_key) FILTER (WHERE delivered_at IS NOT NULL)
               FROM triage_engagement_attribution
               WHERE occurred_at >= %s AND undone_at IS NULL
               GROUP BY lower(actor), kind, source ORDER BY lower(actor), kind, source""", (since,),
        ).fetchall()
    return [dict(maintainer=r[0], kind=r[1], source=r[2], items=r[3], after_delivery=r[4]) for r in rows]


def engagement_summary(store: PostgresTriageStore, *, since: datetime) -> dict[str, Any]:
    """Expose coverage alongside outcomes; an unscanned item is not silence."""
    with store._connection_factory() as c:
        rows = c.execute(
            """SELECT lower(h.maintainer), count(DISTINCT h.item_key),
                      count(DISTINCT h.item_key) FILTER (WHERE s.checked_at IS NOT NULL),
                      count(DISTINCT h.item_key) FILTER (WHERE s.error IS NOT NULL),
                      max(s.checked_at)::text
               FROM triage_routing_history h
               LEFT JOIN triage_engagement_sync s USING (item_key)
               WHERE h.assigned_at >= %s GROUP BY lower(h.maintainer)
               ORDER BY lower(h.maintainer)""", (since,),
        ).fetchall()
    return {'since': since.isoformat(),
            'coverage': [dict(maintainer=r[0], routed_items=r[1], scanned_items=r[2],
                              scan_errors=r[3], last_success=r[4]) for r in rows],
            'activity': engagement_report(store, since=since)}
