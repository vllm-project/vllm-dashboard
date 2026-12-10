from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest

from alerting.ports import AlertPath, DeliveryMode, DestinationMode, NotificationIntent
from triage.engagement import engagement_report, github_events, sync_engagement, visible_item_keys
from triage.github import GitHubClient, GitHubError
from triage.store import NewAssignment, PostgresTriageStore
from triage.tests import test_postgres as pg
from triage.tests.test_postgres import NOW, ingest, issue, psycopg, seed

# Share the existing embedded-Postgres fixture rather than a second schema setup.
database_url = pg.database_url
store = pg.store


class FakeGitHub(GitHubClient):
    def __init__(self, rows: list[dict[str, Any]], *, missing: bool = False) -> None:
        self.rows = rows
        self.missing = missing
        self.pages: list[int] = []

    def _get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        assert params is not None
        page = params['page']
        self.pages.append(page)
        if self.missing:
            return None
        if path.endswith('/comments'):
            return []
        return self.rows[(page - 1) * 100:page * 100]


def comment(i: int, *, actor: str = 'alice', at: Any = NOW, body: str = 'Investigating') -> dict[str, Any]:
    return {'id': i, 'event': 'commented', 'actor': {'login': actor},
            'created_at': at.isoformat(), 'body': body, 'html_url': f'https://github.com/r/issues/1#issuecomment-{i}'}


def assign(store: PostgresTriageStore, *, at: Any = NOW - timedelta(days=2)) -> int:
    ingest(store, issue(99001, 'Example'))
    seed(store, [{'github_login': 'alice'}])
    store.commit_assignments('vllm-project/vllm#99001', 70,
                             [NewAssignment('alice', 'primary', {'why': 'original evidence'}, None)], now=at)
    with store._connection_factory() as c:
        return int(c.execute('SELECT id FROM triage_assignments').fetchone()[0])


def notification(mode: DeliveryMode = DeliveryMode.LIVE, suffix: str = '') -> NotificationIntent:
    return NotificationIntent(delivery_id='triage:digest:alice:2035-01-15' + suffix,
        alert_ref='digest:alice', alert_path=AlertPath.TRIAGE, delivery_mode=mode,
        destination_mode=DestinationMode.BOT_TOKEN, destination='U_ALICE',
        payload={'blocks': [{'block_id': 'triage:item:vllm-project/vllm#99001',
                             'text': {'text': 'Example'}}]})


def test_pagination_times_bots_and_operations() -> None:
    rows = [comment(i) for i in range(1, 103)] + [comment(103, actor='ci[bot]'), comment(104, body='/ci run')]
    rows += [{'id': 105, 'event': 'reviewed', 'user': {'login': 'alice'},
              'submitted_at': NOW.isoformat(), 'state': 'approved'}]
    client = FakeGitHub(rows)
    events = github_events(client, 'vllm-project/vllm', 1, is_pr=True)
    assert client.pages == [1, 2, 1]
    assert len(events) == 104
    assert events[-2].detail['operational']
    assert events[-1].kind == 'review' and events[-1].at == NOW
    assert events[-1].detail['state'] == 'approved'
    with pytest.raises(GitHubError, match='unavailable'):
        github_events(FakeGitHub([], missing=True), 'r/r', 1, is_pr=False)
    with pytest.raises(GitHubError, match='pagination limit'):
        github_events(FakeGitHub([comment(i) for i in range(1, 1001)]), 'r/r', 1, is_pr=False)


def test_only_visible_roots_and_fix_links() -> None:
    payload = {'blocks': [
        {'block_id': 'triage:item:vllm-project/vllm#1', 'text': {'text':
            'title\n↳ Fix <https://github.com/vllm-project/vllm/pull/2|#2>\nWhy you: <https://github.com/vllm-project/vllm/pull/3|#3>'}},
        {'text': {'text': '...and <https://github.com/vllm-project/vllm/issues/4|more>'}},
    ]}
    assert visible_item_keys(payload) == {'vllm-project/vllm#1', 'vllm-project/vllm#2'}


def test_idempotent_sync_undo_and_feedback(store: PostgresTriageStore, database_url: str) -> None:
    aid = assign(store)
    client = FakeGitHub([comment(1), comment(2, actor='other'), comment(3, at=NOW - timedelta(days=3)),
                         comment(4, body='/ci run')])
    assert sync_engagement(store, client, now=NOW)['events'] == 2
    assert sync_engagement(store, client, now=NOW + timedelta(hours=7))['events'] == 0
    assert len(engagement_report(store, since=NOW - timedelta(days=7))) == 1
    feedback = store.maintainer_feedback('alice', now=NOW)
    assert len(feedback['engaged']) == 1 and not feedback['took']
    with psycopg.connect(database_url) as c:
        # Someone else's GitHub close cannot teach that Alice took this item.
        c.execute("UPDATE triage_assignments SET status='done', reason=reason || '{\"closed_by\":\"github\"}'")
    assert not store.maintainer_feedback('alice', now=NOW)['took']
    with psycopg.connect(database_url) as c:
        c.execute("INSERT INTO triage_actions(item_key,assignment_id,actor,action,source,created_at) "
                  "VALUES ('vllm-project/vllm#99001',%s,'Alice','not_mine','slack',%s)", (aid, NOW))
    assert not store.maintainer_feedback('alice', now=NOW)['engaged']
    with psycopg.connect(database_url) as c:
        c.execute('UPDATE triage_actions SET undone_at=%s', (NOW,))
    assert not store.maintainer_feedback('alice', now=NOW)['declined']
    assert len(store.maintainer_feedback('alice', now=NOW)['engaged']) == 1
    with psycopg.connect(database_url) as c:
        c.execute("INSERT INTO triage_actions(item_key,assignment_id,actor,action,source,created_at) "
                  "VALUES ('vllm-project/vllm#99001',%s,'alice','ack','dashboard',%s)", (aid, NOW))
    assert len(store.maintainer_feedback('alice', now=NOW)['took']) == 1
    with psycopg.connect(database_url) as c:
        c.execute('DELETE FROM triage_assignments')
        assert c.execute('SELECT snapshot FROM triage_routing_history WHERE assignment_id=%s',
                         (aid,)).fetchone()[0]['assignment']['reason']['why'] == 'original evidence'
        assert c.execute("SELECT count(*) FROM triage_engagement_events WHERE kind='ack'").fetchone()[0] == 1
    assert sync_engagement(store, FakeGitHub([], missing=True), now=NOW + timedelta(days=1))['errors']
    with psycopg.connect(database_url) as c:
        checked, error = c.execute('SELECT checked_at,error FROM triage_engagement_sync').fetchone()
        assert checked == NOW + timedelta(hours=7) and error


def test_delivered_not_queued_or_shadow_and_no_double_attribution(
    store: PostgresTriageStore, database_url: str,
) -> None:
    aid = assign(store)
    store.commit_digest(notification(), [aid], now=NOW - timedelta(hours=1))
    store.commit_digest(notification(DeliveryMode.SHADOW, ':shadow'), [aid], now=NOW - timedelta(hours=1))
    sync_engagement(store, FakeGitHub([comment(1)]), now=NOW)
    assert engagement_report(store, since=NOW - timedelta(days=1))[0]['after_delivery'] == 0
    with psycopg.connect(database_url) as c:
        c.execute("UPDATE alerting_notification_outbox SET status='delivered',slack_ts=%s",
                  (str((NOW - timedelta(minutes=30)).timestamp()),))
    assert engagement_report(store, since=NOW - timedelta(days=1))[0]['after_delivery'] == 1
    with psycopg.connect(database_url) as c:
        c.execute("UPDATE triage_assignments SET status='reassigned'")
    store.commit_assignments('vllm-project/vllm#99001', 70,
                             [NewAssignment('alice', 'primary', {}, None)], now=NOW - timedelta(hours=2))
    # One event belongs to the latest matching episode, not both routes.
    with psycopg.connect(database_url) as c:
        assert c.execute('SELECT count(*) FROM triage_engagement_attribution').fetchone()[0] == 1
        assert c.execute('SELECT assignment_id FROM triage_engagement_attribution').fetchone()[0] != aid


def test_old_delivery_backfill_and_pending_coverage(store: PostgresTriageStore, database_url: str) -> None:
    from triage.engagement import backfill_deliveries, engagement_summary

    aid = assign(store)
    store.commit_digest(notification(), [aid], now=NOW - timedelta(hours=1))
    with psycopg.connect(database_url) as c:
        c.execute('DELETE FROM triage_delivery_items')
        c.execute('UPDATE alerting_notification_outbox SET created_at=%s', (NOW - timedelta(hours=1),))
    backfill_deliveries(store, since=NOW - timedelta(days=3))
    with psycopg.connect(database_url) as c:
        assert c.execute('SELECT assignment_id FROM triage_delivery_items').fetchall() == [(aid,)]
    summary = engagement_summary(store, since=NOW - timedelta(days=3))
    assert summary['coverage'][0]['routed_items'] == 1
    assert summary['coverage'][0]['scanned_items'] == 0
    assert summary['activity'] == []


def test_partial_fetch_failure_never_marks_scan_complete(store: PostgresTriageStore, database_url: str) -> None:
    assign(store)
    with psycopg.connect(database_url) as c:
        c.execute("UPDATE triage_items SET kind='pr'")

    class FailsInline(FakeGitHub):
        def _get(self, path: str, params: dict[str, Any] | None = None) -> Any:
            if path.endswith('/comments'):
                raise GitHubError('rate limited')
            return super()._get(path, params)

    result = sync_engagement(store, FailsInline([comment(1)]), now=NOW)
    assert result['errors'] == ['rate limited'] and result['events'] == result['checked'] == 0
    with psycopg.connect(database_url) as c:
        assert c.execute('SELECT checked_at FROM triage_engagement_sync').fetchone()[0] is None
        assert c.execute('SELECT count(*) FROM triage_engagement_events').fetchone()[0] == 0
