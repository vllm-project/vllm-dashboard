"""Live check that the ROCm path can post in its Slack channel and read it back.

Opt-in: it runs only with `ROCM_SLACK_LIVE_TEST=1` and `SLACK_BOT_TOKEN` set,
so CI and ordinary runs skip it. It posts through the worker's real delivery
code to `rocm_slack_channel()`: a P2 root (no group mention), a reply also sent
to the channel, and an edit in place of the root. It then reads both messages
back from the channel's history and deletes them.

Reading history needs the bot scope `groups:history` for a private channel
(`channels:history` for a public one); posting only needs `chat:write`.

    cd alerting && ROCM_SLACK_LIVE_TEST=1 SLACK_BOT_TOKEN=... \\
        uv run --extra dev pytest tests/test_rocm_slack_live.py -v
"""

from __future__ import annotations

import json
import os
import uuid
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import pytest

from alerting.fast_ci import rocm_slack_channel
from alerting.ports import (
    AlertPath,
    DeliveryMode,
    DestinationMode,
    NotificationIntentRecord,
    OutboxStatus,
)
from alerting.rocm.findings import text
from alerting.rocm.model import Message, Tier
from alerting.rocm.render import render
from alerting.slack import SlackDeliveryPort

pytestmark = pytest.mark.skipif(
    os.environ.get("ROCM_SLACK_LIVE_TEST") != "1"
    or not os.environ.get("SLACK_BOT_TOKEN"),
    reason="live Slack check: set ROCM_SLACK_LIVE_TEST=1 and SLACK_BOT_TOKEN",
)


def _api(
    method: str,
    token: str,
    *,
    get: dict[str, str] | None = None,
    post: dict[str, Any] | None = None,
) -> dict[str, Any]:
    url = f"https://slack.com/api/{method}"
    headers = {"Authorization": f"Bearer {token}"}
    if get is not None:
        request = Request(f"{url}?{urlencode(get)}", headers=headers)
    else:
        headers["Content-Type"] = "application/json; charset=utf-8"
        request = Request(
            url, data=json.dumps(post or {}).encode(), headers=headers, method="POST"
        )
    with urlopen(request, timeout=15) as response:
        result = json.loads(response.read())
    assert isinstance(result, dict)
    return result


def _read(method: str, token: str, query: dict[str, str]) -> list[dict[str, Any]]:
    result = _api(method, token, get=query)
    if result.get("ok") is not True:
        needed = result.get("needed", "")
        pytest.fail(
            f"posting worked, but {method} failed: {result.get('error')} {needed}".strip()
        )
    messages = result.get("messages", [])
    assert isinstance(messages, list)
    return messages


def _record(channel: str, payload: dict[str, Any]) -> NotificationIntentRecord:
    return NotificationIntentRecord(
        delivery_id=f"rocm:live-check:{uuid.uuid4()}",
        alert_ref="rocm:live-check",
        alert_path=AlertPath.ROCM,
        delivery_mode=DeliveryMode.LIVE,
        destination_mode=DestinationMode.BOT_TOKEN,
        destination=channel,
        payload=payload,
        status=OutboxStatus.PENDING,
        attempts=0,
        next_attempt_at=datetime.now(timezone.utc),
    )


def test_the_rocm_channel_accepts_posts_replies_and_edits_and_shows_them() -> None:
    token = os.environ["SLACK_BOT_TOKEN"]
    channel = rocm_slack_channel()
    port = SlackDeliveryPort(bot_token=token, webhook_urls={})
    marker = uuid.uuid4().hex[:8]
    posted: list[str] = []
    try:
        root = render(
            Message(
                title=f"live check {marker}: the ROCm alert path can post here",
                tier=Tier.P2,
                lines=(
                    text(
                        "Posted by tests/test_rocm_slack_live.py and deleted at the end."
                    ),
                ),
            )
        )
        root_ts = port.deliver(_record(channel, root))
        assert root_ts, "chat.postMessage returned no ts"
        posted.append(root_ts)

        reply = render(
            Message(title=f"live check {marker}: thread reply", tier=Tier.P2)
        )
        reply |= {"thread_ts": root_ts, "reply_broadcast": True}
        reply_ts = port.deliver(_record(channel, reply))
        assert reply_ts, "the thread reply returned no ts"
        posted.append(reply_ts)

        edited = render(
            Message(
                title=f"live check {marker}: edited in place",
                tier=Tier.P2,
                resolved=True,
            )
        )
        port.update_message(channel=channel, ts=root_ts, payload=edited)

        history = _read(
            "conversations.history",
            token,
            {
                "channel": channel,
                "oldest": root_ts,
                "latest": root_ts,
                "inclusive": "true",
                "limit": "1",
            },
        )
        assert [m.get("ts") for m in history] == [root_ts]
        assert f"live check {marker}: edited in place" in history[0].get("text", "")
        assert history[0].get("bot_id"), "the root was not posted by a bot"

        thread = _read(
            "conversations.replies", token, {"channel": channel, "ts": root_ts}
        )
        assert [m.get("ts") for m in thread] == [root_ts, reply_ts]
        assert f"live check {marker}: thread reply" in thread[1].get("text", "")
    finally:
        for ts in reversed(posted):
            result = _api("chat.delete", token, post={"channel": channel, "ts": ts})
            assert result.get("ok") is True, (
                f"could not delete test message {ts}: {result.get('error')}"
            )
